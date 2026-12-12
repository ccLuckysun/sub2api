#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")"
exec python3 -B -E -s lab.py "$@"
