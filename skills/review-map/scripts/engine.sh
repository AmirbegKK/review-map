#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@10e65ab29ef4dc17d57896c9d9716af8d991e850
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
