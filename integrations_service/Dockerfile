ARG PY_VERSION=3.14
FROM public.ecr.aws/lambda/python:${PY_VERSION} AS builder

COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /usr/local/bin/uv

# uv sync installs exactly what uv.lock pins into /opt/venv. No cache in the image layers.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1

WORKDIR /build

COPY integrations_service/pyproject.toml integrations_service/uv.lock ./
# Only common's metadata here, so editing common's code keeps the cached dependency layer.
COPY common/pyproject.toml /common/pyproject.toml

# Third-party dependencies only; the one layer that compiles bytecode for all of them.
RUN uv sync --locked --no-dev --no-install-project --no-install-package axes-common --compile-bytecode

COPY common /common
# Adds common as a regular (non-editable) install and compiles just its files.
RUN uv sync --locked --no-dev --no-install-project --no-editable && \
    /opt/venv/bin/python -m compileall -q -j 0 "$(/opt/venv/bin/python -c "import importlib.util as u; print(u.find_spec('common').submodule_search_locations[0])")"

FROM public.ecr.aws/lambda/python:${PY_VERSION}
ARG PY_VERSION

# The Lambda runtime runs its own interpreter; the task root is first on its sys.path.
COPY --from=builder /opt/venv/lib/python${PY_VERSION}/site-packages/ ${LAMBDA_TASK_ROOT}/

COPY integrations_service/src/integrations ${LAMBDA_TASK_ROOT}/integrations

CMD ["integrations.app.handler"]
