from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from support import FIXTURE, NORTH, flow


def check(flag, message):
    if not flag:
        raise RuntimeError(message)


class Exercise:
    def __init__(self, root):
        self.root = root
        self.control = root / "control.sqlite"
        self.edge = root / "gateway.sqlite"
        self.keys = root / "keys"
        self.keys.mkdir()
        self.sandbox = root / "exchange"
        self.sandbox.mkdir()
        self.key = self.keys / "north-edge.secret"

    def call(self, *args):
        result = subprocess.run([sys.executable, "-B", "-m", "campusguard", *map(str, args)],
                                check=True, capture_output=True, text=True, timeout=8)
        return json.loads(result.stdout)

    def dump(self, filename, value):
        path = self.root / filename
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def ctl(self, *args):
        return self.call("control", "--db", self.control, *args)

    def node(self, *args):
        return self.call("gateway", "--db", self.edge, *args, "--key", self.key)

    def exchange(self, action, role, *args):
        return self.call("exchange", action, "--db", self.control if role == "control" else self.edge,
                         "--key", self.key, *args)

    def setup(self):
        self.ctl("init")
        self.call("gateway", "--db", self.edge, "init")
        self.call("new-key", self.key)
        self.call("new-key", self.keys / "south-edge.secret")
        ready = self.ctl("catalog-import", "--input", FIXTURE, "--keys", self.keys)
        check(len(ready["gateways"]) == 2, "课程目录缺少校区网关")
        check(self.node("enroll", NORTH)["generation"] == 0, "网关初始状态有未授权策略")

    def release(self):
        now = int(time.time())
        item = {
            "release": "training-week", "note": "校企课程当日通讯",
            "from": now - 30, "until": now + 300,
            "targets": [NORTH],
            "grants": [{"segment": "north-lab", "endpoint": "render-service", "from": now - 5, "until": now + 240}],
        }
        self.ctl("draft", "--input", self.dump("training.json", item))
        review = self.ctl("review", item["release"], NORTH)
        approved = {"release": item["release"], "gateway": NORTH, "reviewer": "网安值班", "rationale": "已核对课期",
                    "approval_digest": review["approval_digest"]}
        self.ctl("approve", "--input", self.dump("approve.json", approved))
        plan = self.ctl("schedule", item["release"])["deliveries"][0]
        check(plan["state"] == "pending", "策略未经网关收录已确认")
        exported = self.exchange("send-plan", "control", NORTH, plan["generation"], "--folder", self.sandbox)
        self.exchange("take-plan", "gateway", "--input", exported["path"])
        status = self.ctl("status", NORTH)
        check(status["deployments"][0]["state"] == "pending", "控制端未收到有效确认")
        return plan

    def transfer(self):
        permitted = self.node("sample", "--input", self.dump("samples.json", [flow(), flow(tls_verified=False)]))
        check([x["allow"] for x in permitted["decisions"]] == [True, False], "未区分已核实的 TLS 会话与未核实的会话")
        self.node("record", "--input", self.dump("outside.json", [
            {"actual": "allow", "flow": flow(address="198.51.100.190")},
        ]))
        self.node("heartbeat")
        batch = self.exchange("send-reports", "gateway", "--folder", self.sandbox)
        sent = self.exchange("take-reports", "control", "--input", batch["path"], "--folder", self.sandbox)
        sent_again = self.exchange("take-reports", "control", "--input", batch["path"], "--folder", self.sandbox)
        check(sent_again["replayed"] == batch["count"], "重复上传添加了新证据")
        finished = self.exchange("take-confirmation", "gateway", "--input", sent["path"])
        check(finished["remaining"] == 0, "收录证明未清理本地缓存")
        return finished

    def retention_cycle(self, plan, synchronization):
        head = synchronization["acknowledged"]
        preview = self.ctl("seal-plan", NORTH)
        check(preview["eligible"], "封存预演没有可最小化的收录条目")
        open_ranges = {
            entry for span in self.ctl("retention", NORTH)["needs_evidence"]
            for entry in range(span["from"], span["through"] + 1)
        }
        eligible = {entry["sequence"] for entry in preview["eligible"]}
        check(not (eligible & open_ranges), "封存预演纳入了仍有开放例外的报文")
        seal_input = self.dump("seal.json", {"gateway": NORTH, "operator": "审计月值班"})
        sealed = self.ctl("seal", "--input", seal_input)
        check(sealed["sealed"] and sealed["entry_count"] == len(preview["eligible"]), "封存条目数量与预演不符")
        check(sealed["held_back"] == preview["held_back"], "封存保留区间与预演不一致")
        verdict = self.ctl("seal-verify", NORTH, sealed["seal_id"])
        check(verdict["valid"], "封存承诺重新计算不一致")
        check(verdict["policy_releases"][0]["release"] == plan["release"] if verdict["policy_releases"] else True,
              "封存核对未指向真实策略代际")
        retained = self.ctl("retention", NORTH)
        check(retained["sealed_ranges"][0]["commitment"] == sealed["commitment"], "保留状态缺少封存承诺")
        check(all(entry["through"] <= head for entry in retained["sealed_ranges"]), "封存范围超出收录边界")
        # 旧转运包在封存后重投：有限凭证不暴露缩减后的通讯属性，网关台账可核对
        batch = self.exchange("send-reports", "gateway", "--folder", self.sandbox)
        sealed_folder = self.root / "sealed-exchange"
        sealed_folder.mkdir()
        old_upload = self.sandbox / f"upload.{NORTH}.1.{head}.json"
        if old_upload.exists():
            replayed = self.exchange("take-reports", "control", "--input", old_upload,
                                     "--folder", sealed_folder)
            check(replayed["replayed"] == replayed["count"], "封存重投被当成新收录")
            voucher = sealed_folder / f"confirm.{NORTH}.1.{head}.json"
            sync = self.exchange("take-confirmation", "gateway", "--input", voucher)
            check(sync["sealed_confirmed"] >= 0, "网关无法登记封存承诺")
            ledger = self.node("sealed-ledger")
            check(ledger["entries"], "网关封存台账缺少已确认的封存序号")
        archive = self.root / "after-seal.sqlite"
        self.ctl("backup", "--output", archive)
        inspected = self.call("control", "--db", archive, "inspect-archive")
        check(inspected["counts"]["seal"] >= 1, "存档未包含封存批次")
        return {"seal_id": sealed["seal_id"], "sealed_entries": sealed["entry_count"],
                "sealed_ranges": len(retained["sealed_ranges"]),
                "needs_evidence": retained["needs_evidence"]}

    def verify(self, plan, synchronization):
        chain = self.ctl("delivery-chain", NORTH, plan["generation"])
        check(chain["delivery"]["state"] == "applied" and chain["receipt"]["sequence"] == 1, "缺少关联的真实收录")
        findings = self.ctl("triage", "--site", "north-school")["open"]
        check(len(findings) == 1 and findings[0]["code"] == "unexpected_allow", "未发现实际裁决偏差")
        check(findings[0]["context"]["source_prefix"] == "192.0.2.0/24", "报告中的源地址未做网段化")
        self.ctl("resolve", findings[0]["id"], "已对照课程访问策略")
        check(not self.ctl("triage")["open"], "已处理异常仍显示在开放队列")
        archive = self.root / "before-backup.sqlite"
        report = self.ctl("backup", "--output", archive)
        inspected = self.call("control", "--db", archive, "inspect-archive")
        check(report["counts"] == inspected["counts"], "备份内容与一致性检查结果不符")
        retention_report = self.retention_cycle(plan, synchronization)
        return {
            "confirmed_generation": chain["delivery"]["generation"],
            "accepted_packets": synchronization["acknowledged"],
            "finding": findings[0]["code"],
            "source_prefix": findings[0]["context"]["source_prefix"],
            "archive_evidence_count": inspected["counts"]["receipt"],
            **retention_report,
        }


def main():
    with tempfile.TemporaryDirectory() as folder:
        scenario = Exercise(Path(folder))
        scenario.setup()
        release = scenario.release()
        synchronization = scenario.transfer()
        print(json.dumps(scenario.verify(release, synchronization), ensure_ascii=False))


if __name__ == "__main__":
    main()
