"""Regression cases for the production-only, zero-traffic baseline."""

import copy
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check
import gmail
import host


class ReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = check.render()

    def setUp(self):
        self.docs = copy.deepcopy(type(self).docs)
        self.objs = {(d["kind"], d["metadata"]["name"]): d for d in self.docs}
        self.app = self.objs["Deployment", "prod-app-b"]["spec"]
        self.pod = self.app["template"]["spec"]
        self.env = {e["name"]: e for e in self.pod["containers"][0]["env"]}

    def rejected(self):
        with self.assertRaises(ValueError):
            check.validate(self.docs)

    def test_release(self):
        check.verify_files()
        check.validate(self.docs)

    def test_database(self):
        self.env["DATABASE_DBNAME"]["value"] = "p2a"
        self.rejected()

    def test_redis(self):
        self.env["REDIS_HOST"]["value"] = "redis.sub2api-2a.svc"
        self.rejected()

    def test_test_volume(self):
        self.objs["PersistentVolume", "prod-us2-pg"]["spec"]["local"]["path"] = (
            "/srv/sub2api-2a/pg"
        )
        self.rejected()

    def test_unprefixed_claim(self):
        self.pod["volumes"][0]["persistentVolumeClaim"]["claimName"] = "app"
        self.rejected()

    def test_secret(self):
        self.env["JWT_SECRET"]["valueFrom"]["secretKeyRef"]["name"] = "p2a-app"
        self.rejected()

    def test_pricing(self):
        self.pod["containers"][0]["env"].append(
            {"name": "PRICING_REMOTE_URL", "value": "http://mock:9000/pricing"}
        )
        self.rejected()

    def test_private_host(self):
        self.env["SECURITY_URL_ALLOWLIST_ALLOW_PRIVATE_HOSTS"]["value"] = "true"
        self.rejected()

    def test_egress(self):
        self.objs["NetworkPolicy", "deny-all"]["spec"]["egress"] = [{}]
        self.rejected()

    def test_lab_image(self):
        self.pod["containers"][0]["image"] = "local.invalid/app:offline"
        self.rejected()

    def test_replica(self):
        self.app["replicas"] = 1
        self.rejected()

    def test_exposure(self):
        self.objs["Service", "prod-redis"]["spec"]["type"] = "NodePort"
        self.rejected()

    def test_extra_job(self):
        self.docs.append(
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "unexpected"},
            }
        )
        self.rejected()

    def test_renamed_dependency(self):
        self.pod["containers"][0]["env"].append(
            {"name": "PRICING_REMOTE_URL", "value": "https://other/prices"}
        )
        self.rejected()

    def test_duplicate_key(self):
        with self.assertRaises(ValueError):
            check.read_docs("replicas: 1\nreplicas: 0")

    def test_host_files(self):
        for name, old, new in [
            ("host.py", "/srv/sub2api-prod", "/srv/sub2api-2a"),
            ("alertmanager.yml.tmpl", "prod-oncall", "discard"),
            (
                "alertmanager.yml.tmpl",
                "/etc/sub2api-prod/smtp.auth",
                "http://mock:9000/receive",
            ),
        ]:
            with self.subTest(name=name, new=new), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                for row in (check.HERE / "SHA256SUMS").read_text().splitlines() + [
                    "  SHA256SUMS"
                ]:
                    relative = row.split("  ", 1)[1]
                    dest = root / relative
                    dest.parent.mkdir(exist_ok=True, parents=True)
                    dest.write_bytes((check.HERE / relative).read_bytes())
                f = root / name
                self.assertIn(old, f.read_text())
                f.write_text(f.read_text().replace(old, new))
                with (
                    patch.object(check, "HERE", root),
                    self.assertRaisesRegex(ValueError, "drift"),
                ):
                    check.verify_files()

    def test_gmail_route(self):
        alert = check.gmail_fixture()
        check.validate_alert(alert)
        self.assertNotIn(b"webhook_configs", alert)
        self.assertIn(b"auth_password_file:", alert)
        self.assertNotIn(b"auth_password:", alert)

    def test_reject_unsafe_mail(self):
        fixture = check.gmail_fixture()
        for old, new in [
            (b"require_tls: true", b"require_tls: false"),
            (b"insecure_skip_verify: false", b"insecure_skip_verify: true"),
            (b"send_resolved: true", b"send_resolved: false"),
            (b"smtp.gmail.com:587", b"smtp.other.org:587"),
            (b"/etc/sub2api-prod/", b"/etc/sub2api-2a/"),
            (b"auth_password_file:", b"auth_password:"),
            (b"email_configs:", b"webhook_configs:"),
            (b"prod-oncall", b"discard"),
            (b"oncall@example.org", b"other@example.org"),
        ]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                check.validate_alert(fixture.replace(old, new))

    def test_email_address_validation(self):
        for sender, to in [
            ("ops@notgmail.org", "ops@example.org"),
            ("ops@gmail.com", "a@example.org,b@example.org"),
            ("ops@gmail.com", "a@example.org\nCc: b@example.org"),
            ("ops@gmail.com", "{{ .Labels }}@example.org"),
        ]:
            with self.subTest(to=to), self.assertRaises(ValueError):
                gmail.render(sender, to)

    def test_staged_gmail(self):
        # Stub the entire private input adapter. No machine or mailbox is contacted.
        sender = "synthetic.sender@gmail.com"
        for to in ("synthetic.recipient@gmail.com", sender):
            inputs = {
                "smtp.from": sender.encode(),
                "smtp.to": to.encode(),
                "smtp.auth": b"x" * 16,
                "alertmanager.yml": gmail.render(sender, to),
            }
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.object(host, "PRIVATE", Path(tmp)),
                patch.object(host, "private_bytes", side_effect=inputs.__getitem__),
            ):
                host.check_gmail()
                for name, value in [
                    ("smtp.auth", b"x" * 15),
                    ("smtp.auth", b"x" * 16 + b"\n"),
                    ("smtp.from", b"other@gmail.com"),
                    ("smtp.to", b"other@example.org"),
                    ("alertmanager.yml", b"webhook_configs: []"),
                ]:
                    with (
                        self.subTest(name=name),
                        patch.dict(inputs, {name: value}),
                        self.assertRaises(ValueError) as caught,
                    ):
                        host.check_gmail()
                    self.assertNotIn(sender, str(caught.exception))
                    self.assertNotIn(value.decode(), str(caught.exception))
                (Path(tmp) / "alert.url").touch()
                with self.assertRaisesRegex(ValueError, "legacy"):
                    host.check_gmail()

    def test_no_test_receiver_on_host(self):
        sender = "synthetic.sender@gmail.com"
        for recipient in (
            "oncall@example.org",
            "receiver@lab.invalid",
            "mock@gmail.com",
        ):
            inputs = {
                "smtp.from": sender.encode(),
                "smtp.to": recipient.encode(),
                "smtp.auth": b"x" * 16,
                "alertmanager.yml": gmail.render(sender, recipient),
            }
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.object(host, "PRIVATE", Path(tmp)),
                patch.object(host, "private_bytes", side_effect=inputs.__getitem__),
                self.assertRaisesRegex(ValueError, "invalid private Gmail input"),
            ):
                host.check_gmail()

    def test_gmail_inputs_unsafe_permissions(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(host, "PRIVATE", Path(tmp).resolve()),
        ):
            file = host.PRIVATE / "smtp.auth"
            file.write_bytes(b"x" * 16)
            file.chmod(0o644)
            with self.assertRaises(ValueError):
                host.private_bytes(file.name)
            (host.PRIVATE / "smtp.to").symlink_to(file)
            with self.assertRaises(ValueError):
                host.private_bytes("smtp.to")

    def test_helm_guards(self):
        for extra in (
            ["-n", "sub2api-2a"],
            ["-n", check.NS, "--set", "images.app=mock"],
        ):
            result = subprocess.run(
                ["helm", "template", check.NS, str(check.HERE / "chart"), *extra],
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)

    def test_import(self):
        # No real k3s or SSH invocation.
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(host, "HERE", Path(tmp)),
            patch.object(host, "query") as qry,
            patch.object(host.subprocess, "run") as run,
        ):
            archive = Path(tmp) / "app.tar"
            archive.write_bytes(b"test transport")
            pin = json.loads((check.HERE / "transport.json").read_text())
            pin["archive"] = hashlib.sha256(archive.read_bytes()).hexdigest()
            (Path(tmp) / "transport.json").write_text(json.dumps(pin))
            status = {"status": {"repoTags": [pin["ref"]], "id": pin["config"]}}
            qry.side_effect = ["", json.dumps(status)]
            host.import_image(archive)
            run.assert_called_once_with(
                [
                    host.K3S,
                    "ctr",
                    "images",
                    "import",
                    "--platform",
                    "linux/amd64",
                    str(archive),
                ],
                check=True,
                timeout=300,
            )
            run.reset_mock()
            status["status"]["id"] = "wrong"
            qry.side_effect = [pin["ref"], json.dumps(status)]
            with self.assertRaisesRegex(ValueError, "CRI"):
                host.import_image(archive)
            archive.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "transfer"):
                host.import_image(archive)
            run.assert_not_called()

    def test_no_backup_from_test_pvc(self):
        pod = {
            "spec": {
                "volumes": [
                    {"name": "data", "persistentVolumeClaim": {"claimName": "pg"}}
                ]
            }
        }
        with (
            patch.object(host, "query", side_effect=["0", json.dumps(pod)]),
            self.assertRaisesRegex(ValueError, "wrong backup PVC"),
        ):
            host.backup()

    def test_no_backup_from_nonempty_db(self):
        with (
            patch.object(
                host,
                "query",
                side_effect=[
                    "0",
                    json.dumps(
                        {
                            "spec": {
                                "volumes": [
                                    {
                                        "name": "data",
                                        "persistentVolumeClaim": {
                                            "claimName": "prod-pg"
                                        },
                                    }
                                ]
                            }
                        }
                    ),
                    "sub2api_prod|1",
                ],
            ),
            patch.object(host.subprocess, "Popen") as process,
        ):
            with self.assertRaisesRegex(ValueError, "not empty"):
                host.backup()
            process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
