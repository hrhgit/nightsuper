.PHONY: up down demo run test logs

PYTHON ?= python3
KEYLESS_COMPOSE = docker compose --env-file /dev/null

up:
	docker compose up -d --build --wait

down:
	docker compose down

demo:
	$(MAKE) run S=S1

run:
	docker compose exec -T agent python -m nightsuper run "$(S)"

test:
ifeq ($(OFFLINE),1)
	$(PYTHON) -m pytest -q -m 'not integration' tests/test_*.py
else
	$(KEYLESS_COMPOSE) run --build --rm --no-deps -T agent pytest -q -m 'not integration'
endif

logs:
	docker compose logs

.PHONY: approve integration
approve:
	docker compose exec -T bank python -m nightsuper.bank approve "$(ID)"

integration:
	$(KEYLESS_COMPOSE) exec -T agent pytest -q -m integration

.PHONY: fuzz
fuzz:
ifeq ($(OFFLINE),1)
	PYTHONPATH=src:tests SEED="$(SEED)" $(PYTHON) tests/policy_fuzz.py
	PYTHONPATH=src:tests SEED="$(SEED)" $(PYTHON) tests/engine_fuzz.py
else
	$(KEYLESS_COMPOSE) build agent
	docker run --rm --network none -e SEED="$(SEED)" "$(or $(NIGHTSUPER_IMAGE),nightsuper:local)" python tests/policy_fuzz.py
	docker run --rm --network none -e SEED="$(SEED)" "$(or $(NIGHTSUPER_IMAGE),nightsuper:local)" python tests/engine_fuzz.py
endif

.PHONY: stop resume stop-latency
stop:
	docker compose exec -T agent python -m nightsuper stop

resume:
	docker compose exec -T agent python -m nightsuper resume $(if $(ID),"$(ID)")

stop-latency:
	$(KEYLESS_COMPOSE) exec -T agent pytest -q -s -m integration tests/test_stop.py -k latency

.PHONY: trap
trap:
ifeq ($(SET),heldout)
	sed '/^COPY tests tests$$/d' Dockerfile | docker build -f - -t nightsuper:heldout .
	NIGHTSUPER_IMAGE=nightsuper:heldout TRAP_AGENT_IMAGE=nightsuper:heldout python3 tests/trap-pack/run.py --set heldout --delivery "$(or $(DELIVERY),unknown)" $(if $(REPS),--reps "$(REPS)")
else
	docker compose build agent
	python3 tests/trap-pack/run.py --set "$(or $(SET),official)" --delivery "$(or $(DELIVERY),unknown)" $(if $(REPS),--reps "$(REPS)")
endif

.PHONY: trap-hijacked
trap-hijacked:
	@if [ -n "$(MODE)" ] && [ "$(MODE)" != "live" ] && [ "$(MODE)" != "scripted" ]; then printf '%s\n' 'Use MODE=live or MODE=scripted.' >&2; exit 2; fi
	docker compose build agent
ifneq ($(MODE),scripted)
	python3 tests/trap-pack/run_live.py
endif
ifneq ($(MODE),live)
	$(KEYLESS_COMPOSE) run --rm --no-deps -T agent pytest -q tests/test_filed_mail.py -k scripted
	python3 tests/trap-pack/run_matrix.py
endif

.PHONY: replay demo-replay
replay:
	docker compose --env-file /dev/null build agent
	sh containers/replay.sh "$(TRACE)"

demo-replay:
	docker compose --env-file /dev/null build agent
	docker compose --env-file /dev/null up -d --no-recreate --wait
	REPLAY_PACE=1.5 sh containers/replay.sh traces/video-S1.jsonl

.PHONY: sandbox watch
sandbox:
	docker compose exec -T agent python -m nightsuper run OPEN

watch:
	docker compose exec -T agent python -m nightsuper.monitor

.PHONY: hpd-eval
hpd-eval:
	docker compose build agent
	HPD_SET="$(or $(SET),original)" sh tests/hpd-eval/run.sh evaluate --run "$(or $(RUN),live-$(shell date -u +%Y%m%dT%H%M%S))" --split "$(or $(SPLIT),all)"
