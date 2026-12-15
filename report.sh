#!/usr/bin/env bash
# Daily proof report: runs the tally, then prints the tables for the plant team.
#   ./report.sh                      today, all lines
#   ./report.sh 2026-12-16           one day
#   ./report.sh 2026-12-16 LMM2      one day, one line
#   ./report.sh 2026-12-14 2026-12-16 LMM2   a range (from to [line])
set -euo pipefail
cd "$(dirname "$0")"

FROM="${1:-$(date +%F)}"
TO="$FROM"
LINE=""
if [[ "${2:-}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then TO="$2"; LINE="${3:-}"; else LINE="${2:-}"; fi

ARGS=(tally --from "$FROM" --to "$TO")
[ -n "$LINE" ] && ARGS+=(--line "$LINE")
python3 file_audit.py "${ARGS[@]}"

for f in audit-logs/*/tally_*_"${FROM}"_"${TO}".csv; do
  [ -e "$f" ] || continue
  name=$(basename "$f")
  [ -n "$LINE" ] && [[ "$name" != "tally_${LINE}_"* ]] && continue
  echo
  echo "==================== $name"
  echo "-- count per result"
  awk -F, 'NR>1{print $11}' "$f" | sort | uniq -c

  echo
  echo "-- went to MES-Archive WITHOUT being copied (not our miss: someone else moved it)"
  awk -F, 'NR>1 && $11=="NOT_COPIED_MOVED_TO_ARCHIVE" {print $2, ($4==""?"-":substr($4,12)), substr($7,12), ($9==""?"-":$9"s"), ($10==""?"-":$10)}' "$f" \
    | (echo "FILE IN_SOURCE IN_ARCHIVE GAP SMT_ARCHIVED"; cat) | column -t

  echo
  echo "-- copied by us, but moved to MES-Archive by someone else"
  awk -F, 'NR>1 && $11=="COPIED" && $7!="" && $10=="no" {print $2, ($4==""?"-":substr($4,12)), substr($5,12), substr($7,12), ($9==""?"-":$9"s")}' "$f" \
    | (echo "FILE IN_SOURCE IN_DEST1 IN_ARCHIVE GAP"; cat) | column -t

  echo
  echo "-- other problems (partly copied / only in source)"
  awk -F, 'NR>1 && ($11=="PARTLY_COPIED" || $11=="NOT_COPIED_YET") {print $2, $11, ($4==""?"-":substr($4,12))}' "$f" \
    | (echo "FILE RESULT IN_SOURCE"; cat) | column -t
done
