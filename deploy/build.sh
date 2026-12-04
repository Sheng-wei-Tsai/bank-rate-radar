#!/usr/bin/env bash
# Build the Lambda zip contents into build/lambda (no Docker needed).
# Linux arm64 wheels are fetched for Python 3.13, matching the Lambda runtime.
set -euo pipefail
cd "$(dirname "$0")/.."

rm -rf build
mkdir -p build/lambda
uv export --frozen --no-dev --extra lambda --no-emit-project --no-hashes --quiet -o build/requirements.txt
uv pip install --quiet --requirement build/requirements.txt --target build/lambda \
  --python-platform aarch64-manylinux_2_28 --python-version 3.13 --only-binary :all:
cp -R src/bank_rate_radar build/lambda/
find build/lambda -name __pycache__ -prune -exec rm -rf {} +
echo "built build/lambda ($(du -sh build/lambda | cut -f1))"
