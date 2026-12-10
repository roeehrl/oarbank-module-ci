# oarbank-ci base image: what every job needs to check out and build. The linux lane runs jobs in a fresh container
# from one of these images; profiles pick the image (rust, android, node, python), `base` is the fallback.
FROM debian:bookworm-slim
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      bash build-essential ca-certificates curl file git git-lfs jq openssh-client pkg-config python3 \
      unzip xz-utils zip zstd \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'
ENV LANG=C.UTF-8 CI=true
WORKDIR /src
