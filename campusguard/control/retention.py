from __future__ import annotations

from .. import codec as c
from ..storage import Tx, unpack
from . import inventory, ledger

SEAL_BATCH_MAX = 1000
MINIMIZED_STATE = "sealed"


def merge_ranges(numbers: list[int]) -> list[dict]:
    if not numbers:
        return []
    ordered = sorted(set(numbers))
    ranges = []
    start = previous = ordered[0]
    for value in ordered[1:]:
        if value == previous + 1:
            previous = value
            continue
        ranges.append({"from": start, "through": previous})
        start = previous = value
    ranges.append({"from": start, "through": previous})
    return ranges


def unsealed_rows(tx: Tx, code: str, *, limit: int) -> list:
    return tx.rows(
        "SELECT sequence,kind,fingerprint,claimed_at,received_at,response FROM receipt "
        "WHERE gateway=? AND seal_id IS NULL ORDER BY sequence LIMIT ?",
        (code, limit),
    )


def held_sequences(tx: Tx, code: str) -> list[int]:
    return [row["sequence"] for row in tx.rows(
        "SELECT DISTINCT r.sequence FROM receipt r JOIN finding f "
        "ON f.gateway=r.gateway AND f.sequence=r.sequence "
        "WHERE r.gateway=? AND r.seal_id IS NULL AND f.state='open' ORDER BY r.sequence",
        (code,),
    )]


def response_generation(row) -> int:
    body = unpack(row["response"])
    if row["kind"] == "heartbeat":
        return body.get("expected_generation", 0)
    if row["kind"] == "ack":
        return body.get("generation", 0)
    return body.get("expected_generation", 0)


def commitment(code: str, seal_id: int, entries: list) -> str:
    return c.digest({
        "gateway": code, "seal_id": seal_id,
        "entries": [{"sequence": row["sequence"], "fingerprint": row["fingerprint"]} for row in entries],
    })


def minimized_response(row, seal_id: int, generation: int) -> str:
    return c.dump({
        "sequence": row["sequence"], "kind": row["kind"], "fingerprint": row["fingerprint"],
        "state": MINIMIZED_STATE, "seal_id": seal_id, "generation": generation,
    })


def plan(tx: Tx, code: str, *, limit: int) -> dict:
    inventory.gateway_record(tx, code)
    bound = c.integer(1, SEAL_BATCH_MAX)(limit)
    rows = unsealed_rows(tx, code, limit=bound)
    held = set(held_sequences(tx, code))
    eligible = [row for row in rows if row["sequence"] not in held]
    held_here = [row["sequence"] for row in rows if row["sequence"] in held]
    online_total = tx.one(
        "SELECT count(*) AS n, coalesce(max(sequence),0) AS head FROM receipt WHERE gateway=? AND seal_id IS NULL",
        (code,),
    )
    return {
        "gateway": code, "sampled_at": tx.now,
        "eligible": [{"sequence": row["sequence"], "kind": row["kind"]} for row in eligible],
        "held_back": merge_ranges(held_here),
        "open_exceptions": merge_ranges(sorted(held)),
        "online_ranges": merge_ranges([row["sequence"] for row in rows]),
        "online_total": online_total["n"], "online_head": online_total["head"],
        "more_online": online_total["n"] > len(rows),
    }


def seal_batch(tx: Tx, raw: dict) -> dict:
    item = c.object_of(raw, {
        "gateway": c.identifier, "operator": c.text(60),
        "limit": c.Optional(c.integer(1, SEAL_BATCH_MAX), SEAL_BATCH_MAX),
    })
    node = inventory.gateway_record(tx, item["gateway"])
    code = node["code"]
    rows = unsealed_rows(tx, code, limit=item["limit"])
    held = set(held_sequences(tx, code))
    entries = [row for row in rows if row["sequence"] not in held]
    if not entries:
        return {"gateway": code, "sealed": False, "reason": "nothing_eligible",
                "held_back": merge_ranges([row["sequence"] for row in rows if row["sequence"] in held])}
    next_id = tx.one("SELECT coalesce(max(seal_id),0)+1 AS n FROM seal WHERE gateway=?", (code,))["n"]
    generations = sorted({response_generation(row) for row in entries})
    held_here = sorted(row["sequence"] for row in rows if row["sequence"] in held)
    digest = commitment(code, next_id, entries)
    first, last = entries[0]["sequence"], entries[-1]["sequence"]
    tx.run(
        "INSERT INTO seal(gateway,seal_id,sealed_at,first_sequence,last_sequence,entry_count,"
        "generations,held_sequences,commitment,operator) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (code, next_id, tx.now, first, last, len(entries), c.dump(generations), c.dump(held_here),
         digest, item["operator"]),
    )
    for row in entries:
        tx.run(
            "UPDATE receipt SET seal_id=?,response=? WHERE gateway=? AND sequence=? AND seal_id IS NULL",
            (next_id, minimized_response(row, next_id, response_generation(row)), code, row["sequence"]),
        )
    ledger.write(tx, "receipts_sealed", code, {
        "seal_id": next_id, "entries": len(entries), "first": first, "last": last,
        "held_back": held_here, "generations": generations,
    })
    return {
        "gateway": code, "seal_id": next_id, "sealed": True, "first": first, "last": last,
        "entry_count": len(entries), "generations": generations,
        "held_back": merge_ranges(held_here), "commitment": digest, "sealed_at": tx.now,
    }


