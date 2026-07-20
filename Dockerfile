FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
COPY evals ./evals

RUN python -m pip install --no-cache-dir .

ENTRYPOINT ["python", "-m", "trusted_researcher.acquisition.bakeoff"]
CMD ["--help"]
