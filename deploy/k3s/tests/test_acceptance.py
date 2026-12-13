"""Phase 2A v1.1. Use temporary evidence only. No cluster calls."""

import contextlib
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import capacity
import core
import offline
from core import Blocked, K, digest, read, save


class Acceptance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.e = Path(temp.name)
        self.enterContext(patch("core.E", self.e))
        self.enterContext(patch("offline.E", self.e))
        self.enterContext(patch("core.P", self.e))
        self.enterContext(patch("core.source_digest", return_value="fixture"))
        self.enterContext(patch("cases.backup_gate"))
        self.enterContext(patch("business.reconcile"))
        self.enterContext(patch("core.ssh", return_value=""))
        self.enterContext(
            patch(
                "core.get", return_value={"items": [], "status": {"readyReplicas": 1}}
            )
        )
        self.verify = runpy.run_path(str(K / "bin/p2a"))["verify"]
        self.required = {
            "offline",
            "cluster",
            "persistence",
            "isolation",
            "bootstrap",
            "smoke",
            "monitoring",
            "acme-staging",
            "edge",
            "business",
            "billing",
            "streams",
            "backup-now",
            "backup-pull",
            "fault-pg",
            "fault-redis",
            "drain",
            "release",
            "reconcile",
            "compare-restored",
            "restore",
            "restore-smoke",
            "restore-stop",
            "load",
        }
        for case in self.required:
            self.attempt(case)

    def attempt(self, case, status="PASS"):
        folder = core.evidence(case)
        actual = {"inputs": "fixture"}
        save(folder / "result.json", actual)
        save(
            folder / "verdict.json",
            {
                "run": core.RUN,
                "case": case,
                "status": status,
                "recovered": True,
                "exit": 0,
                "actual": actual,
                "evidence": {"result.json": digest(folder / "result.json")},
            },
        )

    def test_no_observe_required(self):
        self.assertEqual(set(self.verify()["verified"]), self.required)
        self.attempt("observe")
        self.assertEqual(set(self.verify()["verified"]), self.required)

    def test_observe_failure_or_interruption_blocks(self):
        self.attempt("observe", "FAIL")
        self.assertRaises(Blocked, self.verify)
        core.evidence("observe")
        self.assertRaises(FileNotFoundError, self.verify)

    def test_missing_and_failed_required(self):
        for name in self.required:
            with self.subTest(case=name):
                path = self.e / name
                path.rename(self.e / "removed")
                self.assertRaises(FileNotFoundError, self.verify)
                (self.e / "removed").rename(path)
                self.attempt(name, "FAIL")
                self.assertRaises(Blocked, self.verify)
                self.attempt(name)

    def test_residual_fault_and_evidence_drift(self):
        (self.e / "fault.active").touch()
        self.assertRaises(Blocked, self.verify)
        (self.e / "fault.active").unlink()
        (self.e / "load/1/result.json").write_text("{}")
        self.assertRaises(Blocked, self.verify)


