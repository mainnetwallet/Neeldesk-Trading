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

# pytest's "short test summary info": FAILED/ERROR lines carry test id + reason.
# GitHub shows at most 10 annotations per step, so cap the per-line output.
if grep -qE '^(FAILED|ERROR) ' "$log"; then
  grep -E '^(FAILED|ERROR) ' "$log" | head -10 | while IFS= read -r line; do emit "$line"; done
  exit 0
fi

# Anything else (a failing CLI step, collection error, timeout): ONE multi-line
# annotation holding the end of the log, where the actual error is.
body="$(tail -n 30 "$log")"
body="${body//'%'/'%25'}"; body="${body//$'\r'/}"; body="${body//$'\n'/'%0A'}"
[ "${#body}" -gt 3000 ] && body="${body: -3000}"
echo "::error title=step failed (last lines of stderr)::${body}"
exit 0
