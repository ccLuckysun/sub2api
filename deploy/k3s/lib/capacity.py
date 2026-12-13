"""Reference/target traffic with explicit windows, monotonic deadlines and bounded queues."""

import collections
import contextlib
import json
import math
import secrets
import select
import shlex
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import business as b
import cases
import clients as c
import offline
import recovery
from core import SSH, K, digest, latest, mutex, need, read, save, ssh, wait


def p95(values):
    need(values, "missing latency series")
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def expected_bills(posted, events):
    entered = [e for e in events if e["event"] == "entered"]
    counts = collections.Counter(e["id"] for e in entered)
    attempts = {e["id"]: e for e in entered}
    ids = []
    for row in posted:
        marker = row["marker"]
        need(counts[marker] == 1, "upstream mismatch")
        event = attempts[marker]
        need(event["transport"] == row["kind"], "upstream transport mismatch")
        if row["kind"] == "ws":
            need(row["id"] == "resp_" + event["attempt"], "WS billing ID mismatch")
        else:
            need(row["id"].startswith("client:"), "missing client ID")
        ids.append(row["id"])
    need(
        len(ids) == len(set(ids)) == len({x["marker"] for x in posted}),
        "duplicate traffic ID",
    )
    return ids


def sample():
    return json.loads(
        ssh(
            "python3 -B -",
            data=(K / "monitoring/load_sample.py").read_text(),
            timeout=12,
        )
    )


def validate_sample(row, limits):
    need(
        row["pg"] <= 55 and row["redis"] < 0.85 * 256 * 1048576 and row["disk"] >= 0.20,
        "database or disk limit",
    )
    need(row["evictions"] == 0 and row["redisOOM"] == "count=0", "Redis errors")
    need(row["pressure"] == "False", "memory pressure")
    working = row["working"]
    need(set(working) == set(limits), "container samples incomplete")
    need(
        sum(
            working[n]
            for n in [
                "prometheus",
                "alertmanager",
                "grafana",
                "node-exporter",
                "kube-state-metrics",
            ]
        )
        <= 850,
        "monitoring memory",
    )


def check_scrapes(port):
    jobs = cases.prom(port, "up")
    need(
        {r["metric"]["job"] for r in jobs if r["value"][1] == "1"}
        == {"prometheus", "alertmanager", "node", "sub2api", "kube-state-metrics"},
        "scrape gap",
    )