class LoadProfiles(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.e = Path(temp.name)
        self.enterContext(patch("offline.E", self.e))
        self.short = self.e / offline.SHORT
        self.full = self.e / offline.FULL
        self.freeze(self.full, read(K / "env/reference.json"))
        self.freeze(self.short, read(K / "env/reference-short.json"))

    def freeze(self, path, data):
        path.write_text(json.dumps(data))
        path.with_suffix(".sha256").write_text(digest(path))

    def test_windows_and_intensities(self):
        for path, minutes, backup in [
            (self.short, [5, 3, 15, 2, 5], 10),
            (self.full, [15, 10, 60, 5, 15], 30),
        ]:
            windows = capacity.windows(offline.profile(path))
            self.assertEqual([s[1] for s in windows], [m * 60 for m in minutes])
            self.assertEqual(windows[2][-1], backup * 60)
            self.assertEqual(
                [s[2:5] for s in windows],
                [(0, 0, 0), (1, 2, 1), (5, 10, 2), (7.5, 10, 2), (0, 0, 0)],
            )

    def test_short_never_target_or_reduced(self):
        ref = read(self.short)
        for changes in [
            {"mode": "target", "source": "test peak"},
            {"http_rps": 1},
            {"backup_after_minutes": 5},
            {"http_p95_ms": 5000},
            {"sample_seconds": 0},
        ]:
            self.freeze(self.short, dict(ref, **changes))
            self.assertRaises(Blocked, offline.profile, self.short)

    def test_target_requires_complete_windows(self):
        p = dict(read(self.full), mode="target", source="synthetic unit test")
        self.freeze(self.full, p)
        self.assertEqual(offline.profile(self.full), p)
        for field in ["warmup_minutes", "steady_minutes", "burst_minutes"]:
            self.freeze(self.full, dict(p, **{field: 1}))
            self.assertRaises(Blocked, offline.profile, self.full)

    def test_missing_drift_or_other_run(self):
        self.assertRaises(Blocked, offline.profile, None)
        other = self.e / "other.json"
        self.freeze(other, read(self.short))
        self.assertRaises(Blocked, offline.profile, other)
        self.short.write_text("{}")
        self.assertRaises(Blocked, offline.profile, self.short)
        self.short.with_suffix(".sha256").unlink()
        self.assertRaises(FileNotFoundError, offline.profile, self.short)

    def test_started_load_cannot_switch_after_interruption(self):
        attempt = self.e / "load/1"
        attempt.mkdir(parents=True)
        profiles = {p.name: digest(p) for p in [self.full, self.short]}
        with (
            patch("capacity.latest", return_value={"profiles": profiles}),
            patch("cases.backup_gate"),
            patch("capacity.mutex", return_value=contextlib.nullcontext()),
            patch("business.forward", return_value=contextlib.nullcontext()),
            patch("capacity.window", side_effect=TimeoutError) as window,
        ):
            self.assertRaises(TimeoutError, capacity.load, attempt, self.short)
            self.assertEqual(read(attempt / "profile.json"), read(self.short))
            self.assertRaises(Blocked, capacity.load, attempt, self.full)
            self.assertEqual(window.call_count, 1)

    def test_backup_starts_in_window_and_must_verify_even_if_slow(self):
        meta = {
            "file": "test.age",
            "sha256": "test",
            "localDataRead": True,
            "localTocLines": 12,
            "verified": 1234,
        }
        with (
            patch("recovery.backup_now", return_value=meta),
            patch("recovery.pull", return_value=meta) as pull,
            patch(
                "capacity.time.monotonic",
                side_effect=[
                    601,
                    615,
                    890,
                    601,
                    624,
                    980,
                    601,
                    901,
                    601,
                    620,
                    940,
                    601,
                    621,
                    982,
                    901,
                ],
            ),
        ):
            self.assertEqual(capacity.steady_backup(0, 900)["overrunSeconds"], 0)
            slow = capacity.steady_backup(0, 900)
            self.assertEqual(
                (slow["pullStartOffset"], slow["overrunSeconds"]), (624, 80)
            )
            self.assertRaises(Blocked, capacity.steady_backup, 0, 900)
            self.assertEqual(pull.call_count, 2)
            pull.return_value = dict(meta, sha256="other")
            self.assertRaises(Blocked, capacity.steady_backup, 0, 900)
            pull.return_value = dict(meta, localDataRead=False)
            self.assertRaises(Blocked, capacity.steady_backup, 0, 900)
            self.assertRaises(Blocked, capacity.steady_backup, 0, 900)


class Sampling(unittest.TestCase):
    def setUp(self):
        self.working = dict.fromkeys(
            [
                "prometheus",
                "alertmanager",
                "grafana",
                "node-exporter",
                "kube-state-metrics",
            ],
            30,
        )
        self.row = {
            "ts": 0,
            "pg": 5,
            "redis": 1024,
            "disk": 0.8,
            "working": self.working,
            "available": 1024,
            "pressure": "False",
            "evictions": 0,
            "redisOOM": "count=0",
            "restarts": 0,
        }

    def test_sample_guards(self):
        capacity.validate_sample(self.row, self.working)
        for changes in [
            {"pg": 56},
            {"redis": 256 * 1048576},
            {"disk": 0.19},
            {"pressure": "True"},
            {"evictions": 1},
            {"redisOOM": "count=1"},
            {"working": {}},
            {"working": dict.fromkeys(self.working, 171)},
        ]:
            with self.subTest(changes=changes):
                self.assertRaises(
                    Blocked,
                    capacity.validate_sample,
                    dict(self.row, **changes),
                    self.working,
                )

    def test_gap_is_not_backfilled(self):
        import threading

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("capacity.latest", return_value={"limits": self.working}),
        ):
            self.assertRaises(
                Blocked,
                capacity.collect_window,
                Path(tmp),
                {"steady": (15, 1)},
                5,
                [dict(self.row, slot=0), dict(self.row, slot=2, ts=11)],
                threading.Event(),
            )
            rows = (Path(tmp) / "steady-samples.jsonl").read_text().splitlines()
            self.assertEqual([json.loads(r)["slot"] for r in rows], [0, 2])

    def test_host_sampler(self):
        import subprocess

        script = K / "monitoring/load_sample.py"
        compile(script.read_text(), str(script), "exec")
        with patch.object(subprocess, "check_output", return_value="stub") as cmd:
            module = runpy.run_path(str(script))
            module["kube"]("get", "pods")
            self.assertEqual(
                cmd.call_args.args[0],
                ["sudo", "-n", "k3s", "kubectl", "-n", "sub2api-2a", "get", "pods"],
            )


