#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@1613f9602763ac4ece51f999fbd4a9cfc7c77131
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