@contextlib.contextmanager
def sampler(slots):
    # Connect before measuring. Only send a start signal once the traffic clock is running.
    code = (K / "monitoring/load_sample.py").read_text()
    remote = shlex.join(["python3", "-Bu", "-c", code, str(slots)])
    with subprocess.Popen(
        [*SSH, remote],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as proc:

        def line():
            need(select.select([proc.stdout], [], [], 15)[0], "sample stream stalled")
            raw = proc.stdout.readline(8192)
            need(raw.endswith(b"\n"), "sample stream interrupted")
            return raw.strip()

        def rows():
            proc.stdin.write(b"start\n")
            while True:
                data = line()
                if data == b"done":
                    break
                yield json.loads(data)
            need(proc.wait(timeout=6) == 0, "sampling failed")

        try:
            need(line() == b"ready", "host sampler not ready")
            yield rows()
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def collect_window(folder, phases, interval, stream, stop):
    limits = latest("offline")["limits"]
    result = {n: [] for n in phases}
    end = 0
    bounds = []
    for n, (duration, _) in phases.items():
        need(duration % interval == 0, "partial slot")
        end += duration // interval
        bounds.append((end, n))
    previous = None
    last = -1
    for row in stream:
        if stop.is_set():
            break
        slot = row["slot"]
        need(type(slot) is int and last < slot < end, "invalid sample sequence")
        last = slot
        name = next(n for limit, n in bounds if slot < limit)
        samples = result[name]
        row["slot"] = slot - next(
            limit - phases[n][0] // interval for limit, n in bounds if n == name
        )
        with (folder / (name + "-samples.jsonl")).open("a") as out:
            out.write(json.dumps(row) + "\n")
        validate_sample(row, limits)
        need(
            row["available"] >= (320 if name == "burst" else 512),
            "low available memory",
        )
        if previous is not None:
            need(row["restarts"] == previous["restarts"], "unexpected restart")
            need(0 < row["ts"] - previous["ts"] < 60, "sampling gap")
        previous = row
        samples.append(row)
    for n, (duration, _) in phases.items():
        need(len(result[n]) >= 0.99 * duration / interval, "sample coverage")
    return result


def steady_backup(start, end):
    offset = time.monotonic() - start
    need(0 <= offset < end - start, "backup started outside steady window")
    remote = recovery.backup_now()
    pull_start = time.monotonic()
    need(pull_start < end, "pull started outside steady window")
    pulled = recovery.pull()
    finished = time.monotonic()
    need(
        remote["sha256"] == pulled["sha256"] and remote["file"] == pulled["file"],
        "steady backup changed during pull",
    )
    need(
        pulled.get("localDataRead") is True
        and pulled.get("localTocLines", 0) > 0
        and pulled.get("verified"),
        "unverified offsite copy",
    )
    return dict(
        pulled,
        startOffset=offset,
        pullStartOffset=pull_start - start,
        endOffset=finished - start,
        overrunSeconds=max(0, finished - end),
    )


def window_summary(p, duration, rps, ws, samples, posted, errors, sent, events):
    limits = latest("offline")["limits"]
    use = {n: p95([s["working"][n] for s in samples]) for n in limits}
    need(all(use[n] < 0.9 * limits[n] for n in use), "working set threshold")
    summary = {
        "duration": duration,
        "samples": len(samples),
        "minAvailable": min(s["available"] for s in samples),
        "p95MiB": use,
    }
    if rps:
        normal = [x for x in posted if x["kind"] == "http"]
        streams = [x for x in posted if x["kind"] == "sse"]
        needed = expected_bills(posted, events)
        latency = p95([x["ms"] for x in normal])
        first = p95([x["first_ms"] for x in streams])
        need(
            len(normal) >= 0.95 * duration * rps
            and len(errors) <= 0.001 * sent
            and latency <= p["http_p95_ms"]
            and first <= p["sse_first_delta_p95_ms"],
            "load SLO",
        )
        need(
            len(needed) - len(streams) - len(normal) >= ws and streams,
            "missing streams",
        )

        summary.update(
            verifiedBills=len(needed),
            reusedHTTPS=sum(r["reused"] for r in normal + streams),
            sent=sent,
            completed=len(normal),
            sse=len(streams),
            ws=len(needed) - len(streams) - len(normal),
            errors=len(errors),
            p95ms=latency,
            sseFirstP95=first,
        )
    return summary


def check_settlement(info, expected, cutoff, *, concurrent=False):
    """Verify each steady ID within its own deadline, even while burst traffic runs."""
    need(len(expected) == len(set(expected)) > 0, "duplicate or missing billing IDs")

    def complete():
        row = b.ledger(info, "p2a")
        logs = row["logs"] or []
        claims = row["claims"] or []
        if len(logs) < len(expected) or len(claims) < len(expected):
            return False
        if concurrent:
            if logs != claims or not set(expected).issubset(logs):
                return False
            # The exact union is checked once the last burst request settles.
            b.verify_ledger(row, logs)
        else:
            b.verify_ledger(row, expected)
        return row

    return wait(complete, cutoff - time.monotonic(), 2)


def window(
    folder,
    p,
    port,
    control,
    name,
    duration,
    rps,
    sse,
    ws,
    backup_after=None,
    *,
    burst=None,
):
    """For steady + burst, only the HTTP send rate changes at the boundary."""
    phases = {name: (duration, rps)}
    if burst:
        need(
            name == "steady" and burst[0] == "burst" and burst[3:] == (sse, ws),
            "invalid burst",
        )
        phases["burst"] = burst[1:3]
    limit = max(32, math.ceil(max(rate for _, rate in phases.values()) * 10) + sse + ws)
    need(
        limit <= 200
        and sum(d * (rate + sse + ws) for d, rate in phases.values()) * 0.0012 < 950,
        "unverified quota/concurrency",
    )
    info = b.seed(name, limit=limit)
    stop = threading.Event()
    lock = threading.Lock()
    posted = {n: [] for n in phases}
    errors = {n: [] for n in phases}
    sent = collections.Counter()
    pending = set()

    def phase(now):
        return "burst" if burst and now >= boundary else name

    def record(n, kind, meta):
        with lock:
            row = dict(kind=kind, ts=time.time(), **meta)
            with (folder / (n + ".jsonl")).open("a") as out:
                out.write(json.dumps(row) + "\n")
            (errors if kind == "error" else posted)[n].append(row)

    def normal(n):
        try:
            record(n, "http", c.post(info, size=p["http_body_bytes"], pool=connections))
        except Exception as exc:  # noqa: BLE001 - record each failed attempt without payloads
            record(n, "error", {"reason": type(exc).__name__})

    def trace_stream(meta):
        with lock, (folder / "sse-delivery.jsonl").open("a") as out:
            out.write(json.dumps(meta) + "\n")

    def sse_worker():
        while not stop.is_set() and time.monotonic() < end:
            marker = secrets.token_hex(12)
            b.ctl(
                "set", port=control, id=marker, mode="stream", seconds=p["sse_seconds"]
            )
            now = time.monotonic()
            if stop.is_set() or now >= end:
                return
            record(
                phase(now),
                "sse",
                c.post(
                    info,
                    stream=p["sse_seconds"],
                    marker=marker,
                    pool=connections,
                    on_stream=trace_stream,
                ),
            )

    def ws_worker():
        with c.ws(info) as w:
            due = start
            while not stop.is_set() and time.monotonic() < end:
                record(phase(time.monotonic()), "ws", c.exchange(w))
                due += p["ws_interval_seconds"]
                stop.wait(max(0, due - time.monotonic()))

    def audit(n):
        dns_seconds = c.refresh_load_dns()
        with (folder / "dns-checks.jsonl").open("a") as out:
            out.write(
                json.dumps(
                    {"window": n, "checked": time.time(), "seconds": dns_seconds}
                )
                + "\n"
            )
        check_scrapes(port)
        b.audit(folder, control)

    def steady_check():
        with lock:
            expected = [r["id"] for r in posted[name]]
        check_settlement(info, expected, boundary + 120, concurrent=True)
        save(
            folder / "steady-settlement.json",
            {"ids": len(expected), "secondsAfterSteady": time.monotonic() - boundary},
        )
        return len(expected)

    audit(name)
    with (
        sampler(sum(d for d, _ in phases.values()) // p["sample_seconds"]) as stream,
        contextlib.closing(c.LoadConnections()) as connections,
        ThreadPoolExecutor(max_workers=limit + 4) as pool,
    ):
        start = time.monotonic()
        boundary = start + duration
        end = boundary + (burst[1] if burst else 0)
        tick = start
        next_audit = start + 30
        backup = auditing = settled = None
        sampling = pool.submit(
            collect_window, folder, phases, p["sample_seconds"], stream, stop
        )
        workers = [
            pool.submit(fn)
            for fn, count in [(sse_worker, sse), (ws_worker, ws)]
            for _ in range(count)
        ]
        try:
            while time.monotonic() < end:
                now = time.monotonic()
                n = phase(now)
                rate = phases[n][1]
                origin = boundary if n == "burst" else start
                if (
                    backup_after is not None
                    and backup is None
                    and now - start >= backup_after
                ):
                    backup = pool.submit(steady_backup, start, boundary)
                if burst and not settled and now >= boundary + min(65, burst[1] - 1):
                    settled = pool.submit(steady_check)
                for f in [sampling, backup, auditing, settled, *workers]:
                    if f and f.done():
                        f.result()
                if now >= next_audit:
                    need(not auditing or auditing.done(), "upstream audit stalled")
                    auditing = pool.submit(audit, n)
                    next_audit = now + 30
                for f in tuple(pending):
                    if f.done():
                        f.result()
                        pending.remove(f)
                if now >= tick:
                    if now - start >= 60:
                        recent = sum(
                            t["ts"] >= time.time() - 60
                            for rows in errors.values()
                            for t in rows
                        )
                        need(recent <= 0.01 * rate * 60, "error stop")
                    tick = now + p["sample_seconds"]
                if rate and sent[n] / rate <= now - origin:
                    need(len(pending) < limit - sse - ws, "generator saturated")
                    pending.add(pool.submit(normal, n))
                    sent[n] += 1
                else:
                    time.sleep(0.02)
        finally:
            stop.set()
        samples = sampling.result()
        if auditing:
            auditing.result()
        for f in [*workers, *pending]:
            f.result()
        b.audit(folder, control)
        events = []
        if rps:
            events = [
                json.loads(line)
                for line in (folder / "upstream.jsonl").read_text().splitlines()
            ]
            ids = expected_bills([r for rows in posted.values() for r in rows], events)
            ledger = check_settlement(info, ids, end + 120)
            save(
                folder / (name + "-ledger.json"),
                {
                    "verified": len(ids),
                    "balance": ledger["balance"],
                    "secondsAfterWindow": time.monotonic() - end,
                },
            )
        if name == "steady":
            need(backup is not None, "missing steady backup")
            save(folder / "steady-backup.json", backup.result())
            need(
                settled and settled.result() == len(posted[name]), "late steady request"
            )
    return {
        n: window_summary(
            p, d, rate, ws, samples[n], posted[n], errors[n], sent[n], events
        )
        for n, (d, rate) in phases.items()
    }


def windows(p):
    return [
        ("baseline", p.get("baseline_minutes", 15) * 60, 0, 0, 0),
        ("warmup", p["warmup_minutes"] * 60, 1, 2, 1),
        (
            "steady",
            p["steady_minutes"] * 60,
            p["http_rps"],
            p["sse_concurrency"],
            p["ws_concurrency"],
            p.get("backup_after_minutes", 30) * 60,
        ),
        (
            "burst",
            p["burst_minutes"] * 60,
            p["http_rps"] * p["burst_factor"],
            p["sse_concurrency"],
            p["ws_concurrency"],
        ),
        ("recovery", p.get("recovery_minutes", 15) * 60, 0, 0, 0),
    ]


def load(folder, path):
    p = offline.profile(path)
    checksum = digest(path)
    need(
        latest("offline")["profiles"].get(path.name) == checksum,
        "profile not validated offline",
    )
    cases.backup_gate()
    result = {"mode": p["mode"], "profile": path.name, "sha256": checksum}
    with mutex("traffic", True), b.forward("svc/prometheus", 9090) as port:
        # Keep the first started profile across attempts, including interrupted runs.
        selection = folder.parent / "selection.json"
        if not selection.exists():
            save(selection, result)
        need(read(selection) == result, "cannot switch frozen load profile in this RUN")
        save(folder / "profile.json", p)
        with c.load_dns(), b.forward("deploy/mock", 9001) as control:
            baseline, warmup, steady, burst, recovery_window = windows(p)
            for args in (baseline, warmup, steady, recovery_window):
                completed = window(
                    folder,
                    p,
                    port,
                    control,
                    *args,
                    burst=burst if args == steady else None,
                )
                for n, summary in completed.items():
                    save(folder / (n + "-complete.json"), summary)
                    result[n] = summary
        info = b.seed("payload")
        result["payloads"] = []
        for n in (1, 8, 32):
            outcome = c.post(info, size=n * 1048576, timeout=600)
            result["payloads"].append(outcome)
            save(folder / f"payload-{n}MiB.json", dict(outcome, bytes=n * 1048576))
        check_settlement(
            info, [row["id"] for row in result["payloads"]], time.monotonic() + 120
        )
    b.reconcile()
    return result


def observe(folder, hours):
    need(hours >= 24, "24 h observation required")
    count = 0
    start = time.monotonic()
    with b.forward("svc/prometheus", 9090) as port:
        while time.monotonic() - start < hours * 3600:
            check_scrapes(port)
            row = sample()
            validate_sample(row, latest("offline")["limits"])
            if count == 0:
                first = row
            need(
                row["restarts"] == first["restarts"] and b.ready(),
                "observation gap or restart",
            )
            if count % 12 == 0:
                b.bill(1)
                b.audit(folder)
            with (folder / "observe.jsonl").open("a") as out:
                out.write(json.dumps(row) + "\n")
            count += 1
            time.sleep(max(0, start + count * 300 - time.monotonic()))
    need(count >= hours * 12, "missing observation")
    b.reconcile()
    return {"hours": hours, "samples": count}
