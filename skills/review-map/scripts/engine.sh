#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@9006fd2c26ede0b2473ec98254874489531cabb8
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
