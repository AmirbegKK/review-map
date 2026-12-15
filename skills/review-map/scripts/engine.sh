#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@47f69b8360c0b1df7ff3808ab6c631a46d6dd011
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