class LoadBilling(unittest.TestCase):
    def test_ws_turns_match_physical_attempts(self):
        events = [
            {"event": "entered", "id": str(i), "attempt": str(i), "transport": "ws"}
            for i in range(2)
        ]
        posted = [
            {"kind": "ws", "id": "resp_" + str(i), "marker": str(i)} for i in range(2)
        ]
        self.assertEqual(capacity.expected_bills(posted, events), ["resp_0", "resp_1"])
        self.assertRaises(Blocked, capacity.expected_bills, posted, events + events)
        self.assertRaises(Blocked, capacity.expected_bills, posted, events[:1])
        posted[1]["id"] = "resp_other"
        self.assertRaises(Blocked, capacity.expected_bills, posted, events)

    def test_mixed_bills_require_exact_ids_and_balance(self):
        import business

        ids = ["client:1", "resp_a", "resp_b"]
        row = {
            "unique": 3,
            "valid": 3,
            "clientFingerprints": 1,
            "claims": ids,
            "logs": ids,
            "balance": "999.9964",
        }
        self.assertTrue(business.verify_ledger(row, ids))
        for bad in [
            {"claims": ids[:-1]},
            {"logs": ["client:1", "resp_a", "resp_c"]},
            {"balance": "999.9952"},
            {"unique": 2},
            {"clientFingerprints": 0},
        ]:
            self.assertRaises(Blocked, business.verify_ledger, dict(row, **bad), ids)
        self.assertRaises(
            Blocked, business.verify_ledger, row, ["client:1", "resp_a", "resp_a"]
        )


class LoadControl(unittest.TestCase):
    def test_loopback_does_not_spawn_per_stream_processes(self):
        import business

        with (
            patch("business.kub", side_effect=AssertionError),
            patch("clients.http") as request,
        ):
            response = request.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = '{"ok":true}'
            self.assertTrue(business.ctl("set", port=28888, id="mock")["ok"])
            request.assert_called_once_with(
                "POST", "/", {"op": "set", "id": "mock"}, port=28888, timeout=12
            )
            response.read.return_value = '{"ok":false}'
            self.assertRaises(Blocked, business.ctl, "state", port=28888)
            response.status = 503
            self.assertRaises(Blocked, business.ctl, "ack", port=28888, seq=1)


