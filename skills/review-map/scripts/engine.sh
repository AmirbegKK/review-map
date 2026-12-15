#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@638643be62678669386aa1fc7396b761c371b649
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
