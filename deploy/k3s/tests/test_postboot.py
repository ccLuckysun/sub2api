"""Post-reboot app, receipt, and snapshot invariants."""

import json
import sys
import unittest
from unittest.mock import patch

import business
import offline
import recovery
import yaml
from core import Blocked, cmd, sha


class Postboot(unittest.TestCase):
    def test_aggregate_matches_original_wire_bytes(self):
        raw = "totals|1|1.0\nbilled|1|0.1\ndifferences|0\nuser|1|0.9\nclaim|1|2|3\n"
        out = json.loads(cmd(sys.executable, "-c", business.SNAPSHOT_DIGEST, data=raw))
        self.assertEqual(
            out, {"totals": raw.splitlines()[:3], "sha256": sha(raw.strip().encode())}
        )

    def test_backup_receipt_timestamp_and_validation(self):
        with patch("recovery.ssh") as send:
            remote = {"file": "20260101T000000Z.age", "sha256": "a" * 64}
            self.assertEqual(recovery.acknowledge_copy(remote), 1767225600)
            self.assertIn("sha256sum -c", send.call_args.kwargs["data"])
            self.assertIn(
                "p2a_offsite_backup_timestamp 1767225600", send.call_args.kwargs["data"]
            )
            cmd("bash", "-n", data=send.call_args.kwargs["data"])
            for bad in ({"file": "../20260101T000000Z.age"}, {"sha256": "bad"}):
                self.assertRaises(
                    Blocked, recovery.acknowledge_copy, dict(remote, **bad)
                )
            send.assert_called_once()

    def test_ops_metrics_not_samples(self):
        doc = next(
            i
            for i in yaml.safe_load_all(offline.render("app"))
            if i["kind"] == "Deployment"
        )
        env = {
            e["name"]: e.get("value")
            for e in doc["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertEqual(env["MONITORING_METRICS_ENABLED"], "true")
        self.assertEqual(env["MONITORING_OPS_METRICS_ENABLED"], "true")
        self.assertEqual(env["MONITORING_OPS_SAMPLES_ENABLED"], "false")

    def test_exact_roundtrip_rejects_corruption_and_timeout(self):
        import time

        import cases

        data = b"".join(bytes([i]) * (2 * 1024 * 1024) for i in range(4))

        def send(_command, *, data, timeout, binary):
            self.assertTrue(binary and 0 < timeout <= 420)
            return data

        with patch("cases.ssh", side_effect=send) as ssh:
            self.assertEqual(cases.roundtrip(data, time.monotonic() + 420), sha(data))
            self.assertEqual(ssh.call_count, 4)
            self.assertRaises(Blocked, cases.roundtrip, data, time.monotonic() - 1)
        with patch("cases.ssh", return_value=b"x" * (2 * 1024 * 1024)):
            self.assertRaises(Blocked, cases.roundtrip, data, time.monotonic() + 420)

    def test_reuse_only_bound_complete_proof_in_same_run(self):
        import tempfile
        from pathlib import Path

        import cases
        import core

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("cases.E", Path(tmp)),
            patch("core.E", Path(tmp)),
        ):
            folder = core.evidence("cluster")
            proof = {
                "bytes": 8388608,
                "sent": "a" * 64,
                "received": "a" * 64,
                "binding": "registered",
            }
            core.save(folder / "transfer.json", proof)
            verdict = {
                "run": core.RUN,
                "case": "cluster",
                "status": "PASS",
                "exit": 0,
                "recovered": True,
                "actual": {"roundtripBytes": 8388608},
                "evidence": {"transfer.json": core.digest(folder / "transfer.json")},
            }
            core.save(folder / "verdict.json", verdict)
            self.assertEqual(
                cases.prior_transfer(1, "registered")["sha256"], proof["sent"]
            )
            self.assertRaises(Blocked, cases.prior_transfer, 1, "different")
            for wrong in (
                {"run": "another"},
                {"status": "FAIL"},
                {"actual": {"roundtripBytes": 65536}},
            ):
                core.save(folder / "verdict.json", dict(verdict, **wrong), True)
                self.assertRaises(Blocked, cases.prior_transfer, 1, "registered")
            core.save(folder / "verdict.json", verdict, True)
            core.save(folder / "transfer.json", dict(proof, received="b" * 64), True)
            self.assertRaises(Blocked, cases.prior_transfer, 1, "registered")
            verdict["evidence"]["transfer.json"] = core.digest(folder / "transfer.json")
            core.save(folder / "verdict.json", verdict, True)
            self.assertRaises(Blocked, cases.prior_transfer, 1, "registered")

    def test_full_integrity_is_not_a_speed_gate(self):
        import cases

        data = b"q" * 65536
        with (
            patch("cases.ssh", side_effect=lambda *args, **kw: kw["data"]),
            patch("cases.time.monotonic", side_effect=[1, 1, 1, 1, 500]),
        ):
            self.assertEqual(cases.roundtrip(data, 420), sha(data))
