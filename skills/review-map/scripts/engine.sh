#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@3ab8d85a024a2fbfeba3de162788e7e5bf2f34fe
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
