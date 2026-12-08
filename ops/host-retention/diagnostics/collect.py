#!/usr/bin/env python3
"""Collect a bounded UTC-day summary. No log lines leave this process."""
import argparse
import datetime as dt
import fcntl
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

UTC = dt.timezone.utc
STATE = Path("/var/lib/gifgloo-host-diagnostics")
HERE = Path(__file__).resolve().parent
JOURNAL_LIMIT = 128
LOG_LIMIT = 1500
DOCKER = "/usr/bin/docker"
RULES = {
    "disk_full": ["--grep=No space left on device|ENOSPC"],
    "out_of_memory": ["_TRANSPORT=kernel", "--grep=Out of memory|Killed process|oom-kill"],
    "filesystem_io_error": ["_TRANSPORT=kernel", "--grep=I/O error|EXT4-fs error|XFS.*corruption"],
    "docker_service_error": ["-u", "docker.service", "-p", "err"],
    "nginx_service_error": ["-u", "nginx.service", "-p", "err"],
    "journald_service_error": ["-u", "systemd-journald.service", "-p", "err"],
}


def bounded_read(command, byte_limit):
    """Keep stdout in bounded memory and stop a noisy or hung producer."""
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError:
        return b"command unavailable", "unavailable"
    chunks = bytearray()
    deadline = time.monotonic() + 20
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not sel.select(remaining):
                    return bytes(chunks), "limited"
                part = os.read(proc.stdout.fileno(), min(16384, byte_limit + 1 - len(chunks)))
                if not part:
                    code = proc.wait(timeout=max(1, deadline - time.monotonic()))
                    return bytes(chunks), "ok" if code == 0 else "unavailable"
                chunks.extend(part)
                if len(chunks) > byte_limit:
                    return bytes(chunks[:byte_limit]), "limited"
    except subprocess.TimeoutExpired:
        return bytes(chunks), "limited"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        proc.stdout.close()


def events(stamps, status):
    return {"count": len(stamps), "first_utc_epoch": min(stamps, default=None),
            "last_utc_epoch": max(stamps, default=None), "sample": status}


def cpu_sample():
    # /proc/stat CPU fields are user, nice, system, idle, iowait, irq, softirq, steal.
    # Guest counters are already included in user/nice. iowait is counted as idle.
    def counter():
        with open("/proc/stat", "rb") as source:
            head = source.readline(512).split()
        if head[:1] != [b"cpu"] or len(head) < 6:
            raise ValueError("missing aggregate CPU counters")
        fields = list(map(int, head[1:9]))
        return sum(fields), fields[3] + fields[4]
    try:
        total_before, idle_before = counter()
        time.sleep(1)
        total_after, idle_after = counter()
    except (OSError, ValueError):
        return None
    delta, idle = total_after - total_before, idle_after - idle_before
    if delta <= 0 or not 0 <= idle <= delta:
        return None
    return round(100 * (delta - idle) / delta, 2)


def app_file_errors(start, end):
    script = (HERE / "fastapi_file.py").read_text()
    raw, status = bounded_read([DOCKER, "exec", "gifgloo-backend", "python", "-c",
                                script, str(start), str(end)], 1024)
    if status == "ok":
        try:
            record = json.loads(raw)
            # Rebuild the allow-listed output; Docker stderr never flows to the archive.
            count = record["count"]
            first, last = record["first_utc_epoch"], record["last_utc_epoch"]
            quality = record["sample"]
            if (type(count) is int and 0 <= count <= 1500 and quality in ("ok", "limited", "unavailable")
                    and ((count == 0 and first is None and last is None) or
                         (count > 0 and type(first) is int and type(last) is int and start <= first <= last < end))):
                return dict(count=count, first_utc_epoch=first, last_utc_epoch=last, sample=quality)
        except (ValueError, TypeError, KeyError):
            pass
    return events([], "unavailable")


