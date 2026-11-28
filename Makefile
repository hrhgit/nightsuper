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
