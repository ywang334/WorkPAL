#!/bin/sh
set -eu
root=${1:-"$HOME/WorkPAL"}
base=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
test -x "$root/runtime/python/bin/python3" || { echo "请传入已安装的 WorkPAL 目录"; exit 1; }
exec "$root/runtime/python/bin/python3" -I -B "$base/install.py" "$root" "${2:-install}"
