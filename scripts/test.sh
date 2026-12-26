#!/bin/sh
# Unit tests and both integration suites, side by side. Needs Postgres (with pgvector) and Redis running.
cd "$(dirname "$0")/.." || exit 1
PY="${PYTHON:-python}"; T="$(mktemp -d)"
"$PY" -m pytest -q --ignore=tests/test_integration_gateway.py --ignore=tests/test_integration_control.py >"$T/unit" 2>&1 & A=$!
TEST_SLOT=1 "$PY" -m pytest -q tests/test_integration_gateway.py >"$T/gateway" 2>&1 & B=$!
TEST_SLOT=2 "$PY" -m pytest -q tests/test_integration_control.py >"$T/control" 2>&1 & C=$!
R=0; wait $A || R=1; wait $B || R=1; wait $C || R=1
for f in unit gateway control; do echo "== $f"; tail -n "${LINES_SHOWN:-40}" "$T/$f"; done
rm -r "$T"; exit $R