def seal_record(tx: Tx, code: str, seal_id: int):
    row = tx.one("SELECT * FROM seal WHERE gateway=? AND seal_id=?", (code, seal_id))
    if row is None:
        raise c.missing("封存批次")
    return row


def verify_seal(tx: Tx, code: str, seal_id: int) -> dict:
    inventory.gateway_record(tx, code)
    record = seal_record(tx, code, seal_id)
    entries = tx.rows(
        "SELECT sequence,kind,fingerprint,response FROM receipt WHERE gateway=? AND seal_id=? ORDER BY sequence",
        (code, seal_id),
    )
    problems = []
    if len(entries) != record["entry_count"]:
        problems.append("entry_count_mismatch")
    if c.digest({
        "gateway": code, "seal_id": seal_id,
        "entries": [{"sequence": row["sequence"], "fingerprint": row["fingerprint"]} for row in entries],
    }) != record["commitment"]:
        problems.append("commitment_mismatch")
    for row in entries:
        body = unpack(row["response"])
        if (body.get("state") != MINIMIZED_STATE or body.get("seal_id") != seal_id
                or body.get("sequence") != row["sequence"] or body.get("kind") != row["kind"]):
            problems.append("minimized_record_mismatch")
            break
    stored_held = unpack(record["held_sequences"])
    open_now = held_sequences(tx, code)
    still_open = [sequence for sequence in stored_held if sequence in open_now]
    released = [sequence for sequence in stored_held if sequence not in open_now]
    policy_releases = []
    for generation in unpack(record["generations"]):
        if generation == 0:
            continue
        plan = tx.one("SELECT generation,release,state FROM deployment WHERE gateway=? AND generation=?",
                      (code, generation))
        if plan is not None:
            policy_releases.append({"gateway": code, "generation": plan["generation"],
                                    "release": plan["release"], "state": plan["state"]})
    return {
        "gateway": code, "seal_id": seal_id, "valid": not problems, "problems": problems,
        "first": record["first_sequence"], "last": record["last_sequence"],
        "entry_count": len(entries), "sealed_at": record["sealed_at"],
        "generations": unpack(record["generations"]), "policy_releases": policy_releases,
        "held_back_at_seal": merge_ranges(stored_held),
        "still_under_investigation": merge_ranges(still_open),
        "released_for_followup": merge_ranges(released),
        "operator": record["operator"], "commitment": record["commitment"],
    }


def status(tx: Tx, code: str) -> dict:
    node = inventory.gateway_record(tx, code)
    seals = tx.rows("SELECT * FROM seal WHERE gateway=? ORDER BY seal_id", (code,))
    sealed_ranges = [{
        "seal_id": row["seal_id"], "from": row["first_sequence"], "through": row["last_sequence"],
        "entry_count": row["entry_count"], "sealed_at": row["sealed_at"],
        "generations": unpack(row["generations"]), "commitment": row["commitment"],
    } for row in seals]
    online = [row["sequence"] for row in tx.rows(
        "SELECT sequence FROM receipt WHERE gateway=? AND seal_id IS NULL ORDER BY sequence", (code,),
    )]
    return {
        "gateway": code, "stream_head": node["stream_head"], "sampled_at": tx.now,
        "sealed_ranges": sealed_ranges,
        "online_ranges": merge_ranges(online),
        "needs_evidence": merge_ranges(held_sequences(tx, code)),
    }
