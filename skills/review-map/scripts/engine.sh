#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@f916db4124c349daf3d8e6bcdd88f25235e7e92d
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
