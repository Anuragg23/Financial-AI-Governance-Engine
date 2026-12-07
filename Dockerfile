# Aegis: one image runs the gateway + console. Agent workers use the same image
# with a different start command (see render.yaml / docker-compose).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Run as a non-root user. The app writes nothing to disk in prod (Postgres holds
# all state), so the image needs no writable volume.
RUN useradd --create-home --uid 10001 aegis
USER aegis

EXPOSE 8000

# $PORT is provided by most platforms (Render, Railway, Fly). Falls back to 8000
# for a plain `docker run`.
CMD ["sh", "-c", "python -m uvicorn main:app --app-dir backend --host 0.0.0.0 --port ${PORT:-8000}"]
