#!/bin/sh
# Use the same snapshot format for preparation, validation and viewing.
set -eu
engine=git+https://github.com/AmirbegKK/review-map.git@838cc6384f17ad92677b0caaa277ad4cd7f90e60
exec uvx --no-config --python 3.12 --from "$engine" review-map "$@"
