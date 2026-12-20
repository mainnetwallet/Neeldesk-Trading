#!/usr/bin/env bash
# Turn the failures in a pytest log into GitHub Actions annotations, so the reason
# a CI run failed is visible on the run summary page (and through the API) without
# opening the raw log.  Usage: annotate_pytest_failures.sh pytest.log
set -u
log="${1:-pytest.log}"
[ -f "$log" ] || { echo "::warning::no $log to annotate"; exit 0; }

emit() {  # escape per the workflow-command spec, then print
  local msg="$1"
  msg="${msg//'%'/'%25'}"; msg="${msg//$'\r'/'%0D'}"; msg="${msg//$'\n'/'%0A'}"
  echo "::error title=pytest::${msg:0:900}"
}

# The "short test summary info" block: FAILED/ERROR lines carry test id + reason.
grep -E '^(FAILED|ERROR) ' "$log" | head -25 | while IFS= read -r line; do emit "$line"; done

# Fallback for crashes before the summary (collection/import errors, timeouts).
if ! grep -qE '^(FAILED|ERROR) ' "$log"; then
  tail -n 25 "$log" | while IFS= read -r line; do emit "$line"; done
fi
exit 0
