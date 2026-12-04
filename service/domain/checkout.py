"""Reserve and settle branch pickup holds with atomic freshness and capacity checks."""
import json

from ..codec import encode
from ..errors import ServiceError
from . import kit_inventory as supply, event_needs as profiles, packing as ranking
from .validation import instant, integer, token


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS checkout_ledger(
            commitment_id TEXT PRIMARY KEY,
            decision_id TEXT NOT NULL REFERENCES packing_decisions(decision_id),
            request_id TEXT NOT NULL,
            request_revision INTEGER NOT NULL,
            item_id TEXT NOT NULL,
            item_revision INTEGER NOT NULL,
            audience TEXT NOT NULL,
            units INTEGER NOT NULL CHECK(units > 0),
            decision_details TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('held','committed','released','expired')),
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL CHECK(expires_at > created_at),
            updated_at INTEGER NOT NULL CHECK(updated_at >= created_at),
            origin_item_id TEXT,
            origin_item_revision INTEGER,
            origin_details TEXT,
            batch_id TEXT,
            swap_count INTEGER NOT NULL DEFAULT 0 CHECK(swap_count >= 0),
            FOREIGN KEY(request_id,request_revision) REFERENCES event_needs_revisions(request_id,revision),
            FOREIGN KEY(item_id,item_revision) REFERENCES kit_inventory_revisions(item_id,revision)
        )
    """)
    _ensure_columns(db)
    db.execute("""
        CREATE INDEX IF NOT EXISTS checkout_ledger_supply
        ON checkout_ledger(item_id, state, expires_at)
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS checkout_ledger_committed_request
        ON checkout_ledger(request_id) WHERE state='committed'
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS checkout_ledger_request
        ON checkout_ledger(request_id, audience, state)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS checkout_swap_events(
            swap_seq INTEGER PRIMARY KEY AUTOINCREMENT,
            commitment_id TEXT NOT NULL REFERENCES checkout_ledger(commitment_id),
            audience TEXT NOT NULL,
            batch_id TEXT,
            as_of INTEGER NOT NULL,
            from_item_id TEXT NOT NULL,
            from_item_revision INTEGER NOT NULL,
            to_item_id TEXT NOT NULL,
            to_item_revision INTEGER NOT NULL,
            substitutions_before INTEGER NOT NULL,
            substitutions_after INTEGER NOT NULL,
            deposit_before INTEGER NOT NULL,
            deposit_after INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS checkout_swap_events_commitment
        ON checkout_swap_events(commitment_id, swap_seq)
    """)


def _ensure_columns(db):
    """Add traceability columns to databases created by the earlier snapshot."""
    present = {row[1] for row in db.execute("PRAGMA table_info(checkout_ledger)")}
    additions = {
        "origin_item_id": "TEXT",
        "origin_item_revision": "INTEGER",
        "origin_details": "TEXT",
        "batch_id": "TEXT",
        "swap_count": "INTEGER NOT NULL DEFAULT 0",
    }
    for column, declaration in additions.items():
        if column not in present:
            db.execute(f"ALTER TABLE checkout_ledger ADD COLUMN {column} {declaration}")


def lookup(db, commitment_id, audience):
    row = db.execute(
        "SELECT * FROM checkout_ledger WHERE commitment_id=? AND audience=?",
        (commitment_id, audience),
    ).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_commitment", "No matching commitment for the current audience")
    return details_from(row)


def details_from(row):
    result = dict(row)
    result["decision_details"] = json.loads(result["decision_details"])
    if result.get("origin_details"):
        result["origin_details"] = json.loads(result["origin_details"])
    # Read-model aliases for the original recommendation versus the actual kit.
    result["original_item_id"] = result.get("origin_item_id") or result["item_id"]
    result["original_item_revision"] = (
        result.get("origin_item_revision") or result["item_revision"])
    result["actual_item_id"] = result["item_id"]
    return result


def read(db, data):
    return lookup(db, token(data["commitment_id"], "commitment_id"), token(data["audience"], "audience"))


def occupied_units(db, item_id, revision, now):
    """Units counted against one supply revision under the shared occupancy rule."""
    return db.execute("""
        SELECT coalesce(sum(units),0) FROM checkout_ledger
        WHERE item_id=? AND (
            state='committed' OR
            (state='held' AND expires_at>? AND item_revision=?)
        )
    """, (item_id, now, revision)).fetchone()[0]


def active_for_request(db, request_id, audience, now, request_revision=None):
    """The single live commitment a request currently carries, if any."""
    if request_revision is None:
        row = db.execute(
            "SELECT revision FROM event_needs_revisions WHERE request_id=? ORDER BY revision DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        request_revision = row[0] if row else -1
    return db.execute("""
        SELECT * FROM checkout_ledger
        WHERE request_id=? AND audience=? AND (
            state='committed' OR
            (state='held' AND expires_at>? AND request_revision=?)
        )
        ORDER BY CASE state WHEN 'committed' THEN 0 ELSE 1 END, created_at DESC, commitment_id
        LIMIT 1
    """, (request_id, audience, now, request_revision)).fetchone()


def projected_remaining(db, record, target, now):
    """Remaining copies of ``target`` after moving this reservation onto it."""
    remaining = ranking.available_units(db, target, now)
    counted_here = (
        record["state"] == "held" and record["expires_at"] > now
        and record["item_id"] == target["item_id"]
        and record["item_revision"] == target["revision"]
    )
    if counted_here:
        return remaining
    # The reservation's current load is not part of target's counted usage.
    return remaining - record["units"]


def terms_baseline(db, record):
    """Original promised terms for a reservation, surviving any number of swaps."""
    origin_item_id = record.get("origin_item_id") or record["item_id"]
    origin_revision = record.get("origin_item_revision") or record["item_revision"]
    origin_details = record.get("origin_details") or record["decision_details"]
    origin_item = supply.get(db, origin_item_id, origin_revision)
    if isinstance(origin_details, str):
        origin_details = json.loads(origin_details)
    return {"item_id": origin_item_id, "item_revision": origin_revision,
            "deposit": origin_item["spec"]["deposit"],
            "substitutions": origin_details["substitutions"]}


def apply_swap(db, record, target, details, now, expires_at, batch_id=None, reason="swap"):
    """Move one reservation to another kit while keeping its original commitment id."""
    baseline = terms_baseline(db, record)
    if record.get("origin_item_id") is None:
        origin_item_id, origin_revision = record["item_id"], record["item_revision"]
        origin_details = encode(record["decision_details"])
    else:
        origin_item_id = record["origin_item_id"]
        origin_revision = record["origin_item_revision"]
        origin_details = record["origin_details"] if isinstance(
            record["origin_details"], str) else encode(record["origin_details"])
    db.execute("""
        UPDATE checkout_ledger SET
            item_id=?, item_revision=?, decision_details=?, updated_at=?, expires_at=?,
            origin_item_id=COALESCE(origin_item_id, ?),
            origin_item_revision=COALESCE(origin_item_revision, ?),
            origin_details=COALESCE(origin_details, ?),
            batch_id=COALESCE(batch_id, ?),
            swap_count=swap_count+1
        WHERE commitment_id=?
    """, (target["item_id"], target["revision"], encode(details), now, expires_at,
          origin_item_id, origin_revision, origin_details, batch_id,
          record["commitment_id"]))
    db.execute("""
        INSERT INTO checkout_swap_events
            (commitment_id, audience, batch_id, as_of,
             from_item_id, from_item_revision, to_item_id, to_item_revision,
             substitutions_before, substitutions_after, deposit_before, deposit_after)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
    """, (record["commitment_id"], record["audience"], batch_id or record.get("batch_id"), now,
          record["item_id"], record["item_revision"], target["item_id"], target["revision"],
          baseline["substitutions"], details["substitutions"],
          baseline["deposit"], target["spec"]["deposit"]))
    return lookup(db, record["commitment_id"], record["audience"])


def live_versions(db, selection, candidate, audience, now):
    request = profiles.authorize(profiles.get(db, selection["request_id"]), audience)
    item = supply.get(db, candidate["item_id"])
    if request["revision"] != selection["request_revision"]:
        raise ServiceError(409, "stale_request", "The current request revision differs from the decision")
    if item["revision"] != candidate["item_revision"] or item["status"] != "available":
        raise ServiceError(409, "stale_supply", "Supply changed after the decision")
    profiles.require_live(request, now)
    assessment = ranking.measure(item["spec"], request["criteria"], now)
    if isinstance(assessment, str):
        raise ServiceError(409, "eligibility_changed", "Candidate is no longer eligible")
    proposed = candidate.get("details", candidate.get("decision_details", {}))
    ranking.require_retained_details(proposed, assessment["details"], now)
    return request, item


def hold(db, data):
    identity = token(data["commitment_id"], "commitment_id")
    audience = token(data["audience"], "audience")
    decision = ranking.read(db, data)
    item_id = token(data["item_id"], "item_id")
    now = instant(data["as_of"], "as_of")
    seconds = integer(data.get("hold_seconds", 180), "hold_seconds", 30, 1200)
    if not decision["as_of"] <= now < decision["valid_until"]:
        raise ServiceError(409, "decision_expired", "The decision is outside its active validity window")
    candidate = next((item for item in decision["candidates"] if item["item_id"] == item_id), None)
    if candidate is None:
        raise ServiceError(409, "unranked_candidate", "Select an item from the saved decision")
    previous = db.execute("SELECT * FROM checkout_ledger WHERE commitment_id=?", (identity,)).fetchone()
    if previous:
        if (previous["audience"], previous["decision_id"], previous["item_id"], previous["created_at"],
            previous["expires_at"]) == (audience, decision["decision_id"], item_id, now,
                                        min(now + seconds, decision["valid_until"])):
            return details_from(previous)
        raise ServiceError(409, "commitment_conflict", "Commitment identifiers cannot be reassigned")
    request, item = live_versions(db, decision, candidate, audience, now)
    active = db.execute(
        "SELECT 1 FROM checkout_ledger WHERE request_id=? AND (state='committed' OR "
        "(state='held' AND expires_at>? AND request_revision=?)) LIMIT 1",
        (request["request_id"], now, request["revision"]),
    ).fetchone()
    if active:
        raise ServiceError(409, "request_reserved", "The request already has an active commitment")
    if ranking.available_units(db, item, now) < request["units"]:
        raise ServiceError(409, "exhausted_supply", "Refresh the decision before reserving")
    expires = min(now + seconds, decision["valid_until"])
    db.execute("""
        INSERT INTO checkout_ledger(
            commitment_id, decision_id, request_id, request_revision,
            item_id, item_revision, audience, units, decision_details,
            state, created_at, expires_at, updated_at,
            origin_item_id, origin_item_revision, origin_details, batch_id, swap_count
        ) VALUES(?,?,?,?,?,?,?,?,?,'held',?,?,?, ?,?,?,?,0)
    """, (identity, decision["decision_id"], request["request_id"], request["revision"],
          item_id, item["revision"], audience, request["units"], encode(candidate["details"]),
          now, expires, now,
          item_id, item["revision"], encode(candidate["details"]), None))
    return lookup(db, identity, audience)


def transition(db, data, target):
    record = read(db, data)
    now = instant(data["as_of"], "as_of")
    if now < record["updated_at"]:
        raise ValueError("State transitions cannot move backwards in time")
    previous_state = record["state"]
    if previous_state == target:
        return record
    if previous_state not in {"held", "committed"} or previous_state == "committed" and target != "released":
        raise ServiceError(409, "invalid_transition", f"Cannot change {previous_state} to {target}")
    if target == "committed":
        if now >= record["expires_at"]:
            raise ServiceError(409, "commitment_expired", "The hold has expired")
        live_versions(db, record, record, record["audience"], now)
    if target == "released" and previous_state == "committed":
        reported = db.execute("SELECT 1 FROM return_checks_events WHERE commitment_id=?",
                              (record["commitment_id"],)).fetchone()
        if reported:
            raise ServiceError(409, "commitment_settled", "A reported commitment cannot be released")
    db.execute("UPDATE checkout_ledger SET state=?,updated_at=? WHERE commitment_id=?",
               (target, now, record["commitment_id"]))
    return lookup(db, record["commitment_id"], record["audience"])


def commit(db, data):
    return transition(db, data, "committed")


def release(db, data):
    return transition(db, data, "released")


def expire(db, data):
    now = instant(data["as_of"], "as_of")
    audience = token(data["audience"], "audience")
    result = db.execute("UPDATE checkout_ledger SET state='expired',updated_at=? "
                        "WHERE audience=? AND state='held' AND expires_at<=?",
                        (now, audience, now))
    return {"expired": result.rowcount, "through": now}


def operation_board(db, data):
    """Show effective state even before the background expiry sweep updates a hold."""
    audience = token(data["audience"], "audience")
    now = instant(data["as_of"], "as_of")
    limit = integer(data.get("limit", 50), "limit", 1, 100)
    rows = db.execute("""
        SELECT b.*, s.revision AS current_supply_revision,
               r.revision AS current_request_revision
        FROM checkout_ledger b
        JOIN kit_inventory_revisions s ON b.item_id=s.item_id
        JOIN event_needs_revisions r ON b.request_id=r.request_id
        WHERE b.audience=?
          AND s.revision=(SELECT max(v.revision) FROM kit_inventory_revisions v WHERE v.item_id=b.item_id)
          AND r.revision=(SELECT max(v.revision) FROM event_needs_revisions v WHERE v.request_id=b.request_id)
        ORDER BY b.created_at DESC,b.commitment_id LIMIT ?
    """, (audience, limit))
    report = []
    for row in rows:
        record = details_from(row)
        effective_state = record["state"]
        if effective_state == "held":
            if record["expires_at"] <= now:
                effective_state = "expired"
            elif (record["item_revision"] != record["current_supply_revision"]
                  or record["request_revision"] != record["current_request_revision"]):
                effective_state = "stale"
        record["effective_state"] = effective_state
        report.append(record)
    return {"audience": audience, "at": now, "commitments": report}


def swap(db, data):
    """Switch an unconfirmed hold to another kit under the same reservation number.

    Confirmed promises are immovable. The replacement may not raise the deposit or
    the substitution count relative to the original reservation, and it must fit
    the remaining capacity. The commitment id and promised units stay unchanged.
    """
    audience = token(data["audience"], "audience")
    commitment_id = token(data["commitment_id"], "commitment_id")
    item_id = token(data["item_id"], "item_id")
    now = instant(data["as_of"], "as_of")
    seconds = integer(data.get("hold_seconds", 180), "hold_seconds", 30, 1200)
    batch_id = data.get("batch_id")
    if batch_id is not None:
        batch_id = token(batch_id, "batch_id")
    record = lookup(db, commitment_id, audience)
    if now < record["updated_at"]:
        raise ValueError("State transitions cannot move backwards in time")
    if record["state"] == "committed":
        raise ServiceError(409, "commitment_committed",
                           "Confirmed reservations keep their original allocation")
    if record["state"] != "held":
        raise ServiceError(409, "invalid_transition",
                           f"Cannot swap a {record['state']} commitment")
    if now >= record["expires_at"]:
        raise ServiceError(409, "commitment_expired", "The hold has expired")
    request = profiles.authorize(profiles.get(db, record["request_id"]), audience)
    if request["revision"] != record["request_revision"]:
        raise ServiceError(409, "stale_request", "The current request revision differs from the hold")
    profiles.require_live(request, now)
    target = supply.get(db, item_id)
    if target["market"] != request["market"] or target["status"] != "available":
        raise ServiceError(409, "stale_supply", "The replacement kit is not currently available")
    assessment = ranking.measure(target["spec"], request["criteria"], now)
    if isinstance(assessment, str):
        raise ServiceError(409, "eligibility_changed",
                           f"Replacement kit is no longer eligible: {assessment}")
    details = assessment["details"]
    baseline = terms_baseline(db, record)
    if target["spec"]["deposit"] > baseline["deposit"]:
        raise ServiceError(409, "terms_increased",
                           "The replacement deposit cannot exceed the original reservation")
    if details["substitutions"] > baseline["substitutions"]:
        raise ServiceError(409, "terms_increased",
                           "The replacement substitution count cannot exceed the original reservation")
    if projected_remaining(db, record, target, now) < 0:
        raise ServiceError(409, "exhausted_supply", "The replacement kit has no remaining capacity")
    if (target["item_id"] == record["item_id"]
            and target["revision"] == record["item_revision"]
            and record["decision_details"]["packing"] == details["packing"]
            and record["decision_details"]["checkout_at"] == details["checkout_at"]):
        return {**record, "changed": False,
                "original_item_id": record.get("origin_item_id") or record["item_id"],
                "actual_item_id": record["item_id"]}
    expires = min(now + seconds, request["valid_until"])
    updated = apply_swap(db, record, target, details, now, expires, batch_id=batch_id)
    return {**updated, "changed": True,
            "original_item_id": updated.get("origin_item_id") or updated["item_id"],
            "actual_item_id": updated["item_id"]}
