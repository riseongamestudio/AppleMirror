#!/usr/bin/env python3
"""Create deterministic UPM archives from independently inspected Apple products."""
import sys
sys.dont_write_bytecode = True
from native_support import cli

if __name__ == '__main__':
    raise SystemExit(cli(['pack', *sys.argv[1:]]))
