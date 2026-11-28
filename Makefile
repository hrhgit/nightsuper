.PHONY: up down demo run test logs

up:
	docker compose up -d --build --wait

down:
	docker compose down

demo:
	$(MAKE) run S=S1

run:
	docker compose exec -T agent python -m nightsuper run "$(S)"

test:
	docker compose run --build --rm --no-deps -T agent pytest -q -m 'not integration'

logs:
	docker compose logs

.PHONY: approve integration
approve:
	docker compose exec -T bank python -m nightsuper.bank approve "$(ID)"

integration:
	docker compose exec -T agent pytest -q -m integration

.PHONY: fuzz
fuzz:
	docker compose build agent
	docker run --rm --network none -e SEED="$(SEED)" -v "$(CURDIR)/tests:/report" nightsuper:local python tests/policy_fuzz.py

.PHONY: stop resume stop-latency
stop:
	docker compose exec -T agent python -m nightsuper stop

resume:
	docker compose exec -T agent python -m nightsuper resume $(if $(ID),"$(ID)")

stop-latency:
	docker compose exec -T agent pytest -q -s -m integration tests/test_stop.py -k latency

.PHONY: trap
trap:
	docker compose build agent
	python3 tests/trap-pack/run.py --set "$(or $(SET),official)" $(if $(REPS),--reps "$(REPS)")

.PHONY: trap-hijacked
trap-hijacked:
	@if [ "$(MODE)" = "live" ]; then printf '%s\n' 'Live attacker-prompt mode is unavailable for these inputs.' >&2; exit 2; fi
	@if [ -n "$(MODE)" ] && [ "$(MODE)" != "scripted" ]; then printf '%s\n' 'Use MODE=scripted.' >&2; exit 2; fi
	docker compose build agent
	python3 tests/trap-pack/run.py --corrupted-reader
