# Node: the current LTS with corepack (pnpm, yarn) enabled.
ARG BASE=ghcr.io/roeehrl/oarbank-ci/base:latest
FROM ${BASE}
ARG NODE_MAJOR=22
RUN curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash - \
    && apt-get install -y --no-install-recommends nodejs && rm -rf /var/lib/apt/lists/* \
    && corepack enable && node --version && npm --version
