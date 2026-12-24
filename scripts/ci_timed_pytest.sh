#!/usr/bin/env bash
# CI only: run pytest with the given arguments, timed against the speed budget (working
# contract: warn at WARN_MS, fail at FAIL_MS, per job). pytest's own exit code comes first.
# Fails on any skipped test, and writes the passed count to $GITHUB_OUTPUT as `passed` so the
# suite-complete job can check that the jobs together ran the whole suite.
set -uo pipefail
: "${FAIL_MS:?}" "${WARN_MS:?}"

start_ns=$(date +%s%N)
pytest -q -rs --durations=5 "$@" | tee pytest-output.txt
status=${PIPESTATUS[0]}
elapsed_ms=$(( ($(date +%s%N) - start_ns) / 1000000 ))
elapsed="$((elapsed_ms / 1000)).$(printf '%03d' $((elapsed_ms % 1000)))"
fail_s=$((FAIL_MS / 1000)); warn_s=$((WARN_MS / 1000))
slowest=$(grep -E '^[0-9.]+s (call|setup|teardown) ' pytest-output.txt | head -3 \
  | awk '{print $3 " (" $1 ")"}' | paste -sd ';' - | sed 's/;/; /g' || true)
summary=$(tail -1 pytest-output.txt)
passed=$(grep -oE '[0-9]+ passed' <<<"$summary" | grep -oE '[0-9]+' || echo 0)
echo "pytest took ${elapsed} s (fail at ${fail_s} s, refactor trigger at ${warn_s} s); ${passed} passed"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  echo "passed=${passed}" >> "$GITHUB_OUTPUT"
fi
if [ "$status" -ne 0 ]; then exit "$status"; fi
if grep -qE '[0-9]+ skipped' <<<"$summary"; then
  echo "::error::tests were skipped in CI: ${summary}"
  exit 1
fi
if [ "$elapsed_ms" -gt "$FAIL_MS" ]; then
  echo "::error::pytest took ${elapsed} s, over the ${fail_s} s budget. Slowest: ${slowest}"
  exit 1
elif [ "$elapsed_ms" -gt "$WARN_MS" ]; then
  echo "::warning::pytest took ${elapsed} s, over the ${warn_s} s refactor trigger. Slowest: ${slowest}"
fi
