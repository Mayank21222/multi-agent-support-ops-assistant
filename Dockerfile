FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY data ./data

# Editable install keeps ``PROJECT_ROOT`` at /app so data/ and var/ resolve
# exactly as they do on the host.
RUN pip install --no-cache-dir -e .

RUN mkdir -p /app/var /app/reports

EXPOSE 8000

CMD ["uvicorn", "support_ops.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
