#!/bin/sh
set -eu

mkdir -p "${DATA_ROOT:-/app/app/data}/uploads"
exec "$@"
