#!/bin/sh
set -eu
source_trace=${1:?Supply a trace with TRACE=…}
case "$source_trace" in /*) ;; *) source_trace="$PWD/$source_trace";; esac
test -f "$source_trace"
mkdir -p data/replays
REPLAY_OUTPUT=$(mktemp -d "$PWD/data/replays/run-XXXXXX")
REPLAY_INPUT=$source_trace
export REPLAY_OUTPUT REPLAY_INPUT
project=$(basename "$REPLAY_OUTPUT" | tr '[:upper:]' '[:lower:]')
compose() {
    docker compose --env-file /dev/null -p "ns-replay-$project" \
        -f docker-compose.yml -f containers/replay.yml "$@"
}
trap 'compose down -v >/dev/null 2>&1' EXIT
compose up -d --wait --no-build
compose exec -T agent python -m nightsuper replay /recording.jsonl
