"""Offline gate for the US2 empty-database release. No kubeconfig or network needed."""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

import gmail
from images import HERE, LOCK, REF, check, digest


class StrictLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        check(len(result) == len(node.value), "duplicate YAML key")
        return result


NS = "sub2api-prod"
TEST = re.compile(
    r"sub2api[-_]2a|p2a|mock|fixture|discard|local[.]invalid/(?:app|edge):|:9000\b|admin@lab|\b2a\b",
    re.IGNORECASE,
)


def read_docs(text):
    docs = list(yaml.load_all(text, Loader=StrictLoader))
    check(all(isinstance(d, dict) for d in docs), "empty or invalid YAML document")
    return docs


def fingerprint(docs):
    data = json.dumps(docs, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def validate(docs):
    check(not TEST.search(json.dumps(docs)), "test resource or endpoint")
    objects = {(d["kind"], d["metadata"]["name"]): d for d in docs}
    check(len(objects) == len(docs) == 14, "unexpected resources")
    for (kind, name), doc in objects.items():
        expected = None if kind in ("Namespace", "PersistentVolume") else NS
        check(doc["metadata"].get("namespace") == expected, "foreign namespace")
    check(
        objects["Namespace", NS]["metadata"]["labels"]["sub2api.io/phase"] == "prod",
        "namespace label",
    )
    check(
        objects["NetworkPolicy", "deny-all"]["spec"]
        == {
            "podSelector": {},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": [],
        },
        "unexpected traffic policy",
    )
    for name, size in [("pg", "12Gi"), ("redis", "2Gi"), ("app", "2Gi")]:
        claim = "prod-" + name
        volume = "prod-us2-" + name
        pv = objects["PersistentVolume", volume]["spec"]
        pvc = objects["PersistentVolumeClaim", claim]["spec"]
        check(
            pv["persistentVolumeReclaimPolicy"] == "Retain"
            and pv["local"]["path"] == "/srv/sub2api-prod/" + name
            and pv["claimRef"] == {"namespace": NS, "name": claim}
            and pvc["volumeName"] == volume
            and pv["storageClassName"] == pvc["storageClassName"] == ""
            and pv["capacity"]["storage"]
            == pvc["resources"]["requests"]["storage"]
            == size,
            "unsafe storage binding",
        )
        app = name == "app"
        if app:
            workload = objects["Deployment", "prod-app-b"]
        else:
            workload = objects["StatefulSet", claim]
            svc = objects["Service", claim]["spec"]
            check(
                svc["type"] == "ClusterIP"
                and svc["clusterIP"] == "None"
                and svc["selector"] == {"app": claim},
                "service exposure",
            )
        check(workload["spec"]["replicas"] == (0 if app else 1), "replica count")
        pod = workload["spec"]["template"]["spec"]
        check(
            pod["nodeSelector"]["kubernetes.io/hostname"] == "us2"
            and not pod.get("hostNetwork")
            and not pod.get("initContainers"),
            "unexpected pod",
        )
        check(
            pod["volumes"][0]["persistentVolumeClaim"]["claimName"] == claim,
            "wrong claim",
        )
        (container,) = pod["containers"]
        check(
            container["image"] == (REF if app else LOCK["base"][name])
            and container["imagePullPolicy"] == "Never",
            "wrong image",
        )
        if app:
            env = {e["name"]: e.get("value") for e in container["env"]}
            for k, v in {
                "DATABASE_HOST": "prod-pg",
                "REDIS_HOST": "prod-redis",
                "DATABASE_DBNAME": "sub2api_prod",
                "AUTO_SETUP": "false",
                "SECURITY_URL_ALLOWLIST_ENABLED": "true",
                "SECURITY_URL_ALLOWLIST_ALLOW_INSECURE_HTTP": "false",
                "SECURITY_URL_ALLOWLIST_ALLOW_PRIVATE_HOSTS": "false",
            }.items():
                check(env[k] == v, "wrong app setting " + k)
    # Cover every field, including nested command strings, data sources and selectors.
    check(
        fingerprint(docs) == (HERE / "render.sha256").read_text().strip(),
        "render differs from reviewed release",
    )


def template():
    rendered = subprocess.check_output(
        [
            "helm",
            "template",
            NS,
            str(HERE / "chart"),
            "--namespace",
            NS,
            "--kube-version",
            "1.36.7",
            "--include-crds",
        ],
        text=True,
    )
    return (
        (HERE / "foundation.yaml").read_text()
        + "---\n"
        + rendered.removeprefix("---\n")
    )


def render():
    docs = read_docs(template())
    validate(docs)
    return docs


def gmail_fixture():
    # In-memory test input only. No reference to a real credential directory.
    return gmail.render("offline.sender@gmail.com", "oncall@example.org")


def validate_alert(data):
    config = yaml.load(data, Loader=StrictLoader)
    route = {
        "receiver": "prod-oncall",
        "group_by": ["alertname", "instance"],
        "group_wait": "30s",
        "group_interval": "5m",
        "repeat_interval": "4h",
    }
    mail = {
        "to": "oncall@example.org",
        "from": "offline.sender@gmail.com",
        "auth_username": "offline.sender@gmail.com",
        "smarthost": "smtp.gmail.com:587",
        "auth_password_file": "/etc/sub2api-prod/smtp.auth",
        "require_tls": True,
        "tls_config": {"server_name": "smtp.gmail.com", "insecure_skip_verify": False},
        "send_resolved": True,
    }
    expected = {
        "route": route,
        "receivers": [{"name": "prod-oncall", "email_configs": [mail]}],
    }
    check(
        config == expected and not TEST.search(json.dumps(config)),
        "invalid production Gmail route",
    )


def verify_files():
    for private_name in (
        "alertmanager.yml",
        "smtp.auth",
        "smtp.from",
        "smtp.to",
        "alert.url",
        "alert.host",
    ):
        check(
            not (HERE / private_name).exists()
            and not (HERE / private_name).is_symlink(),
            "unexpected private or obsolete input in package",
        )
    expected = {}
    for line in (HERE / "SHA256SUMS").read_text().splitlines():
        sha, name = line.split("  ", 1)
        expected[name] = sha
    files = {
        str(f.relative_to(HERE)) for f in (HERE / "chart").rglob("*") if f.is_file()
    }
    files.update(
        [
            "host.py",
            "transport.json",
            "alertmanager.yml.tmpl",
            "gmail.py",
            "package.py",
            "README.md",
            "test_release.py",
            "smoke.py",
            "requirements.txt",
            "check.py",
            "images.py",
            "foundation.yaml",
            "render.sha256",
        ]
    )
    check(files == set(expected), "release input set changed")
    for name in files:
        path = HERE / name
        check(
            path.resolve() == path and digest(path) == expected[name],
            "release file drift: " + name,
        )
    validate_alert(gmail_fixture())
    pin = json.loads((HERE / "transport.json").read_text())
    check(
        pin["ref"]
        == REF
        == "local.invalid/sub2api-prod:" + LOCK["commit"][:12] + "-r1",
        "image pin mismatch",
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--validate", type=Path, help="check an exported manifest instead of rendering"
    )
    parser.add_argument(
        "--emit", action="store_true", help="send only validated YAML to stdout"
    )
    args = parser.parse_args()
    verify_files()
    text = args.validate.read_text() if args.validate else template()
    docs = read_docs(text)
    validate(docs)
    if args.emit:
        sys.stdout.write(text)
    else:
        print("PASS", len(docs), "objects", NS, fingerprint(docs))


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        yaml.YAMLError,
        subprocess.CalledProcessError,
    ) as exc:
        sys.exit(
            "REJECT: " + (str(exc) if type(exc) is ValueError else type(exc).__name__)
        )
