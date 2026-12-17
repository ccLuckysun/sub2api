"""Exercise real parsers with synthetic inputs in local networkless containers."""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import check
from check import check as require

DOCKER = ["docker", "--context", "desktop-linux"]
RUN = [*DOCKER, "run", "--rm", "--network=none", "--pull=never",
       "--cap-drop=ALL", "--security-opt=no-new-privileges"]
TEMPLATES = check.HERE / "templates"
CADDY = {
    "PUBLIC_BIND": "127.0.0.1", "STAGING_BIND": "10.88.0.1", "WG_BIND": "10.88.0.1",
    "APP_A_UPSTREAM": "127.0.0.1:8080", "APP_B_UPSTREAM": "127.0.0.2:8080",
    "LOCAL_GATE_UPSTREAM": "127.0.0.1:18080", "PEER_APP_UPSTREAM": "10.88.0.2:18080",
    "PROBE_TOKEN": "OFFLINE_PLACEHOLDER",
}
PROM = {
    "HOST_METRICS": "127.0.0.1:19100", "HOST_PATH": "/metrics",
    "APP_B_METRICS": "127.0.0.2:9091", "APP_A_METRICS": "127.0.0.1:9091",
    "PG_METRICS": "127.0.0.1:19187", "PG_PATH": "/metrics",
    "REDIS_METRICS": "127.0.0.1:19121", "REDIS_PATH": "/metrics",
}


def substitute(text, values):
    return re.sub(r"\{\$([A-Z0-9_]+)\}", lambda m: values[m[1]], text)


def adapt(name):
    text = (TEMPLATES / (name + ".Caddyfile.tmpl")).read_text()
    for tls in (check.DNS, check.CERT):
        text = text.replace(tls, "tls internal")
    config = substitute(text, CADDY)
    require("cloudflare" not in config and "{$" not in config, "unresolved input")
    result = subprocess.run(
        [*RUN, "-i", "--entrypoint", "caddy", "caddy:2-alpine",
         "adapt", "--adapter", "caddyfile", "--config", "-"],
        input=config, capture_output=True, text=True, timeout=30,
    )
    require(result.returncode == 0, result.stderr)
    return json.loads(result.stdout)


def validate_proxy(proxy, upstreams):
    require(proxy["handler"] == "reverse_proxy"
            and proxy["upstreams"] == [{"dial": addr} for addr in upstreams],
            "incorrect upstreams")
    lb = proxy["load_balancing"]
    # Caddy omits zero-valued retries. The source gate also requires lb_retries 0.
    require(lb.get("retries", 0) == 0 and not lb.get("try_duration"), "request replay")
    if len(upstreams) == 1:
        require(proxy["headers"]["request"]["delete"] == ["X-Probe-Token"],
                "probe token forwarded")
        return
    require(lb["selection_policy"] == {"policy": "first"} and proxy["flush_interval"] == -1,
            "failover policy")
    require(proxy["health_checks"]["active"] == {
        "uri": "/readyz", "interval": 1_000_000_000, "timeout": 1_000_000_000,
        "expect_status": 200, "fails": 2, "passes": 2,
    }, "active health checks")
    require(proxy["transport"] == {
        "protocol": "http", "versions": ["1.1"], "compression": False,
        "keep_alive": {"enabled": False},
    }, "transport")


def site_routes(route):
    # Peel the site and optional route wrappers without losing matcher scope.
    while len(route["handle"]) == 1 and route["handle"][0]["handler"] == "subroute":
        routes = route["handle"][0]["routes"]
        if len(routes) != 1 or "match" in routes[0]:
            return routes
        (route,) = routes
    return [route]


def validate_ast(name, config):
    (server,) = config["apps"]["http"]["servers"].values()
    routes = server["routes"]
    if name == "drill-failover":
        require(server["listen"] == [CADDY["WG_BIND"] + ":18444"], "drill listener")
        (site,) = routes
        (route,) = site_routes(site)
        (proxy,) = route["handle"]
        validate_proxy(proxy, [CADDY["LOCAL_GATE_UPSTREAM"], CADDY["PEER_APP_UPSTREAM"]])
        return

    listen = (CADDY["STAGING_BIND"] + ":18443" if name.endswith("staging")
              else CADDY["PUBLIC_BIND"] + ":443")
    require(server["listen"] == [listen] and server["protocols"] == ["h1", "h2"],
            "edge listener")
    sites = {r["match"][0]["host"][0]: site_routes(r) for r in routes}
    probe = name[:3] + "." + check.DOMAIN
    require(len(routes) == 2 and set(sites) == {check.DOMAIN, probe}, "virtual hosts")
    upstreams = [CADDY["APP_A_UPSTREAM"], CADDY["APP_B_UPSTREAM"]]
    if name.startswith("us2"):
        upstreams.reverse()

    private, public = sites[check.DOMAIN]
    reject = [{"handler": "static_response", "status_code": 404}]
    require(private["match"] == [{"path": check.PRIVATE_PATHS.split()}]
            and private["handle"] == reject, "private paths exposed")
    body, proxy = public["handle"]
    require(body == {"handler": "request_body", "max_size": 256_000_000}, "body size")
    require("X-Probe-Token" in proxy["headers"]["request"]["delete"], "token leak")
    validate_proxy(proxy, upstreams)

    allowed, fallback = sites[probe]
    (matcher,) = allowed["match"]
    require(matcher["method"] == ["GET"] and matcher["path"] == ["/readyz"]
            and matcher["expression"]["expr"] == (
                '{http.request.orig_uri} == "/readyz" && '
                '{http.request.header.X-Probe-Token} == "OFFLINE_PLACEHOLDER" && '
                '"OFFLINE_PLACEHOLDER" != ""'), "probe matcher")
    (proxy,) = allowed["handle"]
    validate_proxy(proxy, upstreams[:1])
    require(fallback == {"handle": reject}, "probe fallback")


def promtool():
    config = substitute((TEMPLATES / "us2-prometheus-dual.yml.tmpl").read_text(), PROM)
    runtime = "/etc/sub2api-prod/runtime"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "prometheus.yml").write_text(config)
        (root / "rules.yml").write_bytes((TEMPLATES / "us2-rules-dual.yml").read_bytes())
        os.chmod(root, 0o755)
        for path in root.iterdir():
            path.chmod(0o644)
        for kind, filename in (("config", "prometheus.yml"), ("rules", "rules.yml")):
            subprocess.run(
                [*RUN, "-v", f"{root}:{runtime}:ro", "--entrypoint", "/bin/promtool",
                 "prom/prometheus:v3.16.0", "check", kind, f"{runtime}/{filename}"],
                timeout=30, check=True,
            )


if __name__ == "__main__":
    check.verify_files()
    check.validate_templates()
    endpoint = subprocess.check_output(
        [*DOCKER, "context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}"],
        text=True, timeout=10,
    )
    require(endpoint.startswith("unix:///"), "local Docker socket required")
    for name in check.CADDY:
        validate_ast(name, adapt(name))
        print("PASS caddy adapt", name, flush=True)
    promtool()
