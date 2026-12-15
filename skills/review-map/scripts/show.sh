#!/bin/sh
# Run as a client-managed background task. Some clients only deliver stdout on exit.
set -eu
dir=${1:?Expected a fresh private directory}
shift
output="$dir/review.out"

if [ "${1:-}" = "--url" ]; then
    # Both viewer commands flush the URL before waiting for feedback.
    remaining=120
    while [ ! -f "$dir/stopped" ]; do
        if [ -s "$output" ] && IFS= read -r url < "$output"; then
            printf '%s\n' "$url"
            exit 0
        fi
        if [ "$remaining" -eq 0 ]; then
            echo "Still starting. Check the original background task." >&2
            exit 1
        fi
        remaining=$((remaining - 1))
        sleep 1
    done
    echo "Viewer stopped. Check the background task's result or error." >&2
    exit 1
fi

if [ "${1:-}" = "--resume" ]; then
    shift
    set -- resume "$@"
elif [ -f "$dir/map.json" ]; then
    set -- show --map "$dir/map.json" "$@"
else
    echo "Missing $dir/map.json" >&2
    exit 1
fi

umask 077
set -C
exec 3> "$output"
trap 'touch "$dir/stopped"' EXIT
sh "$(dirname "$0")/engine.sh" "$@" >&3
# Keep a full copy for clients that truncate long tool results.
tail -n +2 "$output"
