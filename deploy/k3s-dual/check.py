"""Offline release checks for the US1 addition to sub2api-prod."""

import argparse
import copy
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
NS = "sub2api-prod"
RELEASE = "sub2api-dual"
DOMAIN = "xiaohust.dpdns.org"
LOCK_PATH = HERE / "chart/release.json"
if LOCK_PATH.resolve() != LOCK_PATH:
    raise ValueError("release lock symlink")
LOCK = json.loads(LOCK_PATH.read_text())
TEST = re.compile(
    r"sub2api[-_]2a|p2a|mock|fixture|discard|admin@lab|:9000\b|\b2a\b", re.I
)
FORBIDDEN = {
    "cloudflare.token", "probe.token", "k3s-agent.token", "wg0.key",
    "edge.env", "alertmanager.yml", "smtp.auth",
}
US2 = ["10.88.0.2/32", "10.42.0.0/32", "10.42.0.1/32"]
EXCEPT = """
0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16
172.16.0.0/12 192.0.0.0/24 192.0.2.0/24 192.88.99.0/24 192.168.0.0/16
198.18.0.0/15 198.51.100.0/24 203.0.113.0/24 224.0.0.0/4 240.0.0.0/4
""".split()


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


class StrictLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        check(len(result) == len(node.value), "duplicate YAML key")
        return result


def read_docs(text):
    docs = list(yaml.load_all(text, Loader=StrictLoader))
    check(all(isinstance(doc, dict) for doc in docs), "invalid YAML document")
    return docs


