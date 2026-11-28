#!/bin/sh
set -eu
mode=${1:?generator or evaluator}
shift
root=$PWD/tests/hpd-eval
state=$PWD/data/hpd-eval
mkdir -p "$state"
if [ "$mode" = generate ]; then
    input="$state/generator-input.jsonl"
else
    input="$root/messages.jsonl"
fi
test -s "$input"
docker compose run --rm -T --no-deps \
    -v "$root/drive.py:/eval/drive.py:ro" -v "$input:/eval/input.jsonl:ro" \
    -v "$root/splits.jsonl:/eval/splits.jsonl:ro" -v "$state:/results" \
    agent python /eval/drive.py "$mode" "$@"
