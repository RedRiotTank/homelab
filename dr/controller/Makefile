.PHONY: test run build up down logs

test:
	python3 -m unittest discover -s tests -t . -v

run:
	python3 app.py

build:
	docker compose build

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f --tail=200
