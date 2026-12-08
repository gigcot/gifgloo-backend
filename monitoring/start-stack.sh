#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

compose=(docker compose --env-file .env -f monitoring/docker-compose.yml)
storage=/var/lib/gifgloo-alloy
alloy=$("${compose[@]}" ps --all --quiet alloy)
sudo mkdir -p "$storage"

if [[ -n "$alloy" ]]; then
    mount=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data-alloy"}}{{.Source}}{{end}}{{end}}' "$alloy")
    status=$(docker inspect -f '{{.State.Status}}' "$alloy")
    if [[ "$mount" != "$storage" && "$status" != created ]]; then
        # Stop the legacy reader so its final file offsets are flushed before copying.
        if [[ "$status" == running ]]; then
            trap 'if [[ $? != 0 ]]; then docker start "$alloy" >/dev/null 2>&1 || true; fi' EXIT
            docker stop -t 30 "$alloy" >/dev/null
        fi
        # Retrying after a partial copy reuses the complete state in the old container.
        sudo docker cp -a "$alloy:/data-alloy/." "$storage"
    fi
fi

"${compose[@]}" up -d
