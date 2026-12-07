PY ?= .venv/bin/python

.PHONY: install test eval eval-ollama eval-gemini demo demo-gemini api ui ui-embedded docker-up docker-down

install:
	python3 -m venv .venv
	$(PY) -m pip install -U pip
	$(PY) -m pip install -e ".[dev]"

test:
	$(PY) -m pytest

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

ui:
	API_BASE_URL=http://localhost:8000 $(PY) -m streamlit run src/support_ops/ui/streamlit_app.py

ui-embedded:
	SUPPORT_OPS_MODE=embedded $(PY) -m streamlit run src/support_ops/ui/streamlit_app.py

docker-up:
	docker compose up --build

docker-down:
	docker compose down
