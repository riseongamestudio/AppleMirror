#!/bin/bash
# Read-only inspection, including every member of static/fat archives.
set -euo pipefail
if [ "$#" -ne 1 ]; then echo 'usage: bash inspect-native.sh SRC' >&2; exit 2; fi
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec python3 -B "$HERE/native_support.py" inspect "$1"