def fingerprint(docs):
    data = json.dumps(docs, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def us1_cidrs(subnet):
    check(type(subnet) is int and 1 <= subnet <= 255, "invalid US1 PodCIDR")
    return ["10.88.0.1/32", f"10.42.{subnet}.0/32", f"10.42.{subnet}.1/32"]


def template(subnet=1):
    args = ["helm", "template", RELEASE, str(HERE / "chart"), "--namespace", NS,
            "--kube-version", "1.36.7", "--include-crds"]
    if subnet != 1:
        args.extend(["--set-json", "us1EdgeCidrs=" + json.dumps(us1_cidrs(subnet))])
    return subprocess.check_output(args, env=dict(os.environ, KUBECONFIG=os.devnull),
                                   text=True, timeout=30)


def render(subnet=1):
    docs = read_docs(template(subnet))
    validate(docs, subnet)
    return docs


def validate_app(spec):
    check(spec["replicas"] == 0 and spec["strategy"] == {"type": "Recreate"},
          "expected parked Recreate deployment")
    pod = spec["template"]["spec"]
    check(pod["nodeSelector"] == {"kubernetes.io/hostname": "us1", "sub2api.io/site": "us1"}
          and pod["enableServiceLinks"] is False
          and pod["automountServiceAccountToken"] is False
          and pod["terminationGracePeriodSeconds"] == 45, "pod placement or lifecycle")
    (container,) = pod["containers"]
    check(pod["securityContext"] == {
        "runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    } and container["securityContext"] == {
        "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
    }, "restricted pod required")
    check(container["image"] == LOCK["app"] and container["imagePullPolicy"] == "Never",
          "image mismatch")
    check(container["resources"]["limits"] == {"memory": "1024Mi"}, "memory limit")
    env = {e["name"]: e for e in container["env"]}
    check(len(env) == len(container["env"]), "duplicate environment setting")
    check("REDIS_POOL_SIZE" in env and "REDIS_MIN_IDLE_CONNS" in env,
          "missing REDIS pool settings")
    redis_pool = int(env["REDIS_POOL_SIZE"]["value"])
    redis_idle = int(env["REDIS_MIN_IDLE_CONNS"]["value"])
    check(0 <= redis_idle <= redis_pool, "REDIS_MIN_IDLE_CONNS exceeds REDIS_POOL_SIZE")
    for name, value in {
        "INSTANCE_ID": "a", "GOMEMLIMIT": "800MiB",
        "GATEWAY_REQUEST_BODY_MEMORY_BUDGET_BYTES": "268435456",
        "DATABASE_HOST": "prod-pg", "DATABASE_DBNAME": "sub2api_prod",
        "DATABASE_USER": "sub2api_app", "DATABASE_MAX_OPEN_CONNS": "25",
        "DATABASE_MAX_IDLE_CONNS": "5", "REDIS_HOST": "prod-redis",
        "REDIS_POOL_SIZE": "32", "REDIS_MIN_IDLE_CONNS": "2",
        "SECURITY_URL_ALLOWLIST_ENABLED": "true",
        "SECURITY_URL_ALLOWLIST_ALLOW_PRIVATE_HOSTS": "false",
        "SECURITY_URL_ALLOWLIST_ALLOW_INSECURE_HTTP": "false",
        "MONITORING_METRICS_ENABLED": "true", "MONITORING_OPS_METRICS_ENABLED": "true",
        "MONITORING_OPS_SAMPLES_ENABLED": "true",
    }.items():
        check(env.get(name) == {"name": name, "value": value}, "wrong setting " + name)
    for key, secret in {
        "DATABASE_PASSWORD": "prod-db-client", "REDIS_PASSWORD": "prod-redis",
        "JWT_SECRET": "prod-identity", "TOTP_ENCRYPTION_KEY": "prod-identity",
    }.items():
        ref = {"secretKeyRef": {"name": secret, "key": key}}
        check(env.get(key) == {"name": key, "valueFrom": ref}, "wrong secret " + key)
    budget = LOCK["budgets"]
    check(int(env["DATABASE_MAX_OPEN_CONNS"]["value"]) == budget["appAMaxOpenConns"]
          and budget["appAMaxOpenConns"] + budget["appBMaxOpenConns"] == 55
          <= budget["pgMaxConnections"] - budget["pgReservedConns"], "PG pool budget")


def ingress(cidrs, port):
    return {"from": [{"ipBlock": {"cidr": ip}} for ip in cidrs],
            "ports": [{"protocol": "TCP", "port": port}]}


def validate(docs, subnet=1):
    check(not TEST.search(json.dumps(docs)), "test resource or endpoint")
    objects = {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}
    check(len(docs) == 8 and set(objects) == {
        ("PersistentVolume", "prod-us1-app"), ("PersistentVolumeClaim", "prod-app-a"),
        ("Deployment", "prod-app-a"), ("Service", "prod-app-a"),
        ("NetworkPolicy", "dual-pg-from-app-a"), ("NetworkPolicy", "dual-redis-from-app-a"),
        ("NetworkPolicy", "dual-app-a"), ("NetworkPolicy", "dual-app-b-from-us1"),
    }, "unexpected resources")
    for (kind, name), doc in objects.items():
        namespace = None if kind == "PersistentVolume" else NS
        check(doc["metadata"].get("namespace") == namespace, "foreign namespace")
    pv = objects["PersistentVolume", "prod-us1-app"]["spec"]
    pvc = objects["PersistentVolumeClaim", "prod-app-a"]["spec"]
    affinity = {"key": "kubernetes.io/hostname", "operator": "In", "values": ["us1"]}
    check(pv["persistentVolumeReclaimPolicy"] == "Retain"
          and pv["local"] == {"path": "/srv/sub2api-prod/app"}
          and pv["nodeAffinity"]["required"]["nodeSelectorTerms"] == [
              {"matchExpressions": [affinity]}]
          and pv["claimRef"] == {"namespace": NS, "name": "prod-app-a"}
          and pvc["volumeName"] == "prod-us1-app"
          and pv["storageClassName"] == pvc["storageClassName"] == ""
          and pv["accessModes"] == pvc["accessModes"] == ["ReadWriteOnce"]
          and pv["capacity"]["storage"] == pvc["resources"]["requests"]["storage"] == "2Gi",
          "unsafe storage binding")
    validate_app(objects["Deployment", "prod-app-a"]["spec"])
    a = objects["NetworkPolicy", "dual-app-a"]["spec"]
    b = objects["NetworkPolicy", "dual-app-b-from-us1"]["spec"]
    us1 = us1_cidrs(subnet)
    for rule in a["ingress"] + b["ingress"]:
        for source in rule["from"]:
            network = ipaddress.ip_network(source.get("ipBlock", {}).get("cidr", ""))
            check(network.version == 4 and network.prefixlen == 32 and any(
                network.subnet_of(ipaddress.ip_network(prefix))
                for prefix in ("10.88.0.0/24", "10.42.0.0/16")
            ), "broad ingress")
    check(a["ingress"] == [ingress(us1 + US2, 8080), ingress(US2, 9091)]
          and b["ingress"] == [ingress(us1, 8080)], "edge or metrics exposure")
    check(a["egress"][-1] == {
        "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": EXCEPT}}],
        "ports": [{"protocol": "TCP", "port": 443}],
    }, "public egress")
    # Only canonicalize the two already validated ingress lists for a non-default /24.
    baseline = docs
    if subnet != 1:
        baseline = copy.deepcopy(docs)
        for doc in baseline:
            if doc["metadata"]["name"] == "dual-app-a":
                doc["spec"]["ingress"][0] = ingress(us1_cidrs(1) + US2, 8080)
            if doc["metadata"]["name"] == "dual-app-b-from-us1":
                doc["spec"]["ingress"][0] = ingress(us1_cidrs(1), 8080)
    check(fingerprint(baseline) == (HERE / "render.sha256").read_text().strip(),
          "render differs from reviewed release")


