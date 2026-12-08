#!/usr/bin/env python3
"""Preview or apply small-host Ubuntu journal and logrotate settings."""
import argparse
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile


FILES = Path(__file__).resolve().parent
STANZAS = {
    "rsyslog": "/var/log/syslog",
    "nginx": "/var/log/nginx/",
    "postgresql-common": "/var/log/postgresql/",
}
DROPINS = {
    "etc/systemd/journald.conf.d/85-host-journal.conf": "85-host-journal.conf",
    "etc/systemd/system/logrotate.timer.d/85-logrotate-hourly.conf": "85-logrotate-hourly.conf",
}


def add_maxsize(original, name):
    lines = original.splitlines(keepends=True)
    start = None
    header_start = 0
    in_script = False
    found = False
    insertions = []
    size_directives = []
    for i, line in enumerate(lines):
        token = line.strip()
        if not token or token.startswith("#"):
            continue
        if in_script:
            if token == "endscript":
                in_script = False
            continue
        if token.endswith("{"):
            if start is not None:
                raise ValueError(f"{name}: nested or nonstandard logrotate stanza")
            start = i
            size_directives = []
        elif token == "}":
            if start is None:
                raise ValueError(f"{name}: unmatched closing brace")
            header = "".join(part for part in lines[header_start:start + 1]
                             if not part.lstrip().startswith("#"))
            if STANZAS[name] in header:
                found = True
                if size_directives:
                    if size_directives != [["maxsize", "32M"]]:
                        raise ValueError(f"{name}: existing size policy requires review")
                else:
                    insertions.append(start + 1)
            start = None
            header_start = i + 1
        elif start is not None:
            if token in {"prerotate", "postrotate", "firstaction", "lastaction", "preremove"}:
                in_script = True
            elif token.split()[0] in {"maxsize", "size", "minsize"}:
                size_directives.append(token.split())
    if start is not None or in_script or not found:
        raise ValueError(f"{name}: did not find a complete owned host log stanza")
    for i in reversed(insertions):
        lines.insert(i, "    maxsize 32M\n")
    return "".join(lines)


def changes(root):
    candidates = {}
    for name in STANZAS:
        dest = root / "etc/logrotate.d" / name
        if not dest.exists():
            print(f"Skipping absent package rule {name}", file=sys.stderr)
            continue
        candidates[dest] = add_maxsize(dest.read_text(), name)
    for dest, src in DROPINS.items():
        candidates[root / dest] = (FILES / src).read_text()
    for dest in candidates:
        if dest.is_symlink() or (dest.exists() and not dest.is_file()):
            raise ValueError(f"Unexpected configuration file type: {dest}")
    return {dest: new for dest, new in candidates.items()
            if not dest.exists() or dest.read_text() != new}


def validate_logrotate(root, proposed):
    # Keep all existing included rules so logrotate checks duplicate ownership,
    # while using --debug to avoid touching logs, state or reopen hooks.
    binary = shutil.which("logrotate") or "/usr/sbin/logrotate"
    main = (root / "etc/logrotate.conf").read_text()
    pattern = r"(?m)^(\s*include\s+)/etc/logrotate\.d/?[ \t]*$"
    with tempfile.TemporaryDirectory(prefix="host-log-check-") as scratch:
        mirror = Path(scratch) / "rules"
        shutil.copytree(root / "etc/logrotate.d", mirror)
        for dest, new in proposed.items():
            if dest.parent == root / "etc/logrotate.d":
                (mirror / dest.name).write_text(new)
        main, count = re.subn(pattern, lambda m: m[1] + str(mirror), main)
        if count != 1:
            raise ValueError("Expected one include for /etc/logrotate.d in logrotate.conf")
        test = Path(scratch) / "logrotate.conf"
        test.write_text(main)
        result = subprocess.run([binary, "--debug", "--state", "/dev/null", str(test)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if result.returncode:
            raise ValueError("logrotate preflight failed:\n" + result.stdout)


def write_atomic(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.stat() if path.exists() else None
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".host-policy-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(contents)
            if existing:
                os.fchown(stream.fileno(), existing.st_uid, existing.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(existing.st_mode) if existing else 0o644)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def activate(journal, timer):
    if timer:
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "try-restart", "logrotate.timer"], check=True)
    if journal:
        subprocess.run(["systemctl", "restart", "systemd-journald.service"], check=True)


def apply(root, proposed):
    backup = root / "var/backups/gifgloo-retention/host-logs-last"
    backup.mkdir(mode=0o700, parents=True, exist_ok=True)
    print(f"Last pre-change files: {backup}", flush=True)
    originals = {}
    for dest in proposed:
        originals[dest] = dest.read_text() if dest.exists() else None
        if dest.exists():
            saved = backup / dest.relative_to(root)
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, saved)
    (backup / "created-files").write_text("".join(str(path.relative_to(root)) + "\n"
        for path, original in originals.items() if original is None))
    journal = any(dest.name == "85-host-journal.conf" for dest in proposed)
    timer = any(dest.name == "85-logrotate-hourly.conf" for dest in proposed)
    written = []
    try:
        for dest, new in proposed.items():
            write_atomic(dest, new)
            written.append(dest)
        if root == Path("/"):
            activate(journal, timer)
    except BaseException:
        print("Restoring original configuration", file=sys.stderr)
        for dest in reversed(written):
            if originals[dest] is None:
                dest.unlink(missing_ok=True)
            else:
                write_atomic(dest, originals[dest])
        if root == Path("/"):
            activate(journal, timer)
        raise


def run(args):
    root = args.root.resolve()
    if root == Path("/") and args.apply and os.geteuid() != 0:
        raise PermissionError("Applying live system settings requires root")
    proposed = changes(root)
    validate_logrotate(root, proposed)
    if not proposed:
        print("Configuration already matches. Logrotate preflight passed.")
        return
    for dest in proposed:
        print(f"Host log configuration change: {dest}")
    if args.apply:
        apply(root, proposed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Install the validated configuration")
    parser.add_argument("--root", type=Path, default=Path("/"),
                        help="Use a staged Ubuntu root. Service restarts only run on /")
    args = parser.parse_args()
    try:
        if args.apply:
            lock = args.root.resolve() / "run/lock/host-log-policy.lock"
            lock.parent.mkdir(parents=True, exist_ok=True)
            with lock.open("a") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX)
                run(args)
        else:
            run(args)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
