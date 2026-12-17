#!/usr/bin/env bash
#
# Make the zcash binaries downloaded into ./src executable on the test runners.
#
# The `zallet` launcher execs a sibling backend binary (`zallet-zebra`), so it is
# made executable too when present.
#
# Inputs (environment):
#   FILE_EXT  executable suffix, e.g. ".exe" (optional, default empty)
#   BINARIES  space-separated binaries this run downloaded (optional, default
#             "zebrad zainod zallet")

set -euo pipefail

ext="${FILE_EXT:-}"
binaries="${BINARIES:-zebrad zainod zallet}"

for bin in $binaries; do
    chmod +x "./src/$bin$ext"
done
if [ -f "./src/zallet-zebra$ext" ]; then
    chmod +x "./src/zallet-zebra$ext"
fi
