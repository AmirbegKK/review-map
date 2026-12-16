#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@6dcdaeea9546a8f20b1def05b38cff92291837df
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
