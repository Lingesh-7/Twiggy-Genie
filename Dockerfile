FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY twiggy ./twiggy
COPY alembic ./alembic
COPY alembic.ini pyproject.toml ./
COPY restaurants.json dishes.json intents.json ./

RUN useradd --create-home appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.getenv('PORT','8000')}/health\", timeout=3)"
CMD ["sh", "-c", "uvicorn twiggy.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
