FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY pyproject.toml ./
RUN pip install --no-cache-dir \
    prompt_toolkit==3.0.52 \
    rich==15.0.0 \
    tzdata==2025.3

COPY README.md SUBMISSION.md example_replay.json example_msft.json example_stress.json ./
COPY src/ ./src/
COPY tests/ ./tests/

RUN useradd --create-home --shell /bin/bash appuser && chown -R appuser:appuser /app
USER appuser

CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]
