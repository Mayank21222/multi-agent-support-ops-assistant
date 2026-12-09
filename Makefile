PY ?= .venv/bin/python
NPM ?= npm

.PHONY: install install-web test lint eval eval-ollama eval-gemini demo demo-gemini api web web-build docker-up docker-down up down

install:
	python3 -m venv .venv
	$(PY) -m pip install -U pip
	$(PY) -m pip install -e "./backend[dev]"

install-web:
	$(NPM) --prefix frontend install

test:
	$(PY) -m pytest backend

lint:
	$(PY) -m ruff check backend

eval:
	PYTHONPATH=backend $(PY) -m app.evaluation.runner --provider rulebased

eval-ollama:
	PYTHONPATH=backend $(PY) -m app.evaluation.runner --provider ollama

eval-gemini:
	PYTHONPATH=backend $(PY) -m app.evaluation.runner --provider gemini

demo:
	PYTHONPATH=backend $(PY) -m app.demo

demo-gemini:
	PYTHONPATH=backend $(PY) -m app.demo --provider gemini

api:
	cd backend && ../.venv/bin/python -m uvicorn app.main:create_app --factory --reload --port 8000

web:
	cd frontend && npm run dev

web-build:
	$(NPM) --prefix frontend run build

docker-up: up

docker-down: down

up:
	docker compose up --build

down:
	docker compose down