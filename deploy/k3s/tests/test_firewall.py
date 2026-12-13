from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import host
from core import NS, Blocked, K, checked_api, identity


class Roaming(TestCase):
    def test_host_only(self):
        with TemporaryDirectory() as tmp, patch("host.ssh", return_value="ens17"):
            root = Path(tmp)
            policy = root / "network.nft"
            policy.write_bytes((K / "bootstrap/network.nft").read_bytes())
            host.stage("firewall", {}, root)
            rules = policy.read_text()
            self.assertNotIn("flush ruleset", rules)
            self.assertNotIn("PUBLIC_IF", rules)
            self.assertIn("limit rate 15/minute", rules)
            self.assertIn("udp dport 51820", rules)
            for line in rules.splitlines():
                if '"ens17"' in line:
                    for n in ("6443", "443", "5432", "6379", "10250", "8472"):
                        self.assertNotIn(n, line)
            self.assertEqual(rules.count('iifname "ens17" counter drop'), 2)
            self.assertIn(
                'iifname "wg0" ip saddr 10.88.0.3 ip daddr 10.88.0.2 tcp dport { 22, 6443 }',
                rules,
            )

    def test_reject_stale_source_registration(self):
        with self.assertRaises(Blocked):
            identity(
                {
                    "asset": "a",
                    "hostname": "b",
                    "tunnel": "10.88.0.2",
                    "publicIP": "8.8.8.8",
                    "source": "8.8.8.8/32",
                },
                False,
            )

    def test_rollback_before_enable(self):
        script = (K / "bootstrap/host.sh").read_text()
        for name, start in [
            ("firewall", "systemctl start sub2api-2a-net.service"),
            ("net", 'systemctl start "$unit"'),
        ]:
            self.assertLess(
                script.index(
                    "systemctl is-active --quiet sub2api-2a-" + name + "-recover.timer"
                ),
                script.index(start),
            )
        self.assertNotIn("flush ruleset", script)

    def test_tls_peer_is_mandatory(self):
        entry = {"server": "https://127.0.0.1:16443", "tls-server-name": "10.88.0.2"}
        cfg = {"current-context": NS, "clusters": [{"cluster": entry}]}
        target = {"client": "mac-netstack"}
        checked_api(target, cfg)
        self.assertRaises(Blocked, checked_api, {}, cfg)
        entry["tls-server-name"] = "localhost"
        self.assertRaises(Blocked, checked_api, target, cfg)
        entry["tls-server-name"] = "10.88.0.2"
        entry["insecure-skip-tls-verify"] = True
        self.assertRaises(Blocked, checked_api, target, cfg)