def checksums():
    expected = {}
    for row in (HERE / "SHA256SUMS").read_text().splitlines():
        sha, name = row.split("  ", 1)
        check(re.fullmatch("[0-9a-f]{64}", sha) and name not in expected, "bad checksum")
        expected[name] = sha
    return expected


def verify_files():
    files = set()
    for path in HERE.rglob("*"):
        check(path.name not in FORBIDDEN, "unexpected private file")
        check(not path.is_symlink(), "package symlink")
        if not path.is_dir():
            check(path.is_file() and path.stat().st_nlink == 1, "irregular file")
            files.add(str(path.relative_to(HERE)))
    expected = checksums()
    check("SHA256SUMS" not in expected and files == set(expected) | {"SHA256SUMS"},
          "release input set changed")
    for name, sha in expected.items():
        check(hashlib.sha256((HERE / name).read_bytes()).hexdigest() == sha,
              "release file drift: " + name)
    check(json.loads((HERE / "chart/release.json").read_text()) == LOCK, "release lock drift")
    pin = json.loads((HERE / "transport.json").read_text())
    prod = HERE.parent / "k3s-prod" / "transport.json"
    check(not prod.parent.is_symlink() and not prod.is_symlink(), "US2 transport symlink")
    if prod.exists():
        check(pin == json.loads(prod.read_text()), "US2 transport drift")
    check(pin["ref"] == LOCK["app"] == "local.invalid/sub2api-prod:" + LOCK["commit"][:12] + "-r1"
          and pin["config"] == LOCK["appConfigId"]
          and pin["manifest"] == "sha256:4d232a3a187dfa2eacf566798c48ac2dee21b271df82e0fcd6cfa4f01929b024"
          and pin["archive"] == "79a17560c1fd1097ce99c7854d3644fcfe6890aab0c9624ce0da3cf4e5f59f7b",
          "image pin mismatch")


FAILOVER = (
    "lb_policy first", "lb_retries 0", "flush_interval -1", "health_uri /readyz",
    "health_interval 1s", "health_timeout 1s", "health_status 200",
    "health_fails 2", "health_passes 2", "transport http {",
    "versions 1.1", "keepalive off", "compression off",
)
DNS = "tls {\n        dns cloudflare {env.CF_API_TOKEN}\n    }"
CERT = "tls {$CREDENTIALS_DIRECTORY}/tls_cert {$CREDENTIALS_DIRECTORY}/tls_key"
CADDY = ("us1-caddy-staging", "us1-caddy-prod", "us2-caddy-prod", "drill-failover")
PRIVATE_PATHS = "/readyz* /livez* /health* /metrics* /setup* /api/v1/setup*"


def directives(text, required):
    lines = [line.strip() for line in text.splitlines()]
    for directive in required:
        check(lines.count(directive) == 1, "missing or duplicate directive: " + directive)


