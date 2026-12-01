#!/usr/bin/env bash
# Run backend/tests with line coverage, without touching the real database.
#
# Never run backend/tests under pytest: pytest skips each file's setup(), so the
# tests hit the real DATABASE_URL and TRUNCATE it. This runs every file the way
# it is meant to be run (python backend/tests/test_x.py) under `coverage run`,
# and, as a second guard, points DATABASE_URL at a fresh sandbox database that
# is created here and dropped afterwards. Claude and Langfuse keys are blanked so
# nothing is spent or traced.
#
# Usage: scripts/test_coverage_safe.sh [threshold]   (default 70)
set -uo pipefail
cd "$(dirname "$0")/.."
ROOT=$PWD
PY=$ROOT/.venv/bin/python
THRESHOLD=${1:-70}
shift $(( $# > 0 ? 1 : 0 ))
SANDBOX=docling_svd_sandbox
OUT=$ROOT/.svd/functional
mkdir -p "$OUT"
# With test names after the threshold (e.g. `70 test_neo4j`), only those files
# are rerun; the other files' logs and coverage from the last full run are kept.
if [ $# -gt 0 ]; then
  FILES=(); for n in "$@"; do FILES+=("backend/tests/${n%.py}.py"); done
  APPEND=--append
else
  FILES=(backend/tests/test_*.py); APPEND=
  rm -f "$OUT"/.coverage* "$OUT"/*.log
fi

REAL_URL=$(grep -E '^(export )?DATABASE_URL=' .env | tail -1 | sed -E 's/^(export )?DATABASE_URL=//; s/^["'\'']//; s/["'\'']$//')
[ -n "$REAL_URL" ] || { echo "DATABASE_URL not found in .env"; exit 2; }
REAL_DB=${REAL_URL##*/}; REAL_DB=${REAL_DB%%\?*}
[ "$REAL_DB" != "$SANDBOX" ] || { echo "Refusing: sandbox name equals the real database"; exit 2; }
SANDBOX_URL="${REAL_URL%/*}/$SANDBOX"

sandbox() {  # sandbox create|drop
  "$PY" - "$REAL_URL" "$SANDBOX" "$1" <<'EOF'
import sys, psycopg
url, name, action = sys.argv[1:]
with psycopg.connect(url.rsplit("/", 1)[0] + "/postgres", autocommit=True) as c:
    c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    if action == "create":
        c.execute(f'CREATE DATABASE "{name}"')
EOF
}
sandbox create || { echo "Could not create the sandbox database"; exit 2; }
trap 'sandbox drop' EXIT
# The knowledge-graph, Neo4j, evidence and Fit-Gap tests read the corpus. With
# SVD_SANDBOX_DATA=1 the sandbox gets a copy of it: pg_dump only reads the real
# database, and the restore goes into the sandbox.
if [ "${SVD_SANDBOX_DATA:-0}" = 1 ]; then
  echo "Copying the real database into $SANDBOX (read-only on the real one)..."
  pg_dump -Fc "$REAL_URL" | pg_restore --no-owner -d "$SANDBOX_URL" \
    || { echo "Could not copy the corpus into the sandbox"; exit 2; }
fi

export DATABASE_URL=$SANDBOX_URL
export ANTHROPIC_API_KEY="" OPENAI_API_KEY="" COHERE_API_KEY=""
export LANGFUSE_SECRET_KEY="" LANGFUSE_PUBLIC_KEY="" LANGFUSE_BASE_URL=""
export COVERAGE_FILE=$OUT/.coverage PYTHONPATH=$ROOT

pass=0; fail=0; failed=()
for f in "${FILES[@]}"; do
  name=$(basename "$f" .py)
  start=$SECONDS
  if "$PY" -m coverage run -p --source=backend --omit='backend/tests/*' "$f" >"$OUT/$name.log" 2>&1; then
    pass=$((pass+1)); status=PASS
  else
    fail=$((fail+1)); failed+=("$name"); status=FAIL
  fi
  printf '%-28s %s  (%ss)\n' "$name" "$status" $((SECONDS-start))
done

"$PY" -m coverage combine -q $APPEND "$OUT" >/dev/null
"$PY" -m coverage report --skip-empty >"$OUT/coverage.txt"
"$PY" -m coverage json -q -o "$OUT/coverage.json"
total=$("$PY" -c "import json;print(round(json.load(open('$OUT/coverage.json'))['totals']['percent_covered'],1))")

echo
echo "Test files: $pass passed, $fail failed${failed:+ (${failed[*]})}"
echo "Line coverage: $total% (gate $THRESHOLD%)  -- details in .svd/functional/coverage.txt"
"$PY" -c "import sys;sys.exit(0 if $total >= $THRESHOLD and $fail == 0 else 1)"
