FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app
RUN addgroup --system app && adduser --system --ingroup app app
RUN pip install --no-cache-dir uv

COPY backend/pyproject.toml backend/uv.lock ./
COPY backend/app ./app
RUN uv sync --frozen --no-dev --no-editable

COPY backend/alembic ./alembic
COPY backend/alembic.ini ./alembic.ini
COPY backend/config.yaml ./config.yaml
COPY backend/config ./config
RUN mkdir -p /app/data/uploads && chown -R app:app /app/data

USER app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
