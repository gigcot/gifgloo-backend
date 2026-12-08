#!/usr/bin/env bash
# Run on Ubuntu as root, before replacing the app. Retire the legacy timer after Compose converges.
set -euo pipefail
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)

die() { printf '%s\n' "$*" >&2; exit 1; }

ensure_started() {
    local unit=$1
    if ! systemctl is-enabled --quiet "$unit"; then systemctl enable "$unit"; fi
    if ! systemctl is-active --quiet "$unit"; then systemctl start "$unit"; fi
}

stage_file() {
    local input=$1 dest=$2 marker=${3:-} tmp
    [[ ! -L "$dest" && ( ! -e "$dest" || -f "$dest" ) ]] || die "Unexpected target: $dest"
    if [[ -f "$dest" ]] && cmp -s -- "$input" "$dest" && [[ $(stat -c '%u:%g:%a' "$dest") == 0:0:644 ]]; then
        return
    fi
    if [[ -n "$marker" ]]; then touch "$pending/$marker"; fi
    tmp=$(mktemp -- "${dest%/*}/.gifgloo-install-XXXXXX")
    if install -o root -g root -m 0644 -- "$input" "$tmp" && mv -fT -- "$tmp" "$dest"; then
        return
    fi
    rm -f -- "$tmp"
    return 1
}

has_retention_flags() {
    python3 -c '
import json, sys
value = json.load(sys.stdin)
args = value["services"]["prometheus"]["command"] if isinstance(value, dict) else value
if not isinstance(args, list):
    sys.exit("Expected a Prometheus argument list")
for flag, value in (("time","7d"), ("size","1GB")):
    prefix = "--storage.tsdb.retention." + flag
    if [arg for arg in args if arg == prefix or arg.startswith(prefix + "=")] != [prefix + "=" + value]:
        sys.exit("Prometheus retention not yet active; keeping legacy timer")
'
}

retire_prom_timer() {
    local timer=gifgloo-prom-retention.timer project_root container
    if ! systemctl is-enabled --quiet "$timer" && ! systemctl is-active --quiet "$timer"; then return; fi
    project_root=$(cd -- "$src/../.." && pwd -P)
    local -a prom=(docker compose --env-file "$project_root/.env" -p monitoring
                   -f "$project_root/monitoring/docker-compose.yml")
    "${prom[@]}" config --format json prometheus | has_retention_flags
    container=$("${prom[@]}" ps -q prometheus)
    [[ -n "$container" ]] || die "Prometheus is not running; keeping legacy timer"
    docker inspect -f '{{if .State.Running}}{{json .Config.Cmd}}{{end}}' "$container" | has_retention_flags
    systemctl disable --now "$timer"
}

install_policy() {
    local diagnostics=/opt/gifgloo-host-diagnostics images=/usr/local/libexec/gifgloo-retention
    local systemd=/etc/systemd/system pending=/var/lib/gifgloo-retention/install-pending
    local observer=gifgloo-image-observer.service file dir unit
    local -a timers=(gifgloo-host-diagnostics.timer gifgloo-image-retention.timer)
    local -a units=("$observer" gifgloo-host-diagnostics.service gifgloo-image-retention.service "${timers[@]}")
    local -a python_files=(diagnostics/{collect,r2,fastapi_file}.py images/{observe-backend-images,retain-backend-images}.py
                           host/{ubuntu-logs,docker-defaults}.py)
    (
        cd "$src"
        python3 -c 'from pathlib import Path; import sys
for name in sys.argv[1:]: compile(Path(name).read_bytes(), name, "exec")' "${python_files[@]}"
        for unit in "${units[@]}"; do [[ -s "systemd/$unit" ]] || die "Missing unit: $unit"; done
    )
    python3 -B "$src/host/ubuntu-logs.py" --apply
    python3 -B "$src/host/docker-defaults.py"
    ensure_started docker.service
    for dir in "$diagnostics" "$images" "$pending"; do
        [[ ! -L "$dir" ]] || die "Expected a regular installation directory: $dir"
        if [[ ! -d "$dir" ]]; then install -d -m 0700 -- "$dir"; fi
        chown root:root -- "$dir"
        chmod go-w -- "$dir"
    done
    for file in collect.py r2.py fastapi_file.py; do
        stage_file "$src/diagnostics/$file" "$diagnostics/$file"
    done
    for file in observe-backend-images.py retain-backend-images.py; do
        stage_file "$src/images/$file" "$images/$file" "$observer"
    done
    for unit in "${units[@]}"; do
        stage_file "$src/systemd/$unit" "$systemd/$unit" "unit-$unit"
    done
    if compgen -G "$pending/unit-*" > /dev/null; then
        systemctl daemon-reload
    fi
    if [[ -e "$pending/$observer" || -e "$pending/unit-$observer" ]]; then
        systemctl try-restart "$observer"
    fi
    for unit in "${timers[@]}"; do
        if [[ -e "$pending/unit-$unit" ]]; then systemctl try-restart "$unit"; fi
    done
    # The observer must be able to see the outgoing container before the deployment replaces it.
    for unit in "$observer" "${timers[@]}" logrotate.timer; do
        ensure_started "$unit"
        systemctl is-active --quiet "$unit"
    done
    for unit in "${units[@]}"; do rm -f -- "$pending/unit-$unit"; done
    rm -f -- "$pending/$observer"
}

main() {
    [[ $EUID == 0 ]] || die "Run this installer as root"
    mkdir -p /run/lock
    exec 9>/run/lock/gifgloo-host-retention.lock
    flock -x 9
    case "$#:${1:-}" in
        0:) install_policy ;;
        1:--retire-prom-timer) retire_prom_timer ;;
        *) die "Usage: $0 [--retire-prom-timer]" ;;
    esac
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then main "$@"; fi
