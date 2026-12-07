PY ?= .venv/bin/python
NPM ?= npm

.PHONY: install install-web test lint eval eval-ollama eval-gemini demo demo-gemini api web web-build docker-up docker-down

install:
	python3 -m venv .venv
	$(PY) -m pip install -U pip
	$(PY) -m pip install -e ".[dev]"

install-web:
	$(NPM) --prefix frontend install

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .

eval:
	$(PY) -m support_ops.evaluation.runner --provider rulebased

eval-ollama:
	$(PY) -m support_ops.evaluation.runner --provider ollama

eval-gemini:
	$(PY) -m support_ops.evaluation.runner --provider gemini

demo:
	$(PY) -m support_ops.demo

demo-gemini:
	$(PY) -m support_ops.demo --provider gemini

api:
	$(PY) -m uvicorn support_ops.api.app:create_app --factory --reload --port 8000

# Vite dev server on http://localhost:5173, proxying /api to the service above.
web:
	$(NPM) --prefix frontend run dev

web-build:
	$(NPM) --prefix frontend run build

docker-up:
	docker compose up --build

docker-down:
	docker compose down
