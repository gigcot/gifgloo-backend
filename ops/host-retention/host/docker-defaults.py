#!/usr/bin/env python3
"""Merge bounded json-file defaults into the host's Docker daemon configuration."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time


CONFIG = Path("/etc/docker/daemon.json")
HISTORY = Path("/var/backups/gifgloo-retention")
PENDING = Path("/var/lib/gifgloo-retention/daemon-change.json")


def desired(options):
    if options.get("log-driver", "json-file") != "json-file":
        raise ValueError("Existing Docker log driver differs from json-file; review before changing it")
    logs = dict(options.get("log-opts", {}))
    limit = re.fullmatch(r"([1-9][0-9]*)([kmg]?)b?", str(logs.get("max-size", "")).lower())
    if not limit or int(limit[1]) * 1024 ** ("kmg".find(limit[2]) + 1 if limit[2] else 0) > 10 * 1024**2:
        logs["max-size"] = "10m"
    file_count = str(logs.get("max-file", ""))
    if not file_count.isdigit() or not 1 <= int(file_count) <= 3:
        logs["max-file"] = "3"
    return {**options, "log-driver": "json-file", "log-opts": logs}


def replace(path, data, mode, validate=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            if validate:
                subprocess.run(["dockerd", "--validate", "--config-file", str(temp)], check=True,
                               stdout=subprocess.DEVNULL)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def encode(options):
    return (json.dumps(options, indent=2) + "\n").encode()


def ctl(verb):
    subprocess.run(["systemctl", verb, "docker.service"], check=True, timeout=120)


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=30).strip()


def wait_live_restore():
    for _ in range(15):
        if docker("info", "-f", "{{.LiveRestoreEnabled}}") == "true":
            return
        time.sleep(1)
    raise RuntimeError("Docker did not enable live restore; no restart attempted")


def configure():
    if CONFIG.is_symlink() or (CONFIG.exists() and not CONFIG.is_file()):
        raise ValueError("Unexpected Docker config file type")
    existing = CONFIG.read_bytes() if CONFIG.exists() else None
    current = json.loads(existing) if existing is not None else {}
    if PENDING.exists():
        prior = json.loads(PENDING.read_text())
        original = prior["original"]
        mode = prior["mode"]
        original_bytes = None if original is None else original.encode()
        baseline = json.loads(original) if original is not None else {}
    else:
        original_bytes = existing
        mode = stat.S_IMODE(CONFIG.stat().st_mode) if CONFIG.exists() else 0o600
        baseline = current
    target = desired(baseline)
    interim = {**target, "live-restore": True}
    if not PENDING.exists() and current == target:
        print("Docker log defaults already bounded.")
        return
    if current not in (baseline, interim, target):
        raise RuntimeError("Docker config was independently edited during a previous rollout")
    if not PENDING.exists():
        HISTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = HISTORY / "daemon-before-last-change.json"
        if original_bytes is None:
            backup.unlink(missing_ok=True)
        else:
            replace(backup, original_bytes, 0o600)
        prior = {"original": original_bytes.decode() if original_bytes is not None else None, "mode": mode}
        PENDING.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        replace(PENDING, encode(prior), 0o600)
    running = subprocess.run(["systemctl", "is-active", "--quiet", "docker.service"]).returncode == 0
    try:
        if running:
            containers = set(docker("ps", "-q", "--no-trunc").split())
            replace(CONFIG, encode(interim), mode, validate=True)
            ctl("reload")
            wait_live_restore()
            ctl("restart")
            if not containers.issubset(docker("ps", "-q", "--no-trunc").split()):
                raise RuntimeError("Container list changed during the Docker reload")
        if not running or interim != target:
            replace(CONFIG, encode(target), mode, validate=True)
            if running:
                ctl("reload")
    except BaseException:
        # Leave the bounded pending record for a safe retry, even on interruption.
        if original_bytes is None:
            CONFIG.unlink(missing_ok=True)
        else:
            replace(CONFIG, original_bytes, mode)
        if running:
            if subprocess.run(["systemctl", "is-active", "--quiet", "docker.service"]).returncode == 0:
                ctl("reload")
            else:
                ctl("start")
        raise
    PENDING.unlink()
    print("Docker logging defaults installed.")


if __name__ == "__main__":
    configure()
