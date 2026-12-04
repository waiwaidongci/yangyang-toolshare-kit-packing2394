"""Build and explain a durable fillable kit proposal with live supply and policy versions."""
import json
from collections import Counter

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import kit_inventory as supply, event_needs as profiles, return_checks as feedback
from .validation import instant, integer, token


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS packing_decisions(
            decision_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL,
            request_revision INTEGER NOT NULL,
            audience TEXT NOT NULL,
            as_of INTEGER NOT NULL,
            valid_until INTEGER NOT NULL CHECK(valid_until > as_of),
            candidates TEXT NOT NULL,
            exclusions TEXT NOT NULL,
            digest TEXT NOT NULL,
            FOREIGN KEY(request_id, request_revision)
                REFERENCES event_needs_revisions(request_id, revision)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS packing_decisions_request
        ON packing_decisions(request_id, audience, as_of)
    """)


from collections import deque


def packs(required, available, alternatives):
    """Find minimum substitutions using shortest augmenting paths in a residual network."""
    source, sink = ("start", ""), ("end", "")
    arcs = {}
    network = {}
    costs = {}

    def edge(first, last, capacity, cost):
        network.setdefault(first, []).append(last)
        network.setdefault(last, []).append(first)
        arcs[first, last], arcs[last, first] = capacity, 0
        costs[first, last], costs[last, first] = cost, -cost

    for need, amount in required.items():
        head = ("need", need)
        edge(source, head, amount, 0)
        choices = set(alternatives.get(need, ())) | {need}
        for tool in sorted(choices & available.keys()):
            edge(head, ("tool", tool), amount, int(need != tool))
    for tool, amount in available.items():
        edge(("tool", tool), sink, amount, 0)
    for _ in range(sum(required.values())):
        distance = {source: 0}
        parents = {}
        queue = deque([source])
        queued = {source}
        while queue:
            first = queue.popleft()
            queued.remove(first)
            for last in network.get(first, ()):
                if arcs[first, last] <= 0 or distance.get(last, 10000) <= distance[first] + costs[first, last]:
                    continue
                distance[last] = distance[first] + costs[first, last]
                parents[last] = first
                if last not in queued:
                    queued.add(last)
                    queue.append(last)
        if sink not in parents:
            return None
        node = sink
        while node != source:
            original = parents[node]
            arcs[original, node] -= 1
            arcs[node, original] += 1
            node = original
    matches = []
    for (first, last), amount in arcs.items():
        if amount and first[0] == "tool" and last[0] == "need":
            matches.append({"need": last[1], "tool": first[1], "units": amount,
                            "substituted": first[1] != last[1]})
    return sorted(matches, key=lambda match: (match["need"], match["tool"]))


def measure(spec, criteria, now):
    if criteria["group"] not in spec["groups"]:
        return "training_required"
    if spec["deposit"] > criteria["max_deposit"]:
        return "deposit_limit"
    starts, ends = criteria["use_interval"]
    if (starts - spec["checkout_minutes"] * 60 < max(now, spec["available"][0])
            or ends > spec["available"][1]):
        return "checkout_window"
    packing = packs(criteria["required"], spec["tools"], spec["substitutes"])
    if packing is None:
        return "missing_tools"
    substitutions = sum(p["units"] for p in packing if p["substituted"])
    if substitutions > criteria["substitution_limit"]:
        return "substitution_limit"
    return {
        "components": {"original_tools": 50 - substitutions * 3,
                       "deposit_headroom": min(25, (criteria["max_deposit"] - spec["deposit"]) // 10),
                       "handoff_time": max(0, 15 - spec["checkout_minutes"] // 5)},
        "details": {"packing": packing, "substitutions": substitutions, "checkout_at": starts},
    }


def packing_preview(db, data):
    request = profiles.read(db, data)
    now = instant(data["as_of"], "as_of")
    profiles.require_live(request, now)
    item = supply.get(db, token(data["item_id"], "item_id"))
    if item["market"] != request["market"] or item["status"] != "available":
        return {"eligible": False, "reason": "kit_unavailable"}
    result = measure(item["spec"], request["criteria"], now)
    if isinstance(result, str):
        return {"eligible": False, "reason": result}
    return {"eligible": True, **result["details"]}


def require_retained_details(previous, current, now):
    if any(previous.get(key) != current.get(key) for key in ('packing', 'checkout_at')):
        raise ServiceError(409, "decision_details_changed", "The saved recommendation must be regenerated")



def available_units(db, item, now):
    used = db.execute("""
        SELECT coalesce(sum(units),0) FROM checkout_ledger
        WHERE item_id=? AND (
            state='committed' OR
            (state='held' AND expires_at>? AND item_revision=?)
        )
    """, (item["item_id"], now, item["revision"])).fetchone()[0]
    return max(0, item["capacity"] - used)


def evaluate(db, request, now):
    candidates = []
    exclusions = Counter()
    for item in supply.latest(db, request["market"]):
        if item["status"] != "available":
            exclusions[item["status"]] += 1
            continue
        remaining = available_units(db, item, now)
        if remaining < request["units"]:
            exclusions["capacity"] += 1
            continue
        assessment = measure(item["spec"], request["criteria"], now)
        if isinstance(assessment, str):
            exclusions[assessment] += 1
            continue
        components = assessment["components"]
        components["operating_history"] = feedback.adjustment(db, item, now)
        candidates.append({"item_id": item["item_id"], "item_revision": item["revision"],
                           "score": sum(components.values()), "remaining": remaining,
                           "components": components, "details": assessment["details"]})
    candidates.sort(key=lambda candidate: (-candidate["score"], candidate["item_id"]))
    return candidates, dict(exclusions)


def read(db, data):
    identity = token(data["decision_id"], "decision_id")
    audience = token(data["audience"], "audience")
    row = db.execute(
        "SELECT * FROM packing_decisions WHERE decision_id=? AND audience=?", (identity, audience)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "unknown_decision", f"No fillable kit proposal for that audience")
    decision = dict(row)
    decision["candidates"] = json.loads(decision["candidates"])
    decision["exclusions"] = json.loads(decision["exclusions"])
    return public_result(decision)


def public_result(decision):
    result = {key: value for key, value in decision.items() if key not in {"audience", "digest"}}
    result["item_ids"] = [candidate["item_id"] for candidate in result["candidates"]]
    return result


def issue(db, data):
    if isinstance(data.get("request_ids"), list):
        # Joint multi-event recommendation shares the batch contract.
        from . import batch
        batch_data = {**data, "batch_id": data.get("batch_id") or data.get("decision_id")}
        return batch.issue(db, batch_data)
    identity = token(data["decision_id"], "decision_id")
    audience = token(data["audience"], "audience")
    request_id = token(data["request_id"], "request_id")
    now = instant(data["as_of"], "as_of")
    limit = integer(data.get("limit", 5), "limit", 1, 25)
    expected = data.get("request_revision")
    if expected is not None:
        expected = integer(expected, "request_revision", 1, 1000000)
    criteria_key = payload_hash([audience, request_id, now, limit, expected])
    stored = db.execute("SELECT audience,digest FROM packing_decisions WHERE decision_id=?",
                        (identity,)).fetchone()
    if stored:
        if tuple(stored) != (audience, criteria_key):
            raise ServiceError(409, "decision_conflict", "Decision identifiers cannot be reused")
        return read(db, data)
    request = profiles.authorize(profiles.get(db, request_id), audience)
    profiles.require_live(request, now)
    if expected is not None and expected != request["revision"]:
        raise ServiceError(409, "stale_request", "Refresh the packing request first")
    candidates, exclusions = evaluate(db, request, now)
    expiry = min(now + 600, request["valid_until"])
    candidates = candidates[:limit]
    db.execute("INSERT INTO packing_decisions VALUES(?,?,?,?,?,?,?,?,?)",
               (identity, request_id, request["revision"], audience, now, expiry,
                encode(candidates), encode(exclusions), criteria_key))
    return read(db, data)


def diagnose(db, data):
    request = profiles.read(db, data)
    now = instant(data["as_of"], "as_of")
    profiles.require_live(request, now)
    candidates, exclusions = evaluate(db, request, now)
    return {"request_revision": request["revision"], "eligible": len(candidates),
            "leading_score": candidates[0]["score"] if candidates else None,
            "exclusions": exclusions}


def decision_drift(db, data):
    old = read(db, data)
    request = profiles.authorize(profiles.get(db, old["request_id"]), data["audience"])
    now = instant(data["as_of"], "as_of")
    if now < old["as_of"]:
        raise ValueError("Drift checks cannot precede the original decision")
    profiles.require_live(request, now)
    candidates, _ = evaluate(db, request, now)
    versions = {x["item_id"]: x["item_revision"] for x in candidates}
    stale = [item["item_id"] for item in old["candidates"]
             if versions.get(item["item_id"]) != item["item_revision"]]
    return {"decision_id": old["decision_id"], "request_changed": old["request_revision"] != request["revision"],
            "stale_items": stale, "expired": now >= old["valid_until"]}
