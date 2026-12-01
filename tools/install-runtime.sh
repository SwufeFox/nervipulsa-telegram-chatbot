#!/usr/bin/env bash
set -euo pipefail

usage() {
    printf '%s\n' 'Run bash tools/install-runtime.sh [--dev] VENV' \
        'Set PYTHON to choose a Python 3.11 or newer executable (default python3).' \
        'Use --dev for an editable app install with development dependencies.'
}

dev=false
case "${1:-}" in
    --dev) dev=true; shift ;;
    -h|--help) usage; exit 0 ;;
esac
if [[ "${1:-}" == -- ]]; then
    shift
fi
if [[ $# -ne 1 || -z $1 ]]; then
    usage >&2
    exit 2
fi

project_root=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
venv_path=$1
if [[ $venv_path != /* ]]; then
    venv_path=$PWD/$venv_path
fi
bootstrap_python=${PYTHON:-python3}
"$bootstrap_python" -I - <<'PY'
import sys

if sys.version_info < (3, 11):
    raise SystemExit("Python 3.11 or newer is required.")
PY

"$bootstrap_python" -I -m venv "$venv_path"
venv_python=$venv_path/bin/python
if "$dev"; then
    "$venv_python" -I -m pip install --editable "$project_root/.[dev]"
else
    "$venv_python" -I -m pip install "$project_root/"
fi

"$venv_python" -I - <<'PY'
from inspect import iscoroutinefunction

from nervipulsa.runtime import Runtime

if not iscoroutinefunction(getattr(Runtime, "compact_context", None)):
    raise SystemExit("The installed Nervipulsa Core does not expose async Runtime.compact_context().")
PY

printf 'Installed the Telegram bot and its pinned runtime in %s\n' "$venv_path"
