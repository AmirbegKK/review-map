#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@2f25008d758a0e2a5161f0095fa5865c367fa7c5
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
