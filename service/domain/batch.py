"""Joint recommendation for several events competing for one station's kits.

The planner solves a small weighted assignment problem exactly.  The objective is
lexicographic, matching the operating rule:

1. maximize the number of events that are fully equipped;
2. among ties, minimize the number of existing unconfirmed holds that switch kit
   (``changes`` / 换保留);
3. among those, maximize the sum of recommendation scores.

Confirmed commitments are fixed promises: their copies stay occupied and their
kit is never moved.  Unconfirmed holds may be re-allocated, but a switch may not
raise the kit deposit or the substitution count against the original reservation
terms.  All batch mutations run in the caller's single SQLite write transaction so
concurrent confirmations serialize against rearrangements.
"""
import json
from collections import Counter

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import checkout as commitments
from . import event_needs as profiles
from . import kit_inventory as supply
from . import packing as ranking
from . import return_checks as feedback
from .validation import instant, integer, token

MAX_REQUESTS = 12
PLAN_WINDOW_SECONDS = 600


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS batch_decisions(
            batch_id TEXT PRIMARY KEY,
            audience TEXT NOT NULL,
            market TEXT NOT NULL,
            as_of INTEGER NOT NULL,
            valid_until INTEGER NOT NULL CHECK(valid_until > as_of),
            request_ids TEXT NOT NULL,
            request_revisions TEXT NOT NULL,
            plan TEXT NOT NULL,
            digest TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS batch_decisions_audience
        ON batch_decisions(audience, as_of)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS batch_rearrangements(
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id TEXT NOT NULL REFERENCES batch_decisions(batch_id),
            audience TEXT NOT NULL,
            as_of INTEGER NOT NULL,
            plan TEXT NOT NULL,
            changes TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS batch_rearrangements_batch
        ON batch_rearrangements(batch_id, seq)
    """)


# ---------------------------------------------------------------------------
# Scoring and context loading
# ---------------------------------------------------------------------------

def score_kit(db, item, criteria, now):
    """Same score composition as ``packing.evaluate`` for one (event, kit)."""
    assessment = ranking.measure(item["spec"], criteria, now)
    if isinstance(assessment, str):
        return None, assessment
    components = dict(assessment["components"])
    components["operating_history"] = feedback.adjustment(db, item, now)
    return {"details": assessment["details"], "components": components,
            "score": sum(components.values())}, None


def _baseline_for(db, record):
    try:
        return commitments.terms_baseline(db, record)
    except ServiceError:
        return {"item_id": record["item_id"], "item_revision": record["item_revision"],
                "deposit": supply.get(db, record["item_id"], record["item_revision"])["spec"]["deposit"],
                "substitutions": record["decision_details"]["substitutions"]}


def build_context(db, audience, request_ids, now, expected=None):
    """Load live requests, current kits and the reservation state of every event."""
    requests = []
    for request_id in request_ids:
        request = profiles.authorize(profiles.get(db, request_id), audience)
        profiles.require_live(request, now)
        if expected and expected.get(request_id) is not None:
            wanted = integer(expected[request_id], f"request_revision[{request_id}]", 1, 1_000_000)
            if wanted != request["revision"]:
                raise ServiceError(409, "stale_request",
                                    f"Refresh the packing request {request_id} first")
        requests.append(request)
    markets = {request["market"] for request in requests}
    if len(markets) != 1:
        raise ValueError("All events in a batch must belong to the same station market")
    market = markets.pop()

    latest_items = supply.latest(db, market)
    latest_revision = {item["item_id"]: item["revision"] for item in latest_items}
    available_items = [item for item in latest_items if item["status"] == "available"]
    capacity = {item["item_id"]: item["capacity"] for item in available_items}
    base_load = {
        item["item_id"]: commitments.occupied_units(db, item["item_id"], item["revision"], now)
        for item in available_items
    }

    variables = []
    fixed = []
    exclusions = {}
    for request in requests:
        request_id = request["request_id"]
        reasons = Counter()
        choices = []
        for item in latest_items:
            if item["status"] != "available":
                reasons[item["status"]] += 1
                continue
            scored, reason = score_kit(db, item, request["criteria"], now)
            if reason is not None:
                reasons[reason] += 1
                continue
            choices.append({
                "item_id": item["item_id"],
                "item_revision": item["revision"],
                "capacity": item["capacity"],
                "deposit": item["spec"]["deposit"],
                "score": scored["score"],
                "components": scored["components"],
                "details": scored["details"],
                "packing": scored["details"]["packing"],
                "substitutions": scored["details"]["substitutions"],
            })

        booking_row = commitments.active_for_request(
            db, request_id, audience, now, request["revision"])
        booking = None
        if booking_row is not None:
            record = commitments.details_from(booking_row)
            if record["state"] == "committed":
                booked_item = supply.get(db, record["item_id"], record["item_revision"])
                scored, reason = score_kit(db, booked_item, request["criteria"], now)
                booking = {"kind": "committed", "commitment_id": record["commitment_id"],
                           "item_id": record["item_id"], "item_revision": record["item_revision"],
                           "units": record["units"], "record": record,
                           "score": scored["score"] if scored else None,
                           "components": scored["components"] if scored else None,
                           "details": scored["details"] if scored else record["decision_details"]}
                fixed.append({"request": request, "booking": booking})
            else:
                counted = (record["expires_at"] > now
                           and record["item_revision"] == latest_revision.get(record["item_id"]))
                baseline = _baseline_for(db, record)
                gated = []
                for choice in choices:
                    # The no-increase rule binds every re-allocation of a held
                    # reservation against its original promised terms.
                    if (choice["deposit"] > baseline["deposit"]
                            or choice["substitutions"] > baseline["substitutions"]):
                        reasons["terms_increased"] += 1
                        continue
                    gated.append(choice)
                choices = gated
                booking = {"kind": "held", "commitment_id": record["commitment_id"],
                           "item_id": record["item_id"], "item_revision": record["item_revision"],
                           "units": record["units"], "counted": counted,
                           "baseline": baseline, "record": record}

        exclusions[request_id] = dict(reasons)
        if booking is None or booking["kind"] == "held":
            choices.sort(key=lambda choice: (-choice["score"], choice["item_id"],
                                             choice["item_revision"]))
            variables.append({"request": request, "units": request["units"],
                              "choices": choices, "booking": booking})

    # Most constrained variables first strengthens capacity pruning; output order
    # stays the caller's request order.
    variables.sort(key=lambda var: (len(var["choices"]), var["request"]["request_id"]))
    return {"audience": audience, "market": market, "now": now, "requests": requests,
            "latest_revision": latest_revision, "available_items": available_items,
            "capacity": capacity, "base_load": base_load, "variables": variables,
            "fixed": fixed, "exclusions": exclusions}


# ---------------------------------------------------------------------------
# Exact lexicographic optimizer
# ---------------------------------------------------------------------------

def _change(var, choice):
    booking = var["booking"]
    return (choice is not None and booking is not None and booking["kind"] == "held"
            and choice["item_id"] != booking["item_id"])


def _contribution(var, choice):
    """Target-state load this event adds under a decision.

    Movable anchor holds are already removed from the starting load, so every
    decision only adds load: a chosen kit consumes the event copies, while an
    unassigned held event keeps its original reservation on its anchor kit.
    """
    if choice is not None:
        return choice["item_id"], var["units"]
    booking = var["booking"]
    if booking is not None and booking["kind"] == "held":
        return booking["item_id"], var["units"]
    return None, 0


def _signature(context, vector):
    assignment = {}
    for var, choice in zip(context["variables"], vector):
        assignment[var["request"]["request_id"]] = choice["item_id"] if choice else ""
    for item in context["fixed"]:
        assignment[item["request"]["request_id"]] = item["booking"]["item_id"]
    return tuple((request_id, assignment[request_id])
                 for request_id in sorted(assignment))


def _evaluate(context, vector):
    equipped = len(context["fixed"]) + sum(choice is not None for choice in vector)
    changes = sum(1 for var, choice in zip(context["variables"], vector)
                   if _change(var, choice))
    score = sum(choice["score"] for choice in vector if choice is not None)
    score += sum(item["booking"]["score"] or 0 for item in context["fixed"])
    key = (equipped, -changes, score)
    return {"vector": list(vector), "equipped": equipped, "changes": changes,
            "score": score, "key": key, "signature": _signature(context, vector)}


def optimize(context):
    """Enumerate feasible assignment vectors and return the lexicographic best."""
    variables = context["variables"]
    capacity = context["capacity"]
    count = len(variables)

    # Remove every movable held anchor from the baseline; each DFS decision then
    # accounts for its own resulting load exactly once (all contributions >= 0).
    load = dict(context["base_load"])
    for var in variables:
        booking = var["booking"]
        if booking is not None and booking["kind"] == "held" and booking["counted"]:
            anchor = booking["item_id"]
            if anchor in load:
                load[anchor] -= booking["units"]
    seed_load = dict(load)

    suffix_max = [0] * (count + 1)
    for index in range(count - 1, -1, -1):
        best_choice = max((choice["score"] for choice in variables[index]["choices"]),
                          default=0)
        suffix_max[index] = suffix_max[index + 1] + max(0, best_choice)

    def feasible_add(current, item_id, amount):
        if item_id is None:
            return True
        return current.get(item_id, 0) + amount <= capacity.get(item_id, 0)

    # Greedy seed so branch-and-bound has a concrete incumbent.
    seed_vector = [None] * count
    for index, var in enumerate(variables):
        for choice in var["choices"]:
            item_id, amount = _contribution(var, choice)
            if feasible_add(seed_load, item_id, amount):
                seed_load[item_id] = seed_load.get(item_id, 0) + amount
                seed_vector[index] = choice
                break
        if seed_vector[index] is None:
            item_id, amount = _contribution(var, None)
            if item_id in seed_load or item_id not in capacity:
                seed_load[item_id] = seed_load.get(item_id, 0) + amount
    best = _evaluate(context, seed_vector)

    vector = [None] * count

    def search(pos, equipped, changes, score):
        nonlocal best
        if pos == count:
            candidate = _evaluate(context, vector)
            if (candidate["key"] > best["key"]
                    or (candidate["key"] == best["key"]
                        and candidate["signature"] < best["signature"])):
                best = candidate
            return
        remaining = count - pos
        # ``equipped`` already includes the fixed committed events.
        upper_key = (equipped + remaining, -changes, score + suffix_max[pos])
        if best is not None and upper_key < best["key"]:
            return
        var = variables[pos]
        branches = list(var["choices"]) + [None]
        for choice in branches:
            item_id, amount = _contribution(var, choice)
            if not feasible_add(load, item_id, amount):
                continue
            if item_id is not None:
                load[item_id] = load.get(item_id, 0) + amount
            vector[pos] = choice
            search(pos + 1, equipped + int(choice is not None),
                   changes + int(_change(var, choice)),
                   score + (choice["score"] if choice is not None else 0))
            if item_id is not None:
                load[item_id] -= amount
            vector[pos] = None

    search(0, len(context["fixed"]), 0,
           sum(item["booking"]["score"] or 0 for item in context["fixed"]))
    return best


# ---------------------------------------------------------------------------
# Plan assembly and persistence
# ---------------------------------------------------------------------------

def _assignment_from_choice(request, choice, booking, now, db):
    remaining = ranking.available_units(db, supply.get(db, choice["item_id"],
                                                      choice["item_revision"]), now)
    return {
        "request_id": request["request_id"],
        "request_revision": request["revision"],
        "units": request["units"],
        "booking": booking["kind"] if booking else "none",
        "commitment_id": booking["commitment_id"] if booking else None,
        "equipped": True,
        "item_id": choice["item_id"],
        "item_revision": choice["item_revision"],
        "score": choice["score"],
        "components": choice["components"],
        "details": choice["details"],
        "packing": choice["packing"],
        "substitutions": choice["substitutions"],
        "deposit": choice["deposit"],
        "remaining": remaining,
        "changed": bool(_change({"booking": booking}, choice)) if booking else False,
        "baseline": ({"item_id": booking["baseline"]["item_id"],
                      "item_revision": booking["baseline"]["item_revision"],
                      "deposit": booking["baseline"]["deposit"],
                      "substitutions": booking["baseline"]["substitutions"]}
                     if booking and booking["kind"] == "held" else None),
    }


def plan_batch(db, audience, request_ids, now, expected=None):
    context = build_context(db, audience, request_ids, now, expected)
    best = optimize(context)

    assignments_by_request = {}
    for fixed in context["fixed"]:
        request, booking = fixed["request"], fixed["booking"]
        item = supply.get(db, booking["item_id"], booking["item_revision"])
        assignments_by_request[request["request_id"]] = {
            "request_id": request["request_id"],
            "request_revision": request["revision"],
            "units": request["units"],
            "booking": "committed",
            "commitment_id": booking["commitment_id"],
            "equipped": True,
            "item_id": booking["item_id"],
            "item_revision": booking["item_revision"],
            "score": booking["score"],
            "components": booking["components"],
            "details": booking["details"],
            "packing": booking["details"].get("packing", []),
            "substitutions": booking["details"].get("substitutions", 0),
            "deposit": item["spec"]["deposit"],
            "remaining": ranking.available_units(db, item, now),
            "changed": False,
            "baseline": None,
        }
    for var, choice in zip(context["variables"], best["vector"]):
        if choice is not None:
            assignments_by_request[var["request"]["request_id"]] = _assignment_from_choice(
                var["request"], choice, var["booking"], now, db)
        else:
            rid = var["request"]["request_id"]
            reason = "capacity" if var["choices"] else next(
                iter(context["exclusions"].get(rid, {})), "missing_tools")
            assignments_by_request[rid] = {
                "request_id": rid,
                "request_revision": var["request"]["revision"],
                "units": var["request"]["units"],
                "booking": var["booking"]["kind"] if var["booking"] else "none",
                "commitment_id": var["booking"]["commitment_id"] if var["booking"] else None,
                "equipped": False,
                "item_id": None,
                "item_revision": None,
                "score": None,
                "components": None,
                "details": None,
                "packing": [],
                "substitutions": None,
                "deposit": None,
                "remaining": None,
                "changed": False,
                "baseline": None,
                "reason": reason,
            }

    assignments = [assignments_by_request[rid] for rid in request_ids]
    equipped = sum(1 for assignment in assignments if assignment["equipped"])
    changes = sum(1 for assignment in assignments if assignment["changed"])
    total_score = sum(assignment["score"] for assignment in assignments
                      if isinstance(assignment.get("score"), int))
    valid_until = min(now + PLAN_WINDOW_SECONDS,
                      min(request["valid_until"] for request in context["requests"]))
    plan = {
        "batch_id": None,
        "market": context["market"],
        "as_of": now,
        "valid_until": valid_until,
        "request_ids": list(request_ids),
        "request_revisions": {request["request_id"]: request["revision"]
                               for request in context["requests"]},
        "summary": {
            "events": len(request_ids),
            "equipped": equipped,
            "unequipped": len(request_ids) - equipped,
            "committed": sum(1 for a in assignments if a["booking"] == "committed"),
            "held": sum(1 for a in assignments if a["booking"] == "held"),
            "unbooked": sum(1 for a in assignments if a["booking"] == "none"),
            "changes": changes,
            "total_score": total_score,
            "objective": {"equipped": equipped, "changes": changes,
                          "total_score": total_score},
        },
        "assignments": assignments,
        "allocations": assignments,
        "plans": assignments,
        "items": assignments,
        "item_ids": [assignment["item_id"] for assignment in assignments],
        "equipped": equipped,
        "changes": changes,
        "total_score": total_score,
        "exclusions": context["exclusions"],
    }
    plan["summary"].update({"filled": equipped, "switches": changes, "score": total_score})
    return plan


def parse_request_ids(data):
    raw = data.get("request_ids")
    if raw is None:
        for key in ("requests", "event_ids", "ids"):
            if isinstance(data.get(key), list):
                raw = data[key]
                break
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_REQUESTS:
        raise ValueError(f"request_ids must be a list of 1–{MAX_REQUESTS} identifiers")
    ids = []
    for part in raw:
        if isinstance(part, dict):
            part = part.get("request_id") or part.get("id")
        ids.append(token(part, "request_ids"))
    if len(set(ids)) != len(ids):
        raise ValueError("request_ids contains duplicate identifiers")
    return ids


def batch_ref(data):
    """Accept both ``batch_id`` and the recommendation-style ``decision_id``."""
    identity = data.get("batch_id") or data.get("decision_id")
    if identity is None:
        raise ValueError("batch_id must contain one lowercase identifier")
    return token(identity, "batch_id"), token(data["audience"], "audience")


def parse_reservations(data):
    raw = None
    for key in ("reservations", "commitments", "holds", "items", "mappings"):
        if isinstance(data.get(key), list):
            raw = data[key]
            break
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_REQUESTS:
        raise ValueError(f"reservations must be a list of 1–{MAX_REQUESTS} mappings")
    reservations = []
    seen_requests, seen_ids = set(), set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("Each reservation needs request_id and commitment_id")
        request_id = token(entry.get("request_id") or entry.get("request")
                           or entry.get("event_id"), "request_id")
        commitment_id = token(entry.get("commitment_id") or entry.get("commitment")
                              or entry.get("hold_id") or entry.get("reservation_id")
                              or entry.get("id"), "commitment_id")
        if request_id in seen_requests or commitment_id in seen_ids:
            raise ValueError("Batch reservations must map each request and id once")
        seen_requests.add(request_id)
        seen_ids.add(commitment_id)
        reservations.append((request_id, commitment_id))
    return reservations


def issue(db, data):
    batch_id, audience = batch_ref(data)
    request_ids = parse_request_ids(data)
    now = instant(data["as_of"], "as_of")
    expected = data.get("request_revisions")
    if expected is None and isinstance(data.get("expected_revisions"), dict):
        expected = data["expected_revisions"]
    if expected is not None and not isinstance(expected, dict):
        raise ValueError("request_revisions must be an object mapping request id to revision")
    criteria_key = payload_hash(["batch", audience, request_ids, now, expected or {}])
    stored = db.execute("SELECT audience,digest FROM batch_decisions WHERE batch_id=?",
                         (batch_id,)).fetchone()
    if stored is not None:
        if (stored["audience"], stored["digest"]) != (audience, criteria_key):
            raise ServiceError(409, "batch_conflict", "Batch identifiers cannot be reused")
        return read(db, {"batch_id": batch_id, "audience": audience})
    plan = plan_batch(db, audience, request_ids, now, expected)
    plan["batch_id"] = batch_id
    db.execute(
        "INSERT INTO batch_decisions(batch_id,audience,market,as_of,valid_until,"
        "request_ids,request_revisions,plan,digest,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (batch_id, audience, plan["market"], now, plan["valid_until"],
         encode(request_ids), encode(plan["request_revisions"]), encode(plan),
         criteria_key, now))
    return plan


def read(db, data):
    batch_id, audience = batch_ref(data)
    row = db.execute("SELECT plan FROM batch_decisions WHERE batch_id=? AND audience=?",
                     (batch_id, audience)).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_batch", "No joint recommendation for that audience")
    return json.loads(row["plan"])


def status(db, data):
    batch_id, audience = batch_ref(data)
    plan = read(db, data)
    observed = instant(data["as_of"], "as_of") if data.get("as_of") is not None else plan["as_of"]
    tickets = []
    for assignment in plan["assignments"]:
        row = commitments.active_for_request(
            db, assignment["request_id"], audience, observed,
            plan["request_revisions"].get(assignment["request_id"]))
        if row is not None:
            tickets.append(commitments.details_from(row))
    rearrangements = [dict(row) for row in db.execute(
        "SELECT seq,as_of,changes FROM batch_rearrangements WHERE batch_id=? ORDER BY seq",
        (batch_id,))]
    for entry in rearrangements:
        entry["changes"] = json.loads(entry["changes"])
    return {"batch_id": batch_id, "audience": audience, "as_of": observed,
            "original": plan, "plan": plan, "assignments": plan["assignments"],
            "allocations": plan["assignments"],
            "commitments": tickets, "holds": tickets, "tickets": tickets,
            "rearrangements": rearrangements}


def history(db, data):
    batch_id, audience = batch_ref(data)
    read(db, data)
    rows = db.execute(
        "SELECT seq,as_of,plan,changes FROM batch_rearrangements "
        "WHERE batch_id=? AND audience=? ORDER BY seq", (batch_id, audience)).fetchall()
    return {"batch_id": batch_id, "rearrangements": [
        {"seq": row["seq"], "as_of": row["as_of"],
         "plan": json.loads(row["plan"]), "changes": json.loads(row["changes"])}
        for row in rows]}


# ---------------------------------------------------------------------------
# Realization: batch holds and residual rearrangement
# ---------------------------------------------------------------------------

def _check_final_capacity(db, market, now, mutations):
    latest = supply.latest(db, market)
    capacity = {item["item_id"]: item["capacity"] for item in latest}
    latest_revision = {item["item_id"]: item["revision"] for item in latest}
    load = {item["item_id"]: commitments.occupied_units(db, item["item_id"], item["revision"], now)
            for item in latest}
    for mutation in mutations:
        if mutation["kind"] == "update":
            row = mutation["row"]
            if (row["state"] == "held" and row["expires_at"] > now
                    and row["item_revision"] == latest_revision.get(row["item_id"])):
                load[row["item_id"]] = load.get(row["item_id"], 0) - row["units"]
            load[mutation["item_id"]] = load.get(mutation["item_id"], 0) + mutation["units"]
        else:
            load[mutation["item_id"]] = load.get(mutation["item_id"], 0) + mutation["units"]
    for item_id, used in load.items():
        if used > capacity.get(item_id, 0):
            raise ServiceError(409, "exhausted_supply",
                               f"Batch allocation exceeds capacity for kit {item_id}")


def _ensure_decision_snapshot(db, batch_id, assignment):
    """Keep the ledger's decision_id foreign key valid for batch-created holds."""
    decision_id = f"batch:{batch_id}:{assignment['request_id']}"
    candidate = {"item_id": assignment["item_id"],
                 "item_revision": assignment["item_revision"],
                 "score": assignment.get("score"),
                 "components": assignment.get("components"),
                 "remaining": assignment.get("remaining"),
                 "details": assignment["details"]}
    db.execute(
        "INSERT OR IGNORE INTO packing_decisions"
        "(decision_id,request_id,request_revision,audience,as_of,valid_until,"
        "candidates,exclusions,digest) VALUES(?,?,?,?,?,?,?,?,?)",
        (decision_id, assignment["request_id"], assignment["request_revision"],
         assignment["_audience"], assignment["_as_of"], assignment["_valid_until"],
         encode([candidate]), encode({}),
         payload_hash(["batch-assignment", batch_id, assignment["request_id"]])))
    return decision_id


def _insert_hold(db, cid, audience, assignment, now, expires_at, decision_id):
    db.execute("""
        INSERT INTO checkout_ledger(
            commitment_id, decision_id, request_id, request_revision,
            item_id, item_revision, audience, units, decision_details,
            state, created_at, expires_at, updated_at,
            origin_item_id, origin_item_revision, origin_details, batch_id, swap_count
        ) VALUES(?,?,?,?,?,?,?,?,?,'held',?,?,?, ?,?,?,?,0)
    """, (cid, decision_id, assignment["request_id"], assignment["request_revision"],
          assignment["item_id"], assignment["item_revision"], audience, assignment["units"],
          encode(assignment["details"]), now, expires_at, now,
          assignment["item_id"], assignment["item_revision"],
          encode(assignment["details"]), assignment.get("_batch_id")))


def hold_all(db, data):
    """Create the whole batch of reservations from a saved joint plan (整批留货).

    Existing unconfirmed holds are reconciled to the plan under their original
    commitment ids; committed commitments are left on their original allocation.
    """
    batch_id, audience = batch_ref(data)
    now = instant(data["as_of"], "as_of")
    seconds = integer(data.get("hold_seconds", 180), "hold_seconds", 30, 1200)
    reservations = parse_reservations(data)

    plan = read(db, {"batch_id": batch_id, "audience": audience})
    if not plan["as_of"] <= now < plan["valid_until"]:
        raise ServiceError(409, "batch_expired", "The batch plan is outside its validity window")
    by_request = {assignment["request_id"]: assignment for assignment in plan["assignments"]}

    mutations = []
    operations = []
    outcomes = []
    counts = {"created": 0, "updated": 0, "unchanged": 0, "committed": 0}

    for request_id, commitment_id in reservations:
        assignment = by_request.get(request_id)
        if assignment is None:
            raise ServiceError(409, "unplanned_request", f"{request_id} is not in batch {batch_id}")
        if not assignment["equipped"]:
            raise ServiceError(409, "no_feasible_allocation",
                               f"{request_id} has no fitable kit in the batch plan")
        assignment = {**assignment, "_audience": audience, "_as_of": plan["as_of"],
                      "_valid_until": plan["valid_until"], "_batch_id": batch_id}
        existing = db.execute("SELECT * FROM checkout_ledger WHERE commitment_id=?",
                              (commitment_id,)).fetchone()
        if existing is not None:
            record = commitments.details_from(existing)
            if record["audience"] != audience:
                raise ServiceError(404, "unknown_commitment",
                                   "No matching commitment for the current audience")
            if record["request_id"] != request_id:
                raise ServiceError(409, "commitment_conflict",
                                   "Commitment identifier is bound to another request")
            if record["state"] == "committed":
                counts["committed"] += 1
                outcomes.append({"request_id": request_id, "commitment_id": commitment_id,
                                 "action": "already_committed",
                                 "item_id": record["item_id"]})
                continue
            if record["state"] != "held":
                raise ServiceError(409, "commitment_conflict",
                                   f"Commitment {commitment_id} is {record['state']} and cannot be reused")
            if now >= record["expires_at"]:
                raise ServiceError(409, "commitment_expired", "The hold has expired")
            request = profiles.authorize(profiles.get(db, request_id), audience)
            if request["revision"] != assignment["request_revision"]:
                raise ServiceError(409, "stale_request",
                                   "The request version changed after the batch recommendation")
            profiles.require_live(request, now)
            target = supply.get(db, assignment["item_id"])
            if (target["revision"] != assignment["item_revision"]
                    or target["status"] != "available" or target["market"] != plan["market"]):
                raise ServiceError(409, "stale_supply",
                                   "Supply changed after the batch recommendation; regenerate it")
            assessment = ranking.measure(target["spec"], request["criteria"], now)
            if isinstance(assessment, str):
                raise ServiceError(409, "eligibility_changed",
                                   f"Planned kit is no longer eligible: {assessment}")
            ranking.require_retained_details(assignment["details"], assessment["details"], now)
            details = assessment["details"]
            active = commitments.active_for_request(db, request_id, audience, now,
                                                    request["revision"])
            if active is not None and active["commitment_id"] != commitment_id:
                raise ServiceError(409, "request_reserved",
                                   "The request already has an active commitment; use its original id")
            same = (record["item_id"] == target["item_id"]
                    and record["item_revision"] == target["revision"]
                    and record["request_revision"] == request["revision"]
                    and record["decision_details"].get("packing") == details["packing"]
                    and record["decision_details"].get("checkout_at") == details["checkout_at"])
            if same:
                counts["unchanged"] += 1
                outcomes.append({"request_id": request_id, "commitment_id": commitment_id,
                                 "action": "unchanged", "item_id": record["item_id"]})
                continue
            expires_at = min(now + seconds, plan["valid_until"])
            mutations.append({"kind": "update", "row": record,
                              "item_id": target["item_id"], "units": record["units"]})
            operations.append(("update", commitment_id, record, target, details,
                               expires_at, request["revision"]))
            counts["updated"] += 1
            outcomes.append({"request_id": request_id, "commitment_id": commitment_id,
                             "action": "swapped", "from_item_id": record["item_id"],
                             "to_item_id": target["item_id"]})
        else:
            request = profiles.authorize(profiles.get(db, request_id), audience)
            if request["revision"] != assignment["request_revision"]:
                raise ServiceError(409, "stale_request",
                                   "The request version changed after the batch recommendation")
            profiles.require_live(request, now)
            active = commitments.active_for_request(db, request_id, audience, now,
                                                    request["revision"])
            if active is not None:
                raise ServiceError(409, "request_reserved",
                                   "The request already has an active commitment; use its original id")
            target = supply.get(db, assignment["item_id"])
            if (target["revision"] != assignment["item_revision"]
                    or target["status"] != "available" or target["market"] != plan["market"]):
                raise ServiceError(409, "stale_supply",
                                   "Supply changed after the batch recommendation; regenerate it")
            assessment = ranking.measure(target["spec"], request["criteria"], now)
            if isinstance(assessment, str):
                raise ServiceError(409, "eligibility_changed",
                                   f"Planned kit is no longer eligible: {assessment}")
            ranking.require_retained_details(assignment["details"], assessment["details"], now)
            details = assessment["details"]
            expires_at = min(now + seconds, plan["valid_until"])
            mutations.append({"kind": "insert", "item_id": target["item_id"],
                              "units": request["units"]})
            operations.append(("insert", commitment_id, assignment, target, details,
                               expires_at, None))
            counts["created"] += 1
            outcomes.append({"request_id": request_id, "commitment_id": commitment_id,
                             "action": "created", "item_id": target["item_id"]})

    _check_final_capacity(db, plan["market"], now, mutations)

    tickets = []
    for operation in operations:
        kind, commitment_id = operation[0], operation[1]
        if kind == "update":
            _, _, record, target, details, expires_at, request_revision = operation
            commitments.apply_swap(db, record, target, details, now, expires_at,
                                  batch_id=batch_id)
            if request_revision is not None:
                db.execute("UPDATE checkout_ledger SET request_revision=? WHERE commitment_id=?",
                           (request_revision, commitment_id))
        else:
            _, _, assignment, target, details, expires_at, _ = operation
            decision_id = _ensure_decision_snapshot(db, batch_id, assignment)
            _insert_hold(db, commitment_id, audience, assignment, now, expires_at, decision_id)
        tickets.append(commitments.lookup(db, commitment_id, audience))
    for request_id, commitment_id in reservations:
        if not any(ticket["commitment_id"] == commitment_id for ticket in tickets):
            tickets.append(commitments.lookup(db, commitment_id, audience))

    return {"batch_id": batch_id, "audience": audience, "as_of": now,
            "hold_seconds": seconds, "counts": counts, "outcomes": outcomes,
            "created": counts["created"], "updated": counts["updated"],
            "unchanged": counts["unchanged"], "committed": counts["committed"],
            "reservations": tickets, "commitments": tickets, "holds": tickets,
            "tickets": tickets}


def rearrange(db, data):
    """Re-optimize against current residual inventory and move the remaining holds.

    Commitments that already confirmed keep their original allocation because the
    write transaction serializes against confirm-checkout.  Only still-held
    reservations are rewritten, always under their original commitment ids.
    """
    batch_id, audience = batch_ref(data)
    now = instant(data["as_of"], "as_of")
    seconds = integer(data.get("hold_seconds", 180), "hold_seconds", 30, 1200)
    original = read(db, {"batch_id": batch_id, "audience": audience})
    if not original["as_of"] <= now < original["valid_until"]:
        raise ServiceError(409, "batch_expired", "The batch plan is outside its validity window")
    fresh = plan_batch(db, audience, original["request_ids"], now)

    mutations = []
    operations = []
    changes = []
    for assignment in fresh["assignments"]:
        if assignment["booking"] != "held" or not assignment["equipped"]:
            continue
        commitment_id = assignment["commitment_id"]
        record = commitments.lookup(db, commitment_id, audience)
        if record["state"] != "held" or now >= record["expires_at"]:
            continue
        target = supply.get(db, assignment["item_id"], assignment["item_revision"])
        details = assignment["details"]
        same = (record["item_id"] == target["item_id"]
                and record["item_revision"] == target["revision"]
                and record["request_revision"] == assignment["request_revision"]
                and record["decision_details"].get("packing") == details["packing"]
                and record["decision_details"].get("checkout_at") == details["checkout_at"])
        if same:
            continue
        baseline = commitments.terms_baseline(db, record)
        expires_at = min(now + seconds, fresh["valid_until"])
        mutations.append({"kind": "update", "row": record,
                          "item_id": target["item_id"], "units": record["units"]})
        operations.append((commitment_id, record, target, details, expires_at,
                           assignment["request_revision"]))
        changes.append({
            "request_id": assignment["request_id"],
            "commitment_id": commitment_id,
            "swapped": record["item_id"] != target["item_id"],
            "from_item_id": record["item_id"],
            "from_item_revision": record["item_revision"],
            "to_item_id": target["item_id"],
            "to_item_revision": target["revision"],
            "deposit_before": baseline["deposit"],
            "deposit_after": target["spec"]["deposit"],
            "substitutions_before": baseline["substitutions"],
            "substitutions_after": details["substitutions"],
        })

    _check_final_capacity(db, fresh["market"], now, mutations)
    touched = []
    for commitment_id, record, target, details, expires_at, request_revision in operations:
        commitments.apply_swap(db, record, target, details, now, expires_at,
                               batch_id=batch_id)
        db.execute("UPDATE checkout_ledger SET request_revision=? WHERE commitment_id=?",
                   (request_revision, commitment_id))
        touched.append(commitments.lookup(db, commitment_id, audience))

    cursor = db.execute(
        "INSERT INTO batch_rearrangements(batch_id,audience,as_of,plan,changes,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (batch_id, audience, now, encode(fresh), encode(changes), now))
    return {"batch_id": batch_id, "audience": audience, "as_of": now,
            "rearrangement_seq": cursor.lastrowid, "summary": fresh["summary"],
            "assignments": fresh["assignments"], "allocations": fresh["assignments"],
            "plan": fresh, "changes": changes, "tickets": touched,
            "commitments": touched}
