# Python: uv, which installs the Python a project asks for (requires-python, .python-version) and caches it.
ARG BASE=ghcr.io/roeehrl/oarbank-ci/base:latest
FROM ${BASE}
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python UV_LINK_MODE=copy
RUN uv python install 3.12 && chmod -R a+rwX /opt/uv-python && uv --version
