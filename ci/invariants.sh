#!/usr/bin/env bash
# One process per file, so a new file cannot patch pytest or the code under an
# existing one. No plugins, parent conftest or project settings; the console script
# and importlib mode keep repository files from shadowing modules.
set -euo pipefail
shopt -s globstar nullglob
export PYTEST_ADDOPTS= PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
unset PYTEST_PLUGINS PYTHONPATH PYTHONSTARTUP
files=(tests/invariants/**/test_*.py)
(( ${#files[@]} )) || { echo "no invariant tests found" >&2; exit 1; }
for file in "${files[@]}"; do
  uv run pytest -c /dev/null --rootdir=. --confcutdir=tests/invariants \
    --import-mode=importlib -o pythonpath="$PWD" "$file"
done
