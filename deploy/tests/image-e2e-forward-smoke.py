#!/usr/bin/env python3
"""Run a disposable Sub2API image smoke test. Requires a local Docker daemon.

python3 -B deploy/tests/image-e2e-forward-smoke.py --build
python3 -B deploy/tests/image-e2e-forward-smoke.py --image sub2api:ci

The local image must embed the current checkout's commit and release version.
Only the image build and missing infrastructure images may require downloads.
"""

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "deploy/tests/fixtures/image-e2e-upstream.py"
MOCK = "mock:8000"
APP = "sub2api:8080"
MODELS = {"anthropic": "claude-sonnet-4-20250514", "openai": "gpt-5.4-mini"}
TOKENS = {"anthropic": (11, 7), "openai": (13, 9)}
MESSAGES, RESPONSES, CHAT = "/v1/messages", "/v1/responses", "/v1/chat/completions"
TEXT = "image-e2e-ok"


class Failure(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Failure(message)


def run(command, *, stdin=None, cwd=ROOT, timeout=60, combined=False):
    # Never include argv, stdin or response bodies in failures or artifacts.
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            input=stdin,
            text=True,
            errors="replace",
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if combined else subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise Failure(f"{command[0]} timed out after {timeout}s") from None
    require(result.returncode == 0, f"{command[0]} exited with code {result.returncode}")
    return result.stdout


def check_local_docker():
    endpoint = os.environ.get("DOCKER_HOST", "")
    if os.environ.get("DOCKER_CONTEXT") or not endpoint:
        context = json.loads(run(["docker", "context", "inspect"]))[0]
        endpoint = context["Endpoints"]["docker"]["Host"]
    require(endpoint.startswith(("unix:///", "npipe:////./pipe/")), "refusing non-local Docker context")


def verify_version(output, version, commit):
    # The bootstrap logger wraps the actual --version message in tab-separated fields.
    fields = [field for line in output.splitlines() for field in line.split("\t") if "Sub2API v" in field]
    pattern = r"Sub2API v([0-9]+\.[0-9]+\.[0-9]+) \(commit: ([0-9a-f]{40}), built: [^()\s]+\)"
    match = re.fullmatch(pattern, fields[0]) if len(fields) == 1 else None
    require(match and match.groups() == (version, commit), "unexpected binary version or commit")


def stack(image):
    password = secrets.token_hex(24)
    mock_keys = {"MOCK_" + platform.upper() + "_KEY": secrets.token_hex(24) for platform in MODELS}
    env = {
        "AUTO_SETUP": "true",
        "SERVER_HOST": "0.0.0.0",
        "SERVER_PORT": "8080",
        "SERVER_MODE": "release",
        "RUN_MODE": "standard",
        "TZ": "UTC",
        "OPS_CLEANUP_ENABLED": "false",
        "ADMIN_EMAIL": "smoke@example.invalid",
        "ADMIN_PASSWORD": secrets.token_hex(24),
        "JWT_SECRET": secrets.token_hex(32),
        "TOTP_ENCRYPTION_KEY": secrets.token_hex(32),
        "DATABASE_HOST": "postgres",
        "DATABASE_PORT": "5432",
        "DATABASE_DBNAME": "sub2api",
        "DATABASE_USER": "sub2api",
        "DATABASE_PASSWORD": password,
        "DATABASE_SSLMODE": "disable",
        "REDIS_HOST": "redis",
        "REDIS_PORT": "6379",
        "PRICING_REMOTE_URL": f"http://{MOCK}/pricing",
        "PRICING_HASH_URL": f"http://{MOCK}/pricing.sha256",
        "SECURITY_URL_ALLOWLIST_ENABLED": "false",
        "SECURITY_URL_ALLOWLIST_ALLOW_PRIVATE_HOSTS": "true",
        "SECURITY_URL_ALLOWLIST_ALLOW_INSECURE_HTTP": "true",
        "NO_PROXY": "*",
        # /admin/system/version checks for updates. Fail its CONNECT locally.
        "UPDATE_PROXY_URL": f"http://{MOCK}",
        "HTTP_PROXY": "",
        "HTTPS_PROXY": "",
        "ALL_PROXY": "",
    }

    def health(*cmd):
        return {"test": ["CMD", *cmd], "interval": "1s", "timeout": "3s", "retries": 60}

    services = {
        "postgres": {
            "image": "postgres:18-alpine",
            "volumes": ["/var/lib/postgresql"],
            "environment": {
                "POSTGRES_USER": "sub2api",
                "POSTGRES_DB": "sub2api",
                "POSTGRES_PASSWORD": password,
            },
            "healthcheck": health("pg_isready", "-h", "127.0.0.1", "-U", "sub2api", "-d", "sub2api"),
        },
        "redis": {"image": "redis:8-alpine", "volumes": ["/data"], "healthcheck": health("redis-cli", "ping")},
        "mock": {
            "image": "python:3.12-alpine",
            "environment": mock_keys,
            "command": ["python3", "-B", "/upstream.py"],
            "volumes": [f"{FIXTURE}:/upstream.py:ro"],
            "healthcheck": health(
                "python3",
                "-c",
                "import http.client as h; c=h.HTTPConnection('127.0.0.1',8000); "
                "c.request('GET','/health'); exit(c.getresponse().status != 200)",
            ),
        },
        "sub2api": {
            "image": image,
            "pull_policy": "never",
            "volumes": ["/app/data"],
            "environment": env,
            "depends_on": {name: {"condition": "service_healthy"} for name in ("postgres", "redis", "mock")},
        },
    }
    return {"services": services, "networks": {"default": {"internal": True}}}


# Docker 29 does not publish ports from internal-only networks. Send even the
# readiness probes from the mock container. Credentials travel only over stdin.
CLIENT = """
import http.client, json, sys
host, path, data, headers = json.load(sys.stdin)
conn = http.client.HTTPConnection(host, timeout=30)
try:
    body = json.dumps(data).encode() if data is not None else None
    conn.request("POST" if body else "GET", path, body, {"Content-Type": "application/json", **headers})
    res = conn.getresponse()
    print(json.dumps([res.status, res.headers.get_content_type(), res.read().decode()]))
except (OSError, http.client.HTTPException):
    print(json.dumps([0, "", ""]))
finally:
    conn.close()
"""


def check_response(path, stream, content_type, raw):
    platform = "anthropic" if path == MESSAGES else "openai"
    expected = TOKENS[platform]
    label = f"{path} stream={stream}"
    require(content_type == ("text/event-stream" if stream else "application/json"), f"{label} content type")
    if stream:
        frames = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
        # Responses can close immediately after response.completed, before
        # the upstream's optional [DONE]. Chat clients require [DONE].
        if path != MESSAGES and frames and frames[-1] == "[DONE]":
            frames.pop()
        elif path == CHAT:
            raise Failure(f"{label} missing [DONE]")
        events = [json.loads(frame) for frame in frames]
        require(events, f"{label} empty SSE")
        if path == MESSAGES:
            require(
                events[0]["type"] == "message_start" and events[-1]["type"] == "message_stop",
                f"{label} missing start or stop",
            )
            text = "".join(e["delta"]["text"] for e in events if e["type"] == "content_block_delta")
            delta = next((e for e in events if e["type"] == "message_delta"), None)
            require(delta, f"{label} missing message delta")
            tokens = events[0]["message"]["usage"]["input_tokens"], delta["usage"]["output_tokens"]
        elif path == RESPONSES:
            require(
                events[-1]["type"] == "response.completed" and events[-1]["response"]["status"] == "completed",
                f"{label} missing completion",
            )
            text = "".join(e["delta"] for e in events if e["type"] == "response.output_text.delta")
            usage = events[-1]["response"]["usage"]
            tokens = usage["input_tokens"], usage["output_tokens"]
        else:
            choices = [choice for e in events for choice in e["choices"]]
            text = "".join(c["delta"].get("content", "") for c in choices)
            require(choices[-1]["finish_reason"] == "stop", f"{label} missing stop")
            usage = next((e["usage"] for e in events if e.get("usage")), None)
            require(usage, f"{label} missing usage")
            tokens = usage["prompt_tokens"], usage["completion_tokens"]
    else:
        data = json.loads(raw)
        usage = data["usage"]
        if path == CHAT:
            text = data["choices"][0]["message"]["content"]
            tokens = usage["prompt_tokens"], usage["completion_tokens"]
        else:
            tokens = usage["input_tokens"], usage["output_tokens"]
            if path == MESSAGES:
                text = data["content"][0]["text"]
            else:
                require(data["status"] == "completed", f"{label} status")
                text = data["output"][0]["content"][0]["text"]
    require(text == TEXT and tokens == expected, f"{label} incorrect text or token counts")


def check_chat_sessions(observed, turns):
    # The same two prompts are interleaved across sessions, so a key derived
    # solely from the first user message would fail the isolation check.
    for field in ("prompt_cache_key", "session_id"):
        identities = {}
        for index, session, turn in turns:
            cache = observed[index].get("cache", {})
            require(cache.get("user_turns") == turn, "incorrect Chat history in Responses input")
            value = cache.get(field)
            require(value, f"missing or ambiguous upstream {field}")
            require(identities.setdefault(session, value) == value, f"{field} changed between turns")
        require(len(set(identities.values())) == len(identities) == 2, f"{field} reused across sessions")


def smoke(config, version, http, sql, report, sensitive):
    env = config["services"]["sub2api"]["environment"]
    upstream = config["services"]["mock"]["environment"]
    admin = {}

    def api(path, body=None):
        status, _, raw = http(APP, "/api/v1" + path, body, admin)
        require(status == 200, f"{path} HTTP {status}")
        result = json.loads(raw)
        require(result["code"] == 0, f"{path} API error")
        return result["data"]

    for host, path, field, expected in (
        (MOCK, "/health", "ok", True),
        (APP, "/health", "status", "ok"),
        (APP, "/readyz", "status", "ready"),
    ):
        deadline = time.monotonic() + 150
        while True:
            status, _, raw = http(host, path)
            if status == 200:
                require(json.loads(raw)[field] == expected, f"{host}{path} unexpected status")
                break
            require(time.monotonic() < deadline, f"{host}{path} not ready, HTTP {status}")
            time.sleep(1)
    status, _, raw = http(APP, "/setup/status")
    require(status == 200 and json.loads(raw)["data"]["needs_setup"] is False, "auto setup incomplete")
    require(api("/settings/public")["version"] == version, "public version mismatch")
    report["checks"].append("ready, setup and public version")

    login = api("/auth/login", {"email": env["ADMIN_EMAIL"], "password": env["ADMIN_PASSWORD"]})
    admin["Authorization"] = "Bearer " + login["access_token"]
    sensitive.extend([login["access_token"], login.get("refresh_token")])
    user_id = int(login["user"]["id"])
    phrase = api("/admin/compliance")["ack_phrase_en"]
    accepted = api("/admin/compliance/accept", {"phrase": phrase, "language": "en"})
    require(accepted["required"] is False, "compliance gate still active")
    require(api("/admin/system/version")["version"] == version, "admin version mismatch")
    user = api(f"/admin/users/{user_id}/balance", {"balance": 1000, "operation": "add"})
    require(user["balance"] == 1000, "unexpected starting balance")
    report["checks"].append("login, compliance, admin version and credit")

    groups, accounts, keys = {}, {}, {}
    for platform in MODELS:
        group = api(
            "/admin/groups",
            {
                "name": "e2e-" + platform,
                "platform": platform,
                "rate_multiplier": 1,
                "subscription_type": "standard",
            },
        )
        groups[platform] = group["id"]
    api("/admin/channels", {"name": "e2e", "group_ids": list(groups.values())})
    for platform, group_id in groups.items():
        credential = upstream["MOCK_" + platform.upper() + "_KEY"]
        # Pin Responses to skip the asynchronous capability probe. Chat clients
        # still exercise the gateway's normal Chat -> Responses streaming bridge.
        extra = (
            {"openai_responses_mode": "force_responses"}
            if platform == "openai"
            else {"anthropic_passthrough": True}
        )
        account = api(
            "/admin/accounts",
            {
                "name": "e2e-" + platform,
                "platform": platform,
                "type": "apikey",
                "group_ids": [group_id],
                "credentials": {"base_url": f"http://{MOCK}", "api_key": credential},
                "extra": extra,
                "concurrency": 4,
                "priority": 1,
            },
        )
        accounts[platform] = account["id"]
        key = api("/keys", {"name": "e2e-" + platform, "group_id": group_id})
        sensitive.append(key["key"])
        require(
            key["group_id"] == group_id and key["key"] and key["key"] not in upstream.values(),
            "invalid client key",
        )
        keys[platform] = key
    require(len({key["key"] for key in keys.values()}) == 2, "duplicate client keys")
    report["checks"].append("two groups, channel, accounts and client keys")

    expected_requests = []
    expected_usage = Counter()
    chat_turns = []
    for path in (MESSAGES, RESPONSES, CHAT):
        anthropic = path == MESSAGES
        platform = "anthropic" if anthropic else "openai"
        model, key = MODELS[platform], keys[platform]
        headers = (
            {"x-api-key": key["key"], "anthropic-version": "2023-06-01"}
            if anthropic
            else {"Authorization": "Bearer " + key["key"]}
        )
        payload = {"model": model, "messages": [{"role": "user", "content": "hello"}]}
        if anthropic:
            payload["max_tokens"] = 64
            status, _, _ = http(APP, path, payload, {**headers, "x-api-key": "invalid-test-key"})
            require(status == 401, f"invalid key returned HTTP {status}")
            report["checks"].append("invalid key rejected with 401")
        elif path == RESPONSES:
            payload = {"model": model, "input": "hello"}
        cases = [(payload, stream, None, 0) for stream in (False, True)]
        if path == CHAT:
            history = [{"role": "user", "content": "remember this"}]
            for turn, stream in enumerate((False, True), start=1):
                for session in ("smoke-a", "smoke-b"):
                    cases.append(({"model": model, "messages": history}, stream, session, turn))
                history = history + [{"role": "assistant", "content": TEXT}, {"role": "user", "content": "continue"}]
        for body, stream, session, turn in cases:
            payload = {**body, "stream": stream}
            request_headers = headers
            if session:
                request_headers = {**headers, "session_id": session}
                chat_turns.append((len(expected_requests), session, turn))
            if path == CHAT and stream:
                payload["stream_options"] = {"include_usage": True}
            deadline = time.monotonic() + 5
            while True:
                status, content_type, raw = http(APP, path, payload, request_headers)
                # Allow a newly created account's scheduler snapshot to appear.
                # Never repeat a request that reached the upstream.
                if stream or status != 503 or time.monotonic() >= deadline:
                    break
                if len(requests(http)) != len(expected_requests):
                    break
                time.sleep(0.5)
            label = f"{path} stream={stream}"
            if session:
                label += f" session={session} turn={turn}"
            require(status == 200, f"{label} HTTP {status}")
            check_response(path, stream, content_type, raw)
            report["checks"].append(label)
            expected_requests.append(
                {
                    "path": MESSAGES if anthropic else RESPONSES,
                    "model": model,
                    "stream": stream or path == CHAT,
                    "api_key_present": anthropic,
                    "authorization_present": not anthropic,
                }
            )
            expected_usage[
                (path, model, stream, groups[platform], accounts[platform], key["id"], *TOKENS[platform])
            ] += 1

    check_billing(api, sql, user_id, expected_usage, report)
    observed = requests(http)
    require(len(observed) == len(expected_requests), f"unexpected upstream request count ({len(observed)})")
    check_chat_sessions(observed, chat_turns)
    for record in observed:
        record.pop("cache", None)
    require(observed == expected_requests, f"unexpected upstream traffic ({len(observed)} requests)")
    report["upstream"] = observed
    report["checks"].append(f"{len(observed)} authenticated upstream requests including Chat to Responses conversion")
    report["checks"].append("stable prompt_cache_key and session_id within each Chat session and isolation across sessions")


def requests(http):
    status, _, raw = http(MOCK, "/requests")
    require(status == 200, "mock request log unavailable")
    return json.loads(raw)


def check_billing(api, sql, user_id, expected, report):
    expected_rows = sum(expected.values())
    deadline = time.monotonic() + 25
    while True:
        usage = api(f"/admin/usage?exact_total=true&page_size={expected_rows}")
        db = json.loads(
            sql(f"""
            SELECT json_build_object(
                'rows', count(*), 'ids', json_agg(id), 'total_cost', sum(total_cost),
                'actual_cost', sum(actual_cost),
                'all_billed', bool_and(total_cost > 0 AND actual_cost > 0 AND user_id = {user_id}),
                'balance', (SELECT balance FROM users WHERE id = {user_id})
            ) FROM usage_logs;
        """)
        )
        if (
            usage["total"] >= expected_rows
            and db["rows"] >= expected_rows
            and db["balance"] < 1000
            and abs(1000 - db["balance"] - db["actual_cost"]) < 1e-8
        ):
            break
        require(
            time.monotonic() < deadline, f"billing timeout, API rows {usage['total']}, PG rows {db['rows']}"
        )
        time.sleep(0.5)
    rows = usage["items"]
    require(len(rows) == usage["total"] == db["rows"] == expected_rows, "unexpected usage counts")
    require(db["all_billed"] and db["total_cost"] > 0 and 0 < db["balance"] < 1000, "no balance deduction")
    require(sorted(db["ids"]) == sorted(r["id"] for r in rows), "API and PG usage IDs differ")
    actual = Counter(
        (
            r["inbound_endpoint"],
            r["model"],
            r["stream"],
            r["group_id"],
            r["account_id"],
            r["api_key_id"],
            r["input_tokens"],
            r["output_tokens"],
        )
        for r in rows
    )
    require(actual == expected and all(r["total_cost"] > 0 for r in rows), "unexpected usage details")
    report["billing"] = db
    report["checks"].append(f"{expected_rows} matching API and PostgreSQL charges with balance deduction")


def redact(log, sensitive):
    for value in sensitive:
        if value:
            log = log.replace(value, "[redacted]")
    # Omit potentially sensitive log lines even if a response failed before
    # we learned its issued credentials. Keep ordinary HTTP status diagnostics.
    unsafe = re.compile(
        r"(?i)password|secret|authorization|cookie|token|api[-_ ]?key(?!_id)|"
        r"bearer |sk-|eyJ[\w-]+\.|[a-z0-9_-]{40,}"
    )
    return "\n".join("[redacted]" if unsafe.search(line) else line for line in log.splitlines()) + "\n"


def run_stack(image, version, evidence, report):
    config = stack(image)
    env = config["services"]["sub2api"]["environment"]
    sensitive = [env[k] for k in ("DATABASE_PASSWORD", "ADMIN_PASSWORD", "JWT_SECRET", "TOTP_ENCRYPTION_KEY")]
    sensitive.extend(config["services"]["mock"]["environment"].values())
    with tempfile.TemporaryDirectory(prefix=report["project"] + "-", dir="/tmp") as tmp:
        path = Path(tmp) / "compose.json"
        path.write_text(json.dumps(config))
        path.chmod(0o600)
        compose = ["docker", "compose", "-p", report["project"], "-f", str(path)]

        def exec_service(service, args, stdin):
            return run(compose + ["exec", "-T", service, *args], stdin=stdin, cwd=tmp)

        def http(host, path, body=None, headers=None):
            data = json.dumps([host, path, body, headers or {}])
            return json.loads(exec_service("mock", ["python3", "-c", CLIENT], data))

        def sql(query):
            return exec_service(
                "postgres",
                ["psql", "-X", "-U", "sub2api", "-d", "sub2api", "-v", "ON_ERROR_STOP=1", "-At"],
                query,
            )

        report["stage"] = "compose config"
        run(compose + ["config", "--quiet"], cwd=tmp)
        report["stage"] = "compose up"
        report["cleanup"] = False
        try:
            run(compose + ["up", "-d"], cwd=tmp, timeout=240)
            report["stage"] = "HTTP forwarding and billing"
            smoke(config, version, http, sql, report, sensitive)
        finally:
            try:
                logs = run(compose + ["logs", "--no-color", "--tail", "300"], cwd=tmp, combined=True)
                (evidence / "compose.log").write_text(redact(logs, sensitive))
            except (Failure, OSError, subprocess.SubprocessError) as exc:
                # Diagnostics must not replace the smoke result or expose raw Docker errors.
                report["compose_logs_error"] = type(exc).__name__
                with suppress(OSError):
                    (evidence / "compose.log").write_text("Failed to collect Compose logs.\n")
            finally:
                run(compose + ["down", "--volumes", "--remove-orphans"], cwd=tmp, timeout=120)
                report["cleanup"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--build", action="store_true", help="build and remove a temporary image")
    mode.add_argument("--image", help="reuse an existing local image")
    parser.add_argument("--goproxy", help="override the Dockerfile GOPROXY during --build")
    parser.add_argument(
        "--version", help="expected X.Y.Z or vX.Y.Z (default: backend/scripts/resolve-version.sh)"
    )
    parser.add_argument("--output-dir", type=Path, help="new evidence directory (default: unique path in /tmp)")
    args = parser.parse_args()
    if args.goproxy and not args.build:
        parser.error("--goproxy requires --build")
    if args.image is not None and (not args.image or args.image.startswith("-")):
        parser.error("invalid local image reference")

    project = "sub2api-e2e-" + secrets.token_hex(6)
    evidence = args.output_dir or Path("/tmp") / (project + "-evidence")
    evidence.mkdir(mode=0o700, parents=True, exist_ok=False)
    (evidence / "compose.log").write_text("Stack not started or logs unavailable.\n")
    report = {"project": project, "status": "FAIL", "stage": "preflight", "checks": [], "cleanup": True}
    print(f"Evidence at {evidence}", flush=True)
    image = args.image or project + ":smoke"
    try:
        check_local_docker()
        commit = run(["git", "rev-parse", "HEAD"]).strip()
        version = (
            args.version if args.version is not None else run(["./backend/scripts/resolve-version.sh"]).strip()
        )
        require(re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", version), "expected a clean X.Y.Z version")
        version = version.removeprefix("v")
        report.update(commit=commit, version=version)
        if args.build:
            report["stage"] = "image build"
            cmd = [
                "docker",
                "build",
                "--file",
                "Dockerfile",
                "--tag",
                image,
                "--build-arg",
                "VERSION=" + version,
                "--build-arg",
                "COMMIT=" + commit,
            ]
            if args.goproxy:
                cmd.extend(["--build-arg", "GOPROXY=" + args.goproxy, "--build-arg", "GOSUMDB=sum.golang.org"])
            # Don't inherit a selected remote Buildx builder.
            build_env = os.environ.copy()
            build_env.pop("BUILDX_BUILDER", None)
            subprocess.run([*cmd, "."], cwd=ROOT, check=True, timeout=1200, env=build_env)
        try:
            report["stage"] = "offline image version"
            image_id = run(["docker", "image", "inspect", "--format", "{{.Id}}", image]).strip()
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", image_id), "local image not found")
            report["image_id"] = image_id
            output = run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network=none",
                    "--user",
                    "1000:1000",
                    "--pull=never",
                    image_id,
                    "--version",
                ],
                combined=True,
            )
            verify_version(output, version, commit)
            report["checks"].append("offline version and commit")
            run_stack(image_id, version, evidence, report)
        finally:
            if args.build:
                run(["docker", "image", "rm", image])
        report.update(status="PASS", stage="complete")
    except Failure as exc:
        report["error"] = str(exc)
    except (OSError, subprocess.SubprocessError, LookupError, ValueError, TypeError, AttributeError) as exc:
        # Raw exceptions may contain a command, a token or response data.
        report["error"] = type(exc).__name__
    finally:
        (evidence / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
