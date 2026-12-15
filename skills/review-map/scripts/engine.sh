#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@2fa01b954fba0b3d287655fbd277780988bc5685
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
