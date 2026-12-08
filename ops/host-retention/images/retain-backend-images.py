#!/usr/bin/env python3
"""Keep verified current and rollback releases on the EC2 Docker host."""

import argparse
from datetime import datetime
import re
import subprocess


REPOSITORY = "ghcr.io/gigcot/gifgloo-backend"
RELEASE_TAG = re.compile(re.escape(REPOSITORY) + r":[a-f0-9]{40}")
CONTAINER = "gifgloo-backend"


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def release(value):
    ref = value if ":" in value else f"{REPOSITORY}:{value}"
    if not RELEASE_TAG.fullmatch(ref):
        raise argparse.ArgumentTypeError(f"Expected a full backend commit SHA: {value}")
    return ref


def image_info(ref):
    # Request only immutable image metadata, never the image/container environment.
    data = docker("image", "inspect", "-f", "{{.Id}} {{.Created}}", ref)
    image_id, created = data.split()
    created = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), created)
    return image_id, datetime.fromisoformat(created.replace("Z", "+00:00"))


def run(mode, record, still_active):
    container = docker("ps", "-q", "--filter", f"name=^/{CONTAINER}$")
    if not container:
        print("No running backend container; keeping all images.")
        return
    active, active_id = docker(
        "container", "inspect", "-f", "{{.Config.Image}} {{.Image}}", container
    ).split()
    if not RELEASE_TAG.fullmatch(active):
        print("Running container does not have a backend release tag; keeping all images.")
        return
    tagged_id, active_created = image_info(active)
    if tagged_id != active_id:
        print("Running image differs from its release tag; keeping all images.")
        return

    if active != record["expected"]:
        print("Running release differs from the verified deployment; keeping all images.")
        return
    previous = record["previous"]
    if not RELEASE_TAG.fullmatch(previous) or previous == active:
        print("No distinct rollback release; keeping all images.")
        return
    previous_id, previous_created = image_info(previous)
    if previous_id != record["previous_id"]:
        print("Recorded rollback image has changed; keeping all images.")
        return

    print(f"Keeping current {active} and rollback {previous}.")
    cutoff = min(active_created, previous_created)
    rows = docker("image", "ls", REPOSITORY, "--no-trunc", "--format",
                  "{{.Repository}}:{{.Tag}} {{.ID}}")
    for row in rows.splitlines():
        ref, listed_id = row.split()
        if not RELEASE_TAG.fullmatch(ref) or listed_id in (active_id, previous_id):
            continue
        image_id, created = image_info(ref)
        if image_id != listed_id or created >= cutoff:
            continue
        if docker("ps", "-aq", "--filter", f"ancestor={image_id}"):
            continue
        if mode == "preview":
            print(f"Would remove {ref}")
        else:
            if not still_active():
                print("Backend changed during cleanup; keeping remaining images.")
                return
            print(f"Removing {ref}", flush=True)
            docker("image", "rm", "--no-prune", ref)
