#!/bin/sh
set -eu
package=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec "$package/runtime/python/bin/python3" -I -B "$package/scripts/workpal_update.py" "$@"
