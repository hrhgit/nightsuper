#!/bin/sh
set -eu
mode=${1:?generator or evaluator}
shift
root=$PWD/tests/hpd-eval
case "${HPD_SET:-original}" in
    original) suite=$root; default_state=$PWD/data/hpd-eval ;;
    fresh) suite=$root/fresh; default_state=$PWD/data/hpd-4c ;;
    *) printf '%s\n' 'Use HPD_SET=original or HPD_SET=fresh.' >&2; exit 2 ;;
esac
state=${HPD_STATE:-$default_state}
mkdir -p "$state"
state=$(cd "$state" && pwd)
if [ "$mode" = generate ]; then
    input="$state/generator-input.jsonl"
else
    input="$suite/messages.jsonl"
fi
test -s "$input"
docker compose run --rm -T --no-deps -e "HPD_BUDGET_USD=${HPD_BUDGET_USD:-0.98}" \
    -v "$root/drive.py:/eval/drive.py:ro" -v "$input:/eval/input.jsonl:ro" \
    -v "$suite/splits.jsonl:/eval/splits.jsonl:ro" -v "$state:/results" \
    agent python /eval/drive.py "$mode" "$@"
