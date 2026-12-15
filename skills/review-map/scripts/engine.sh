#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@91276a4671f96f50f188a139c9a282964d3a94d0
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
