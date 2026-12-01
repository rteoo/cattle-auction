#!/bin/sh
set -eu
exec flock -n -E 75 /data/.auction.lock python /app/main.py --output-dir /data "$@"
