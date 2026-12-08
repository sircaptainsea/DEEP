#!/bin/bash
# Runs cycle.py about once a minute for BUDGET seconds (default 235). PAPER only.
END=$(( $(date +%s) + ${BUDGET:-235} ))
while true; do
  python3 "$(dirname "$0")/cycle.py" 2>&1 | grep -E 'ACTIONS=|EQUITY|SELL|BUY|FINAL|error|DURATION=|skipped' || true
  now=$(date +%s)
  next=$(( (now / 60 + 1) * 60 + 2 ))
  [ $(( next + 20 )) -gt "$END" ] && break
  sleep $(( next - now ))
done
