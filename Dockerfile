FROM python:3.14-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_PROJECT_ENVIRONMENT=/venv PATH=/venv/bin:$PATH
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
COPY intake ./intake

# deploy/update.sh builds this stage first; a failing test stops the deploy.
FROM base AS test
RUN uv sync --frozen
COPY tests ./tests
# test_station.py loads the Pi capture service from here.
COPY station ./station
RUN pytest -q

FROM base AS runtime
RUN useradd --uid 1000 --create-home intake && mkdir /data && chown intake /data
USER intake
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"
CMD ["uvicorn", "intake.main:app", "--host", "0.0.0.0", "--port", "8000"]
