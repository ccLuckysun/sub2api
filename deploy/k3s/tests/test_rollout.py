"""Regression checks for the independent edge probe and the business path."""

import unittest
from unittest.mock import patch

import business
import offline
import release
from core import Blocked


class Rollout(unittest.TestCase):
    def test_probe_does_not_mean_business_available(self):
        with (
            patch("clients.probe", return_value=200) as probe,
            patch("clients.http") as http,
        ):
            reply = http.return_value.__enter__.return_value
            reply.status = 503
            self.assertFalse(business.ready())
            reply.status = 401
            self.assertTrue(business.ready())
            probe.return_value = 503
            self.assertFalse(business.ready())
            self.assertEqual(http.call_count, 2)
            http.assert_called_with("GET", "/api/v1/user/profile", timeout=4)

    def test_failure_path_uses_api_not_spa(self):
        self.assertIn(
            'path: "/api/v1/p2a-intentionally-unready"',
            offline.render("app", "--set", "probeFailure=true"),
        )
        self.assertNotIn("intentionally-unready", offline.render("app"))

    def test_prepared_image_not_used_for_rollback_or_failure(self):
        with patch("release.guard"), patch("release.mutex", side_effect=AssertionError):
            for bad in (
                {"rollback": 1},
                {"fail": True},
                {"bootstrap": True},
                {"reuse_app": True},
            ):
                self.assertRaises(Blocked, release.deploy, "app", prepared={}, **bad)
            self.assertRaises(Blocked, release.deploy, "monitoring", prepared={})


class LoadDNS(unittest.TestCase):
    def test_shared_validation_with_deadline_and_drift(self):
        import clients

        target = {"publicIP": "192.0.2.3", "tunnel": "10.88.0.2"}
        with (
            patch("clients.read", return_value=target),
            patch("clients.server_dns", return_value={target["publicIP"]}) as dns,
            patch("clients.time.monotonic", return_value=119.0) as clock,
            clients.load_dns(),
        ):
            self.assertRaises(Blocked, clients.pinned)
            clients.refresh_load_dns()
            clock.return_value = 120.1
            for _ in range(20):
                self.assertEqual(clients.pinned(), "10.88.0.2")
            dns.assert_called_once()
            clock.return_value = 179
            self.assertRaises(Blocked, clients.pinned)
            clients.refresh_load_dns()
            target["publicIP"] = "192.0.2.5"
            self.assertRaises(Blocked, clients.pinned)
            self.assertRaises(Blocked, clients.refresh_load_dns)
            target["publicIP"] = "192.0.2.3"
            self.assertRaises(Blocked, clients.pinned)

    def test_refresh_failure_invalidates_immediately(self):
        import clients

        with (
            patch(
                "clients.read",
                return_value={"publicIP": "192.0.2.3", "tunnel": "10.88.0.2"},
            ),
            patch("clients.server_dns", side_effect=[{"192.0.2.3"}, TimeoutError]),
            clients.load_dns(),
        ):
            clients.refresh_load_dns()
            self.assertEqual(clients.pinned(), "10.88.0.2")
            self.assertRaises(TimeoutError, clients.refresh_load_dns)
            self.assertRaises(Blocked, clients.pinned)


class LoadConnections(unittest.TestCase):
    def test_only_consumed_responses_are_reused_and_no_post_retry(self):
        import clients

        pool = clients.LoadConnections()
        with (
            patch("clients.test_address", return_value=("127.0.0.1", 18443)),
            patch("clients.http_client.HTTPSConnection") as factory,
        ):
            conn = factory.return_value
            resp = conn.getresponse.return_value
            resp.isclosed.return_value = True
            resp.will_close = False
            with clients.http("POST", "/test", pool=pool) as r:
                self.assertFalse(r.reused)
                self.assertTrue(pool.idle.empty())
            resp.isclosed.return_value = False
            with clients.http("POST", "/test", pool=pool) as r:
                self.assertTrue(r.reused)
            self.assertTrue(pool.idle.empty())
            factory.assert_called_once()
            conn.endheaders.side_effect = OSError
            with self.assertRaises(OSError), clients.http("POST", "/test", pool=pool):
                self.fail("failed request replayed")
            self.assertEqual(conn.endheaders.call_count, 3)
            self.assertTrue(pool.idle.empty())

    def test_no_reuse_across_windows_or_targets(self):
        from unittest.mock import Mock

        import clients

        pool = clients.LoadConnections()
        conn = Mock()
        pool.put(("127.0.0.1", 18443), conn)
        self.assertIsNone(pool.take(("10.88.0.2", 443)))
        conn.close.assert_called_once()
        pool.put(("127.0.0.1", 18443), conn)
        pool.close()
        self.assertTrue(pool.idle.empty())


class StreamTrace(unittest.TestCase):
    def test_failures_preserve_the_delivery_trace(self):
        import clients

        info = {"api_key_id": 1, "key": "synthetic"}
        lines = [
            b'data: {"type":"response.output_text.delta","delta":"seq:1"}',
            b'data: {"type":"response.completed"}',
        ]
        with patch("clients.http") as http:
            response = http.return_value.__enter__.return_value
            response.status = 200
            response.getheader.return_value = "a" * 36
            for stream, payload, reason in [
                (1, lines[:1], "missing SSE"),
                (3, lines, "disordered SSE"),
                (
                    4,
                    [
                        lines[0].replace(b"seq:1", b"seq:" + str(i).encode())
                        for i in range(1, 5)
                    ]
                    + [lines[1]],
                    "span too short",
                ),
            ]:
                response.__iter__.return_value = payload
                rows = []
                with self.assertRaisesRegex(Blocked, reason):
                    clients.post(info, stream=stream, on_stream=rows.append)
                self.assertEqual(len(rows), 1)
                self.assertNotIn("key", rows[0])
                self.assertEqual(len(rows[0]["deltaMs"]), rows[0]["received"])
