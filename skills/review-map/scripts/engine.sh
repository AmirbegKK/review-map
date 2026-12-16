#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@5456dce95f8cc576dcdd361f210f6a4ddf96bc9d
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
