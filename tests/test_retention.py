from campusguard import codec, exchange, wire
from campusguard.control import evidence, retention, snapshot, watch
from campusguard.gateway import delivery
from campusguard.storage import Storage

from support import KEYS, NORTH, SOUTH, START, Lab, flow, proposal


class Retention(Lab):
    def collect(self, now, *items):
        if items:
            self.sample(now, list(items))
        return self.queued(now)

    def test_seal_minimizes_clean_entries_but_keeps_open_exception_neighbors(self):
        self.deploy()
        self.sample(START + 20, [flow(), flow(tls_verified=False)])
        self.flush(START + 21)
        self.external(START + 22, "allow", flow(tls_verified=False))
        finding_batch = self.flush(START + 23)
        finding_seq = finding_batch["receipts"][0]["sequence"]
        with self.control.transact(START + 100) as tx:
            plan = retention.plan(tx, NORTH, limit=100)
            self.assertEqual([row["sequence"] for row in plan["eligible"]], [1, 2, 3])
            self.assertEqual(plan["held_back"], [{"from": 4, "through": 4}])
            self.assertEqual(plan["open_exceptions"], [{"from": 4, "through": 4}])
            sealed = retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
            self.assertTrue(sealed["sealed"])
            self.assertEqual((sealed["first"], sealed["last"], sealed["entry_count"]), (1, 3, 3))
            self.assertEqual(sealed["held_back"], [{"from": 4, "through": 4}])
            self.assertIn(1, sealed["generations"])
            detail = watch.explain(tx, NORTH, 2)
            self.assertEqual(detail["basis"], "sealed")
            self.assertEqual(detail["state"], "sealed")
            self.assertEqual(detail["seal_id"], 1)
            self.assertNotIn("expected", detail)
            self.assertNotIn("actual", detail)
            self.assertEqual(detail["findings"], [])
            kept = watch.explain(tx, NORTH, finding_seq)
            self.assertNotIn("basis", kept)
            self.assertTrue(kept["findings"])
        with self.control.transact(START + 101, writable=False) as tx:
            status = retention.status(tx, NORTH)
            self.assertEqual(status["sealed_ranges"][0]["from"], 1)
            self.assertEqual(status["online_ranges"], [{"from": 4, "through": 4}])
            self.assertEqual(status["needs_evidence"], [{"from": 4, "through": 4}])
            verdict = retention.verify_seal(tx, NORTH, 1)
            self.assertTrue(verdict["valid"])
            self.assertEqual(verdict["held_back_at_seal"], [{"from": 4, "through": 4}])
            self.assertEqual(verdict["still_under_investigation"], [{"from": 4, "through": 4}])
            self.assertEqual(verdict["policy_releases"][0]["release"], "first-week")

    def test_cross_segment_resend_confirms_real_delivery_without_reducing_attributes_to_gateway(self):
        self.deploy()
        self.sample(START + 20, [flow()])
        packets = self.queued()
        first = self.send(packets, START + 21)
        self.confirm(first, START + 21)
        with self.control.transact(START + 100) as tx:
            sealed = retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
            self.assertEqual(sealed["entry_count"], 2)
        # 网关继续产生新报文，月末转运包横跨已封存（1-2）与在线（3）
        self.sample(START + 101, [flow()])
        later = self.queued(START + 101)
        self.assertEqual([row["payload"]["sequence"] for row in later], [3])
        resent = self.send(packets + later, START + 102)
        receipts = resent["receipts"]
        self.assertEqual([(row["sequence"], row["basis"], row["replayed"]) for row in receipts], [
            (2, "sealed", True), (3, "online", False),
        ])
        sealed_answer = receipts[0]
        self.assertEqual(set(sealed_answer), {"sequence", "fingerprint", "kind", "replayed", "basis",
                                              "seal_id", "state", "generation"})
        self.assertNotIn("expected", sealed_answer)
        self.assertNotIn("findings", sealed_answer)
        body = resent["confirmation"]["payload"]
        self.assertEqual([(row["basis"], row.get("seal_id")) for row in body["receipts"]], [
            ("sealed", 1), ("online", None),
        ])
        with self.nodes[NORTH].transact(START + 102) as tx:
            sync = delivery.synchronize(tx, resent["confirmation"], KEYS[NORTH])
            self.assertEqual(sync["acknowledged"], 3)
            # 序号 2 曾在线确认，封存凭证在此补登台账；序号 3 为本次在线确认
            self.assertEqual(sync["sealed_confirmed"], 1)
            self.assertEqual(sync["online_confirmed"], 1)
            self.assertEqual(sync["remaining"], 0)
            ledger = delivery.sealed_entries(tx, KEYS[NORTH], after=0, limit=10)
            self.assertEqual([row["sequence"] for row in ledger["entries"]], [2])
            self.assertEqual({row["seal_id"] for row in ledger["entries"]}, {1})
        # 再次重放整个确认是幂等的
        again = self.send(packets + later, START + 103)
        with self.nodes[NORTH].transact(START + 103) as tx:
            replay = delivery.synchronize(tx, again["confirmation"], KEYS[NORTH])
            self.assertEqual(replay["acknowledged"], 3)
            self.assertEqual((replay["online_confirmed"], replay["sealed_confirmed"]), (0, 0))

    def test_same_sequence_different_content_still_conflicts_after_seal(self):
        self.deploy()
        self.sample(START + 20, [flow()])
        packets = self.queued()
        first = self.send(packets, START + 21)
        self.confirm(first, START + 21)
        with self.control.transact(START + 100) as tx:
            retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
        forged = self.sign_change(packets[-1], at=START + 19)
        self.failure("sequence_conflict", self.send, [forged], START + 101)

    def test_missing_or_mismatched_cross_segment_voucher_cannot_clear_whole_package(self):
        self.deploy()
        self.sample(START + 20, [flow()])
        packets = self.queued()
        # 控制端已收录，但网关尚未拿到确认即发生封存
        self.send(packets, START + 21)
        with self.control.transact(START + 100) as tx:
            retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
        # 网关继续产生新报文；月末转运包由已封存的旧批次与在线新批次组成
        self.sample(START + 101, [flow()])
        later = [packet for packet in self.queued(START + 101)
                 if packet["payload"]["sequence"] > packets[-1]["payload"]["sequence"]]
        resent = self.send(packets, START + 102)
        online = self.send(later, START + 102)
        body = {
            "kind": "upload_confirmation", "gateway": NORTH,
            "receipts": resent["confirmation"]["payload"]["receipts"]
            + online["confirmation"]["payload"]["receipts"],
        }
        combined = wire.send(body, "controller", KEYS[NORTH])
        self.assertEqual([row["sequence"] for row in body["receipts"]], [2, 3])
        self.assertEqual([row["basis"] for row in body["receipts"]], ["sealed", "online"])
        # 缺序号 2 的凭证：跨段缺口不能清空整包
        gap = wire.send({**body, "receipts": [body["receipts"][1]]}, "controller", KEYS[NORTH])
        with self.nodes[NORTH].transact(START + 102) as tx:
            self.failure("confirmation_gap", delivery.synchronize, tx, gap, KEYS[NORTH])
            self.assertEqual(delivery.appliance(tx)["acknowledged"], 1)
        # 封存凭证指纹与本地文件不符：不能依据较大序号清空
        wrong = dict(body["receipts"][0], fingerprint="1" * 64)
        tampered = wire.send({**body, "receipts": [wrong, body["receipts"][1]]},
                             "controller", KEYS[NORTH])
        with self.nodes[NORTH].transact(START + 102) as tx:
            self.failure("confirmation_mismatch", delivery.synchronize, tx, tampered, KEYS[NORTH])
            self.assertEqual(delivery.appliance(tx)["acknowledged"], 1)
            self.assertEqual(delivery.sealed_entries(tx, KEYS[NORTH], after=0, limit=10)["entries"], [])
        # 合法凭证仍可完成同步，封存序号进入网关封存台账
        with self.nodes[NORTH].transact(START + 103) as tx:
            result = delivery.synchronize(tx, combined, KEYS[NORTH])
            self.assertEqual(result["acknowledged"], 3)
            self.assertEqual(result["sealed_confirmed"], 1)
            self.assertEqual(result["online_confirmed"], 1)
            self.assertEqual(
                [row["sequence"] for row in delivery.sealed_entries(tx, KEYS[NORTH], after=0, limit=10)["entries"]],
                [2],
            )

    def test_sealed_replay_does_not_regenerate_findings_or_advance_stream(self):
        self.deploy()
        # 无异常报文，封存后重放只回最小属性；另有一条开放例外报文始终在线
        self.sample(START + 20, [flow()])
        self.external(START + 21, "allow", flow(tls_verified=False))
        packets = self.queued()
        first = self.send(packets, START + 22)
        self.confirm(first, START + 22)
        with self.control.transact(START + 100) as tx:
            sealed = retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
            # 只有无异常的序号 1（ack）、2（正常 flow）被封存，例外序号 3 保留
            self.assertEqual(sealed["entry_count"], 2)
            head_before = tx.one("SELECT stream_head FROM gateway WHERE code=?", (NORTH,))["stream_head"]
            findings_before = tx.one("SELECT count(*) AS n FROM finding")["n"]
        clean_packets = [packet for packet in packets if packet["payload"]["sequence"] <= 2]
        replay = self.send(clean_packets, START + 101)
        self.assertTrue(all(row["replayed"] for row in replay["receipts"]))
        with self.control.transact(START + 101, writable=False) as tx:
            self.assertEqual(tx.one("SELECT stream_head FROM gateway WHERE code=?", (NORTH,))["stream_head"],
                             head_before)
            self.assertEqual(tx.one("SELECT count(*) AS n FROM finding")["n"], findings_before)
        # 封存重放只回最小属性，不携带裁决详情或通讯属性，也不重新生成异常
        self.assertTrue(replay["receipts"])
        self.assertTrue(all(row.get("basis") == "sealed" for row in replay["receipts"]))
        self.assertTrue(all("expected" not in row and "actual" not in row for row in replay["receipts"]))

    def test_closing_case_releases_hold_and_followup_seal_uses_minimal_evidence(self):
        self.deploy()
        self.sample(START + 20, [flow()])
        self.flush(START + 21)
        self.external(START + 22, "allow", flow(tls_verified=False))
        second = self.flush(START + 23)
        open_seq = second["receipts"][0]["sequence"]
        from campusguard.control import reports, triage
        with self.control.transact(START + 100) as tx:
            first_seal = retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
            self.assertEqual(first_seal["entry_count"], 2)
            card = triage.queue(tx, site=None, limit=5, after_rank=0, after_id=0)["open"][0]
            reports.close(tx, card["id"], "案件办结", gateway=NORTH)
        with self.control.transact(START + 101) as tx:
            verdict = retention.verify_seal(tx, NORTH, 1)
            self.assertEqual(verdict["still_under_investigation"], [])
            self.assertEqual(verdict["released_for_followup"], [{"from": open_seq, "through": open_seq}])
            follow = retention.seal_batch(tx, {"gateway": NORTH, "operator": "后续办理"})
            self.assertTrue(follow["sealed"])
            self.assertEqual((follow["first"], follow["last"], follow["entry_count"]), (3, 3, 1))
            self.assertEqual(follow["held_back"], [])
            self.assertTrue(retention.verify_seal(tx, NORTH, 2)["valid"])

    def test_sealing_is_independent_per_gateway_and_survives_archive_verification(self):
        self.deploy(code=NORTH)
        south_item = proposal("south-week", codes=[SOUTH],
                              grants=[{"segment": "south-lab", "endpoint": "render-service",
                                       "from": START + 10, "until": START + 4790}])
        self.deploy(south_item, START + 1, code=SOUTH)
        self.sample(START + 20, [flow()], code=NORTH)
        self.sample(START + 20, [flow()], code=SOUTH)
        self.flush(START + 21, NORTH)
        self.flush(START + 21, SOUTH)
        with self.control.transact(START + 100) as tx:
            north_seal = retention.seal_batch(tx, {"gateway": NORTH, "operator": "甲"})
            self.assertEqual(north_seal["seal_id"], 1)
            south_status = retention.status(tx, SOUTH)
            self.assertEqual(south_status["sealed_ranges"], [])
        with self.control.transact(START + 100) as tx:
            south_seal = retention.seal_batch(tx, {"gateway": SOUTH, "operator": "乙"})
            self.assertEqual(south_seal["seal_id"], 1)
        archive = self.root / "audit-copy.sqlite"
        snapshot.backup(self.control, archive)
        inspected = snapshot.inspect(archive)
        self.assertEqual(inspected["counts"]["seal"], 2)
        stored = Storage(archive, "control")
        with stored.transact(START + 101) as tx:
            self.assertTrue(retention.verify_seal(tx, NORTH, 1)["valid"])
            self.assertTrue(retention.verify_seal(tx, SOUTH, 1)["valid"])

    def test_commitment_tampering_is_detected_and_held_entries_stay_online(self):
        self.deploy()
        self.sample(START + 20, [flow()])
        self.flush(START + 21)
        with self.control.transact(START + 100) as tx:
            retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
        with self.control.connect() as db:
            db.execute("UPDATE seal SET commitment=? WHERE gateway=? AND seal_id=1", ("0" * 64, NORTH))
        with self.control.transact(START + 101, writable=False) as tx:
            verdict = retention.verify_seal(tx, NORTH, 1)
            self.assertFalse(verdict["valid"])
            self.assertIn("commitment_mismatch", verdict["problems"])
        self.failure("invalid_archive", snapshot.inspect, self.control.path)

    def test_sealed_voucher_requires_consistent_basis_and_seal_identifier(self):
        self.deploy()
        self.sample(START + 20, [flow()])
        packets = self.queued()
        first = self.send(packets, START + 21)
        self.confirm(first, START + 21)
        with self.control.transact(START + 100) as tx:
            retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
        body = self.send(packets, START + 101)["confirmation"]["payload"]
        missing_seal = wire.send(
            {**body, "receipts": [{**body["receipts"][0], "seal_id": None}]}, "controller", KEYS[NORTH],
        )
        with self.nodes[NORTH].transact(START + 101) as tx:
            self.failure("invalid_input", delivery.synchronize, tx, missing_seal, KEYS[NORTH])
        online_with_seal = wire.send(
            {**body, "receipts": [{**body["receipts"][0], "basis": "online", "seal_id": 1}]},
            "controller", KEYS[NORTH],
        )
        with self.nodes[NORTH].transact(START + 101) as tx:
            self.failure("invalid_input", delivery.synchronize, tx, online_with_seal, KEYS[NORTH])

    def test_closed_case_sealed_replay_keeps_reference_without_attributes_or_new_findings(self):
        from campusguard.control import reports, triage
        self.deploy()
        self.external(START + 20, "allow", flow(tls_verified=False))
        packets = self.queued()
        first = self.send(packets, START + 21)
        self.confirm(first, START + 21)
        with self.control.transact(START + 22) as tx:
            card = triage.queue(tx, site=None, limit=5, after_rank=0, after_id=0)["open"][0]
            reports.close(tx, card["id"], "案件办结", gateway=NORTH)
        with self.control.transact(START + 100) as tx:
            retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
            findings_before = tx.one("SELECT count(*) AS n FROM finding")["n"]
        self.send(packets, START + 101)
        with self.control.transact(START + 102, writable=False) as tx:
            self.assertEqual(tx.one("SELECT count(*) AS n FROM finding")["n"], findings_before)
            detail = watch.explain(tx, NORTH, 2)
            self.assertEqual(detail["basis"], "sealed")
            self.assertEqual([item["state"] for item in detail["findings"]], ["closed"])
            rendered = str(detail)
            self.assertNotIn("192.0.2", rendered)
            self.assertNotIn("expected", detail)
            self.assertNotIn("actual", detail)

    def test_empty_and_unknown_gateway_seal_requests_are_safe(self):
        with self.control.transact(START) as tx:
            self.assertFalse(retention.seal_batch(tx, {"gateway": NORTH, "operator": "甲"})["sealed"])
            self.failure("not_found", retention.plan, tx, "unknown-edge", limit=10)
            self.failure("not_found", retention.seal_batch, tx,
                         {"gateway": "unknown-edge", "operator": "甲"})
            self.failure("not_found", retention.verify_seal, tx, NORTH, 99)

    def test_file_exchange_carries_sealed_basis_through_retry_convention(self):
        self.deploy()
        folder = self.root / "handoff"
        folder.mkdir()
        key = KEYS[NORTH]
        self.sample(START + 20, [flow()])
        outgoing = exchange.outbound_observations(self.nodes[NORTH], folder, key, START + 21, 50)
        transfer = folder / f"upload.{NORTH}.{outgoing['first']}.{outgoing['last']}.json"
        # 控制端已收录并写出凭证，但凭证文件在交接中遗失，网关始终未确认
        lost_folder = self.root / "lost"
        lost_folder.mkdir()
        exchange.inbound_observations(self.control, transfer, lost_folder, key, START + 21)
        with self.control.transact(START + 100) as tx:
            retention.seal_batch(tx, {"gateway": NORTH, "operator": "审计值班"})
        # 网关重发同一旧转运包：文件名与序号范围约定不变，新一轮凭证写入独立目录
        repeat_folder = self.root / "handoff-sealed"
        repeat_folder.mkdir()
        repeated = exchange.inbound_observations(self.control, transfer, repeat_folder, key, START + 101)
        self.assertEqual(repeated["count"], outgoing["count"])
        sealed_confirm = repeat_folder / f"confirm.{NORTH}.{outgoing['first']}.{outgoing['last']}.json"
        voucher = codec.parse(sealed_confirm.read_bytes())["payload"]
        self.assertTrue(all(row["basis"] == "sealed" for row in voucher["receipts"]))
        result = exchange.inbound_confirmation(self.nodes[NORTH], sealed_confirm, key, START + 101)
        self.assertEqual(result["sealed_confirmed"], outgoing["count"])
        self.assertEqual(result["remaining"], 0)
        # 同一封存凭证再次收取是幂等的，且 outbox 已清空
        again = exchange.inbound_confirmation(self.nodes[NORTH], sealed_confirm, key, START + 102)
        self.assertEqual(again["acknowledged"], outgoing["last"])
        self.assertEqual(exchange.outbound_observations(self.nodes[NORTH], folder, key, START + 102, 50)["path"], None)
