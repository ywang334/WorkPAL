#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
ruff check .
./runtime/python/bin/python3 -m pytest -q
./runtime/python/bin/python3 scripts/export_contracts.py
npm run generate --prefix apps/dashboard
npm run build --prefix apps/dashboard
