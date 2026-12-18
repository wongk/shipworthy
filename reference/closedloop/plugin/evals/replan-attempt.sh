#!/bin/sh
# One full proof attempt for one issue: planner (answers in the brief) -> critic ->
# score the draft -> planner revises against the findings -> critic again -> score.
# Usage: replan-attempt.sh <issue number> <attempt label>
set -u
i=$1; label=$2
cd "$(dirname "$0")/.." || exit 1
rp="python3 evals/replan-proof.py"
$rp run --issue "ISS-$i" --role planner --answers "$HOME/.cache/delivery/proof/iss-$i.answers.md"
$rp run --issue "ISS-$i" --role plan-critic
$rp score --issue "ISS-$i" --label "$label-draft" > /dev/null
$rp run --issue "ISS-$i" --role revise
$rp run --issue "ISS-$i" --role plan-critic
$rp score --issue "ISS-$i" --label "$label-revised" > /dev/null
echo DONE