def validate_caddy(name, text):
    if name == "drill-failover":
        directives(text, (*FAILOVER, "auto_https off",
                          "admin unix//run/sub2api-prod-drill/admin.sock",
                          "http://{$WG_BIND}:18444 {", "bind {$WG_BIND}",
                          "reverse_proxy {$LOCAL_GATE_UPSTREAM} {$PEER_APP_UPSTREAM} {"))
        check(text.count("://") == 1 and text.count("reverse_proxy") == 1, "drill exposure")
        return
    site = name[:3]
    stage = name.endswith("staging")
    port = 18443 if stage else 443
    bind = "bind {$STAGING_BIND}" if stage else "bind {$PUBLIC_BIND}"
    admin = "sub2api-prod-edge-staging" if stage else "sub2api-prod-edge"
    directives(text, (f"admin unix//run/{admin}/admin.sock", "persist_config off",
                      "auto_https disable_redirects", "protocols h1 h2",
                      "max_header_size 64KB", "read_header 10s", "idle 2m"))
    check(not stage or not re.search(r":(?:443|80)\b", text), "staging port conflict")
    check(text.count("://") == text.count("reverse_proxy") == 2, "extra route")
    main, sep, probe = text.partition(f"https://{site}.{DOMAIN}:{port} {{")
    check(sep and DNS in probe and (DNS if site == "us1" else CERT) in main, "edge TLS")
    local, peer = "{$APP_A_UPSTREAM}", "{$APP_B_UPSTREAM}"
    if site == "us2":
        local, peer = peer, local
    directives(main, (*FAILOVER, f"https://{DOMAIN}:{port} {{", bind,
                      "@private path " + PRIVATE_PATHS, "respond @private 404",
                      "max_size 256MB", f"reverse_proxy {local} {peer} {{",
                      "header_up -X-Probe-Token", "header_up -Forwarded",
                      "header_up -CF-Connecting-IP", "header_up -True-Client-IP",
                      "header_up -X-Client-IP"))
    check(peer not in probe and probe.count(local) == 1, "nonlocal probe")
    directives(probe, (bind, "@probe {", "method GET", "path /readyz",
                       'expression `{http.request.orig_uri} == "/readyz" && '
                       '{http.request.header.X-Probe-Token} == "{$PROBE_TOKEN}" && '
                       '"{$PROBE_TOKEN}" != ""`',
                       f"reverse_proxy @probe {local} {{", "lb_retries 0",
                       "header_up -X-Probe-Token", "respond 404"))