class LocalDump(unittest.TestCase):
    def test_local_dump_needs_toc_and_complete_data(self):
        import recovery

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("recovery.kub", side_effect=AssertionError),
        ):
            p = Path(tmp) / "fixture.dump"
            p.write_bytes(b"PGDMP")
            with self.assertRaises(Blocked):
                recovery.verify_local_dump(p)
            toc = b"".join(
                b"TABLE DATA public " + n + b" user\n"
                for n in (b"users", b"usage_logs", b"usage_billing_dedup")
            )
            with patch(
                "recovery.cmd", side_effect=[toc, Blocked("truncated data")]
            ) as command:
                self.assertRaises(Blocked, recovery.verify_local_dump, p)
                self.assertEqual(command.call_count, 2)
                for call in command.call_args_list:
                    self.assertIn("--network", call.args)
                    self.assertIn("none", call.args)


class Reports(unittest.TestCase):
    def test_read_only_target_and_no_retry(self):
        import business

        with (
            patch("business.ssh", side_effect=Blocked("transport")),
            patch("business.kub", side_effect=AssertionError),
        ):
            self.assertRaises(Blocked, business.report_sql, "SELECT 1", "p2a;")
            business.ssh.assert_not_called()
            self.assertRaises(Blocked, business.snapshot)
            business.ssh.assert_called_once()
            self.assertIn(
                "default_transaction_read_only=on", business.ssh.call_args.args[0]
            )
            self.assertIn("-d p2a ", business.ssh.call_args.args[0])


class Continuity(unittest.TestCase):
    def test_steady_and_burst_share_streams(self):
        import time

        def record(info, **kwargs):
            time.sleep(0.04)
            return {"id": "client:fixture", "marker": "fixture"}

        def check_window(p, d, rate, ws, samples, rows, errors, sent, events):
            return {
                "rate": rate,
                "sent": sent,
                "streams": sum(r["kind"] == "sse" for r in rows),
                "socket": sum(r["kind"] == "ws" for r in rows),
            }

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("business.seed", return_value={}) as seed,
            patch("business.audit"),
            patch("business.ctl"),
            patch("clients.ws") as ws,
            patch(
                "clients.exchange", return_value={"id": "resp_test", "marker": "test"}
            ),
            patch("clients.post", side_effect=record),
            patch("clients.refresh_load_dns", return_value=0.001),
            patch("capacity.check_scrapes"),
            patch("capacity.sampler", return_value=contextlib.nullcontext([])),
            patch("capacity.collect_window", return_value={"steady": [], "burst": []}),
            patch("capacity.steady_backup", return_value={"test": True}),
            patch("capacity.expected_bills", return_value=["fixture"]),
            patch(
                "capacity.check_settlement", return_value={"balance": "999"}
            ) as checked,
            patch("capacity.window_summary", side_effect=check_window),
        ):
            root = Path(tmp)
            (root / "upstream.jsonl").touch()
            profile = {
                "http_body_bytes": 4096,
                "sse_seconds": 20,
                "ws_interval_seconds": 0.15,
                "sample_seconds": 0.1,
            }
            result = capacity.window(
                root,
                profile,
                1,
                2,
                "steady",
                1,
                5,
                1,
                1,
                0.2,
                burst=("burst", 1.2, 7.5, 1, 1),
            )
            ws.assert_called_once()
            seed.assert_called_once()
            self.assertEqual(checked.call_count, 2)
            self.assertEqual(result["steady"]["rate"], 5)
            self.assertEqual(result["burst"]["rate"], 7.5)
            for row in result.values():
                self.assertGreater(row["streams"], 0)
                self.assertGreater(row["socket"], 0)

    def test_settlement_during_burst_then_exact_union(self):
        import time

        ids = ["resp_a", "resp_b"]
        row = {
            "logs": ids,
            "claims": ids,
            "balance": "999.9976",
            "valid": 2,
            "unique": 2,
            "clientFingerprints": 0,
        }
        with patch("business.ledger", return_value=row):
            cutoff = time.monotonic() + 2
            self.assertEqual(
                capacity.check_settlement({}, ids[:1], cutoff, concurrent=True), row
            )
            self.assertRaises(Blocked, capacity.check_settlement, {}, ids[:1], cutoff)
            self.assertEqual(capacity.check_settlement({}, ids, cutoff), row)
