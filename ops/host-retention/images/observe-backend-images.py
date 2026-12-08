#!/usr/bin/env python3
"""Record verified release transitions from local Docker events."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time


spec = importlib.util.spec_from_file_location(
    "image_policy", Path(__file__).with_name("retain-backend-images.py")
)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


def live():
    container = policy.docker("ps", "--no-trunc", "-q", "--filter", f"name=^/{policy.CONTAINER}$")
    if not container:
        return None
    data = policy.docker("container", "inspect", "-f",
                         "{{.Name}} {{.State.Running}} {{.Config.Image}} {{.Image}} {{.State.StartedAt}}",
                         container)
    name, running, ref, image, started = data.split()
    if name != "/" + policy.CONTAINER or running != "true" or not policy.RELEASE_TAG.fullmatch(ref):
        return None
    return {"id": container, "ref": ref, "image": image, "started": started}


@contextmanager
def locked(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory / "releases.json"


def read_record(path):
    return json.loads(path.read_text()) if path.exists() else {}


def record(path, active, previous, previous_id):
    value = {"expected": active["ref"], "active": active,
             "previous": previous, "previous_id": previous_id}
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value) + "\n")
    os.replace(temp, path)
    print(f"Current {active['ref']}; rollback {previous}", flush=True)


def boot_epoch():
    with open("/proc/stat") as source:
        for line in source:
            if line.startswith("btime "):
                return int(line.split()[1])
    raise ValueError("Missing kernel boot time")


def matches_after_boot(saved, active):
    prior = saved.get("active")
    if not prior or saved.get("expected") != active["ref"]:
        return False
    # Docker starts the same container with a new StartedAt after a host reboot.
    # A recreated container or an unobserved same-boot restart needs fresh evidence.
    if any(prior.get(key) != active[key] for key in ("id", "ref", "image")):
        return False
    try:
        old = datetime.strptime(prior["started"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        new = datetime.strptime(active["started"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        boot = datetime.fromtimestamp(boot_epoch(), timezone.utc)
        if not (prior["started"].endswith("Z") and active["started"].endswith("Z") and old < boot <= new):
            return False
    except (OSError, KeyError, ValueError):
        return False
    previous = saved.get("previous", "")
    if previous == active["ref"] or not policy.RELEASE_TAG.fullmatch(previous):
        return False
    return (policy.image_info(active["ref"])[0] == active["image"] and
            policy.image_info(previous)[0] == saved.get("previous_id"))


def transition(path, outgoing, incoming):
    if outgoing["ref"] == incoming["ref"]:
        prior = read_record(path)
        if outgoing["image"] != incoming["image"]:
            return
        if prior.get("active") != outgoing and not matches_after_boot(prior, outgoing):
            return
        previous, previous_id = prior["previous"], prior["previous_id"]
    else:
        previous, previous_id = outgoing["ref"], outgoing["image"]
    if policy.image_info(previous)[0] != previous_id:
        print("Outgoing release tag differs from observed image; keeping all images.", flush=True)
        return
    record(path, incoming, previous, previous_id)


def consume(events, directory, active):
    outgoing = None
    for line in events:
        action, container, name = line.rstrip("\n").split("\t")
        if action == "die":
            if active and active["id"] == container:
                outgoing, active = active, None
            continue
        if name != policy.CONTAINER or action != "start":
            continue
        incoming = live()
        if incoming is None or incoming["id"] != container:
            # The start has already been superseded; continuity cannot be proved.
            outgoing, active = None, None
            continue
        if outgoing:
            with locked(directory) as path:
                transition(path, outgoing, incoming)
        outgoing, active = None, incoming


def watch(directory):
    # Replaying from before the snapshot covers events during subscription setup.
    anchor = time.time_ns()
    active = live()
    since = f"{anchor // 1_000_000_000}.{anchor % 1_000_000_000:09d}"
    command = ["docker", "events", "--since", since, "--filter", "type=container",
               "--filter", "event=start", "--filter", "event=die", "--format",
               '{{.Action}}\t{{.Actor.ID}}\t{{index .Actor.Attributes "name"}}']
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as proc:
        try:
            consume(proc.stdout, directory, active)
        finally:
            proc.terminate()
    raise SystemExit("Docker event stream ended; restarting observation.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/gifgloo-retention/images"))
    modes = parser.add_subparsers(dest="mode", required=True)
    init = modes.add_parser("init")
    init.add_argument("--current", required=True, type=policy.release)
    init.add_argument("--previous", required=True, type=policy.release)
    for mode in ("watch", "preview", "apply"):
        modes.add_parser(mode)
    args = parser.parse_args()
    if args.mode == "watch":
        watch(args.state_dir)
        return
    with locked(args.state_dir) as path:
        active = live()
        if args.mode == "init":
            if not active or args.current != active["ref"] or args.previous == args.current:
                raise SystemExit("Expected current and distinct rollback releases could not be confirmed.")
            if policy.image_info(args.current)[0] != active["image"]:
                raise SystemExit("Current release tag points to a different image.")
            record(path, active, args.previous, policy.image_info(args.previous)[0])
            return
        saved = read_record(path)
        if not active or saved.get("active") != active:
            if not active or not matches_after_boot(saved, active):
                print("No verified rollback for this running container; keeping all images.")
                return
            if args.mode == "apply":
                record(path, active, saved["previous"], saved["previous_id"])
        policy.run(args.mode, saved,
                   still_active=lambda: live() == active)


if __name__ == "__main__":
    main()
