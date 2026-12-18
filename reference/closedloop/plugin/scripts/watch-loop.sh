#!/bin/bash
# watch-loop.sh TASK_DIR UNIT: the orchestrator's detached PR watch. Waits on the PR; on `ready` it applies the
# waiting-to-queue label and keeps waiting (for a merge, a new review or an ejection); it stops, printing FINAL, on
# any verdict that needs the orchestrator (act, closed, stalled); the last verdict, whole, is units/<U>/watch-last.json. ISS-1 U5: a loop that stopped on `ready` left
# the PR unlabeled for an hour because nobody acted on the verdict.
cd "$(dirname "$0")/.." || exit 2
# A newly opened PR has no watch yet: start it (ISS-1 U3's loop stopped at once on "no watch state").
if [ ! -f "$1/units/$2/watch.json" ]; then
  echo "$(date +%T) $(python3 scripts/watch.py start --task-dir "$1" --unit "$2" | cut -c1-300)"
fi
while :; do
  out=$(python3 scripts/watch.py wait --task-dir "$1" --unit "$2" --ceiling 1500)
  echo "$(date +%T) $out" | cut -c1-400
  printf '%s\n' "$out" > "$1/units/$2/watch-last.json"  # whole: the log line is cut, and an act needs its items
  v=$(printf '%s' "$out" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("verdict","?"))' 2>/dev/null)
  if [ "$v" = ready ]; then
    python3 scripts/watch.py label --task-dir "$1" --unit "$2" | cut -c1-300
    continue
  fi
  if [ "$v" = closed ]; then
    # A merged PR's merge commit goes on the unit at once: the merged -> reconciled step reads it.
    mc=$(printf '%s' "$out" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("merge_commit") or "")' 2>/dev/null)
    [ -n "$mc" ] && python3 scripts/transition.py set-unit "$1" --unit "$2" --field merge_commit --value "$mc"
  fi
  [ "$v" != waiting ] && break
done
echo FINAL
