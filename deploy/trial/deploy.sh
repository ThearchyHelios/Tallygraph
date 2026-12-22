#!/bin/sh
set -eu
exec python3 -I -S "$(dirname "$0")/trial.py" "$@"
