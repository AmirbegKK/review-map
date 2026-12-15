#!/bin/sh
# Run as a client-managed background task. Some clients only deliver stdout on exit.
set -eu
dir=${1:?Expected a fresh private directory containing map.json}
shift
output="$dir/review.out"
if [ ! -f "$dir/map.json" ]; then
    echo "Missing $dir/map.json" >&2
    exit 1
fi

if [ "${1:-}" = "--url" ]; then
    # show flushes the URL before waiting for feedback. Wait only for startup.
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

umask 077
set -C
exec 3> "$output"
trap 'touch "$dir/stopped"' EXIT
engine=git+https://github.com/AmirbegKK/review-map.git@5e460932795e6707ce58b783a911cbd479db31b8
uvx --no-config --python 3.12 --from "$engine" review-map show --map "$dir/map.json" "$@" >&3
# Keep a full copy for clients that truncate long tool results.
tail -n +2 "$output"