def collect(day):
    start = int(dt.datetime.combine(day, dt.time.min, UTC).timestamp())
    end = start + 86400
    result = {}
    for name, match in RULES.items():
        cmd = ["journalctl", "--quiet", "--no-pager", "--output=json",
               "--output-fields=__REALTIME_TIMESTAMP", "--since=@" + str(start),
               "--until=@" + str(end), "--lines=" + str(JOURNAL_LIMIT + 1)] + match
        raw, status = bounded_read(cmd, 96 * 1024)
        stamps = []
        for line in raw.splitlines():
            try:
                stamp = int(json.loads(line)["__REALTIME_TIMESTAMP"]) // 1000000
            except (ValueError, TypeError, KeyError):
                continue
            if start <= stamp < end:
                stamps.append(stamp)
        if len(stamps) > JOURNAL_LIMIT:
            status = "limited"
        # journalctl --grep returns 1 if nothing matched. Errors share the code.
        # Keep "unavailable" for actual errors, and mark a silent empty result separately.
        if status == "unavailable" and not raw.strip() and "--grep" in " ".join(match):
            status = "no_matches_reported"
        result[name] = events(stamps[:JOURNAL_LIMIT], status)

    raw, status = bounded_read(
        [DOCKER, "logs", "--timestamps", "--since", str(start), "--until", str(end),
         "--tail", str(LOG_LIMIT + 1), "gifgloo-backend"], 384 * 1024)
    lines = raw.splitlines()
    if len(lines) > LOG_LIMIT:
        status = "limited"
    app_errors, http_5xx = [], []
    for line in lines[:LOG_LIMIT]:
        m = re.match(rb"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z (.*)$", line)
        if not m:
            continue
        try:
            stamp = int(dt.datetime.fromisoformat(m[1].decode()).replace(tzinfo=UTC).timestamp())
        except ValueError:
            continue
        if not start <= stamp < end:
            continue
        if re.match(rb"^(?:\[?(?:\d{4}-\d\d-\d\d[ T][\d:.,+Z-]+)\]?\s+)?(?:ERROR|CRITICAL)\b", m[2]):
            app_errors.append(stamp)
        if re.search(rb'"\s+5\d\d(?:\s|$)', m[2]):
            http_5xx.append(stamp)
    result["backend_error"] = events(app_errors, status)
    result["backend_http_5xx"] = events(http_5xx, status)
    result["app_file_error"] = app_file_errors(start, end)
    cpu = cpu_sample()
    disk = shutil.disk_usage("/")
    fs = os.statvfs("/")
    return {"schema": 1, "day_utc": day.isoformat(),
            "sampled_utc_epoch": int(time.time()), "host_cpu_busy_percent_1s": cpu, "events": result,
            "root_bytes": {"total": disk.total, "available": disk.free},
            "root_inodes": {"total": fs.f_files, "available": fs.f_favail}}


def remote(action, **kwargs):
    cmd = [DOCKER, "exec", "-i", "gifgloo-backend", "python", "-c",
           (HERE / "r2.py").read_text()]
    proc = subprocess.run(cmd, input=json.dumps(dict(action=action, **kwargs)),
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=100)
    if proc.returncode != 0:
        raise RuntimeError("private archive request failed")
    return json.loads(proc.stdout)


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["sync", "dry-run", "probe", "readback"])
    parser.add_argument("day", nargs="?", type=dt.date.fromisoformat)
    args = parser.parse_args()
    today = dt.datetime.now(UTC).date()
    day = args.day or today - dt.timedelta(days=1)
    if args.action in ("sync", "probe") and args.day:
        parser.error("this action does not take a date")
    if args.action == "dry-run":
        print(json.dumps(collect(day), indent=2))
        return
    if args.action in ("probe", "readback"):
        print(json.dumps(remote(args.action, day=day.isoformat()), indent=2))
        return
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        oldest = today - dt.timedelta(days=7)
        for path in STATE.iterdir():
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.(json|sent|pruned)", path.name):
                if dt.date.fromisoformat(path.stem) < oldest:
                    path.unlink()
        record = STATE / (day.isoformat() + ".json")
        if not record.exists():
            tmp = STATE / ".record.tmp"
            tmp.write_text(json.dumps(collect(day), separators=(",", ":")))
            tmp.replace(record)
        pending = [p for p in sorted(STATE.glob("????-??-??.json"))
                   if not p.with_suffix(".sent").exists()]
        for path in pending:
            answer = remote("put", record=json.loads(path.read_text()))
            if answer.get("verified") is not True:
                raise RuntimeError("upload verification failed")
            path.with_suffix(".sent").touch(mode=0o600)
        # If a previous prune failed after upload, retry while an upload is verified
        # for this run's reporting date, including on the next hourly timer.
        pruned = record.with_suffix(".pruned")
        if record.with_suffix(".sent").exists() and not pruned.exists():
            remote("prune", day=day.isoformat())
            pruned.touch(mode=0o600)
    print("diagnostics synchronized")


if __name__ == "__main__":
    try:
        run()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print("diagnostics action failed (" + type(exc).__name__ + ")", file=sys.stderr)
        sys.exit(1)
