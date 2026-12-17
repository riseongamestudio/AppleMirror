#!/bin/bash
# Build only in a disposable Apple checkout; no Unity, provisioning or publication.
set -euo pipefail
if [ "$#" -ne 2 ]; then echo 'usage: bash native-build.sh SRC WORK' >&2; exit 2; fi
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec python3 -B "$HERE/native_support.py" build "$1" "$2"
