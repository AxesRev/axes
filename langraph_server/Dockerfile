ARG PY_VERSION=3.14
FROM python:${PY_VERSION}-slim-bookworm AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN addgroup --system app && adduser --system --ingroup app app

FROM base AS builder

COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /usr/local/bin/uv

# uv sync installs exactly what uv.lock pins into /opt/venv. No cache in the image layers.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1

WORKDIR /build

COPY langraph_server/pyproject.toml langraph_server/uv.lock langraph_server/README.md ./
# Only common's metadata here, so editing common's code keeps the cached dependency layer.
COPY common/pyproject.toml /common/pyproject.toml

# Third-party dependencies only; the one layer that compiles bytecode for all of them.
RUN uv sync --locked --no-dev --no-install-project --no-install-package axes-common --compile-bytecode

COPY common /common
# Adds common as a regular (non-editable) install and compiles just its files.
# aegra-api itself stays out of the venv, so app code changes never invalidate the venv layer.
RUN uv sync --locked --no-dev --no-install-project --no-editable && \
    /opt/venv/bin/python -m compileall -q -j 0 "$(/opt/venv/bin/python -c "import importlib.util as u; print(u.find_spec('common').submodule_search_locations[0])")"

FROM base AS final

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY langraph_server/alembic.ini ./alembic.ini
COPY langraph_server/alembic/ ./alembic/
COPY langraph_server/aegra.json ./aegra.json
COPY langraph_server/examples/ ./examples/

# App code last: runs from source on PYTHONPATH=/app.
COPY langraph_server/src/aegra_api ./aegra_api
RUN python -m compileall -q -j 0 aegra_api

EXPOSE 8000

USER app

CMD ["python", "-m", "aegra_api.main"]
