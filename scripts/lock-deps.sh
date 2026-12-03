#!/bin/sh
# Regenerate requirements.lock (exact versions + hashes) from requirements.txt.
#
# Runs uv inside the same base image as the Dockerfile. The resolution is
# universal (CPython >= 3.11, every platform, with markers) because the image
# is built for linux/amd64 and linux/arm64 and the test suite runs on Linux too.
#   sh scripts/lock-deps.sh            # keep existing pins, add/remove what changed
#   sh scripts/lock-deps.sh --upgrade  # bump everything to the newest allowed
set -eu
cd "$(dirname "$0")/.."
docker run --rm -v "$PWD:/w" -w /w python:3.11-slim sh -c "
  pip install -q --root-user-action=ignore uv &&
  uv pip compile requirements.txt \
    --universal --python-version 3.11 \
    --generate-hashes --no-header -q -o requirements.lock $*"
echo "requirements.lock updated"