def validate_templates():
    root = HERE / "templates"
    check(not root.is_symlink(), "template directory symlink")
    files = {}
    for path in root.iterdir():
        check(not path.is_symlink() and path.is_file(), "unexpected template")
        text = path.read_text()
        check(not TEST.search(text.replace("inet sub2api_2a ", "")), "test reference")
        ips = set(re.findall(r"\b(?:[0-9]+[.]){3}[0-9]+\b", text))
        check(ips <= {"10.88.0.1", "10.88.0.2", "10.88.0.3", "10.42.0.0",
                      "10.43.0.0", "127.0.0.1"}, "unexpected IPv4")
        check(not re.search(r"(?i)privatekey\s*=|BEGIN .*PRIVATE KEY|[a-z0-9+/]{43}="
                            r"|(?:TOKEN|PASSWORD|SECRET)\s*=\s*[^=]", text), "secret material")
        files[path.name] = text

    for name in CADDY:
        validate_caddy(name, files[name + ".Caddyfile.tmpl"])
    check(read_docs(files["us1-k3s-agent-config.yaml"]) == [{
        "server": "https://10.88.0.2:6443", "node-name": "us1", "node-ip": "10.88.0.1",
        "flannel-iface": "wg0", "node-label": ["sub2api.io/site=us1"],
        "token-file": "/etc/sub2api-prod/k3s-agent.token",
    }], "agent config")
    directives(files["us1-wg0.conf.tmpl"], (
        "Address = 10.88.0.1/24", "ListenPort = 51820", "MTU = {$WG_MTU}",
        "PostUp = wg set %i private-key {$US1_WG_PRIVKEY_PLACEHOLDER}",
        "PublicKey = {$US2_WG_PUBKEY}", "AllowedIPs = 10.88.0.2/32",
        "Endpoint = {$US2_PUBLIC_IPV4}:51820", "PersistentKeepalive = 25",
        "PublicKey = {$MAC_WG_PUBKEY}", "AllowedIPs = 10.88.0.3/32",
    ))
    directives(files["us2-wg0-peer-us1.conf.tmpl"],
               ("PublicKey = {$US1_WG_PUBKEY}", "AllowedIPs = 10.88.0.1/32"))
    nft = files["us1-network.nft.tmpl"]
    public = [line.split("dport ")[1].split()[0] for line in nft.splitlines()
              if '"PUBLIC_IF"' in line and "dport " in line]
    check(public == ["68", "22", "51820", "443"] and nft.count('"PUBLIC_IF" counter drop') == 2,
          "public interface exposure")
    check(all(line.startswith("insert rule inet sub2api_2a ")
              for line in files["us2-nft-peer-us1.nft.tmpl"].splitlines()
              if not line.startswith("#")), "non-additive US2 rules")
    hardening = ("DynamicUser=true", "NoNewPrivileges=true", "ProtectSystem=strict",
                 "PrivateTmp=true")
    directives(files["sub2api-prod-node-exporter.service"], (
        *hardening, "ExecStart=/usr/local/lib/sub2api-prod/runtime/bin/node_exporter "
        "--web.listen-address=10.88.0.1:9100",
    ))
    directives(files["sub2api-prod-edge-us1.service"], (
        *hardening, "RuntimeDirectory=sub2api-prod-edge", "StateDirectory=sub2api-prod-edge",
        "AmbientCapabilities=CAP_NET_BIND_SERVICE", "CapabilityBoundingSet=CAP_NET_BIND_SERVICE",
        "EnvironmentFile=/etc/sub2api-prod/edge.env",
    ))
    (prom,) = read_docs(files["us2-prometheus-dual.yml.tmpl"])
    targets = [job["static_configs"][0]["targets"] for job in prom["scrape_configs"]]
    check(prom["global"]["scrape_interval"] == "15s"
          and prom["rule_files"] == ["/etc/sub2api-prod/runtime/rules.yml"]
          and [job["job_name"] for job in prom["scrape_configs"]] == [
              "host", "prod-app-b", "postgres", "redis", "alertmanager", "prod-app-a", "us1-host"]
          and targets[-3:] == [["127.0.0.1:19093"], ["{$APP_A_METRICS}"], ["10.88.0.1:9100"]],
          "monitoring targets")
    (rules,) = read_docs(files["us2-rules-dual.yml"])
    check([r["alert"] for r in rules["groups"][0]["rules"]] == [
        "ProdTargetDown", "HostLowMemory", "HostLowDisk", "NotificationFailure",
        "DatabaseCapacity", "Us1LowMemory", "Us1LowDisk", "ProdAppHigh5xxRate",
    ], "alert coverage")
    # Seal all remaining directives, including comments and placeholder positions.
    expected = checksums()
    for name, text in files.items():
        check(hashlib.sha256(text.encode()).hexdigest() == expected.get("templates/" + name),
              "template drift: " + name)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--us1-subnet", type=int, default=1, metavar="N",
                        help="review US1 PodCIDR 10.42.N.0/24 (default 1)")
    parser.add_argument("--emit", action="store_true")
    parser.add_argument("--validate", type=Path, metavar="FILE")
    args = parser.parse_args()
    verify_files()
    validate_templates()
    text = args.validate.read_text() if args.validate else template(args.us1_subnet)
    docs = read_docs(text)
    validate(docs, args.us1_subnet)
    if args.emit:
        sys.stdout.write(text)
    else:
        print("PASS", len(docs), "objects", NS, fingerprint(docs))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, LookupError, TypeError, OSError, yaml.YAMLError,
            subprocess.SubprocessError) as exc:
        sys.exit("REJECT: " + (str(exc) if type(exc) is ValueError else type(exc).__name__))
