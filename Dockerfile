# syntax=docker/dockerfile:1.7
# =============================================================================
# EnergyPlus MCP server: published image
#
# Self-contained: the server, EnergyPlus, the reference_docs index and the
# model_upgrade transition bundle are all inside, so a client needs only
# `docker run`. It speaks MCP over stdio by default:
#
#   docker run --rm -i -v "$PWD":/data ghcr.io/lbnl-eta/energyplus-mcp:latest
#
# and over streamable HTTP with -e MCP_TRANSPORT=streamable-http -p 8000:8000
# (see the README for tokens). Build from the repository root, for one or both
# platforms:
#
#   docker buildx build --platform linux/amd64,linux/arm64 -t energyplus-mcp .
#
# .devcontainer/Dockerfile is the development image (tooling only; the code is
# mounted). energyplus-mcp-server/Dockerfile.prod is the Cloud Run image used
# by scripts/deploy.sh. Keep the EnergyPlus pins in all three in step.
# =============================================================================

ARG EPLUS_VER=26.2.0
ARG EPLUS_HASH=4bd7a1f26f

# -----------------------------------------------------------------------------
# 1. Reference documentation index (same builder as the dev container)
# -----------------------------------------------------------------------------
FROM --platform=$BUILDPLATFORM python:3.12-slim AS reference-docs
ARG EPLUS_VER
ARG EPLUS_HASH
RUN apt-get update \
    && apt-get install -y --no-install-recommends git pandoc ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY .devcontainer/build_reference_docs.py /opt/build_reference_docs.py
RUN python /opt/build_reference_docs.py \
      --tag "v${EPLUS_VER}" --expected-commit "${EPLUS_HASH}" --out /reference-docs

# -----------------------------------------------------------------------------
# 2. EnergyPlus and the 9.2 -> 26.2 transition bundle, checksum-pinned
# -----------------------------------------------------------------------------
FROM python:3.12-slim AS energyplus
ARG TARGETARCH
ARG EPLUS_VER
ARG EPLUS_HASH
ARG EPLUS_PREFIX=/app/software/EnergyPlusV26-2-0
# SHA-256 digests of the official release archives (GitHub asset digests).
ARG EPLUS_26_2_AMD64_SHA256=b848da8236482a2171a67d7eab00c82162105b653ffab3ae3b6c2217c433a8a1
ARG EPLUS_26_2_ARM64_SHA256=55c56e47dfca6ca3a967c9442d2f1d934e4806bcec40a0e41c3d03d1ad67fae8
ARG EPLUS_25_1_HASH=68a4a7c774
ARG EPLUS_25_1_AMD64_SHA256=faee846457ce450e8b2434e918cf70b551c4f59bea2b282711a498a6c878495a
ARG EPLUS_25_1_ARM64_SHA256=50aa05b7dc1462771a04893206eba0b490391d854ecb5b30f09da979c3ef52e5

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

COPY .devcontainer/stage_energyplus_transitions.sh /usr/local/bin/stage-energyplus-transitions
RUN set -eux; \
    case "$TARGETARCH" in \
      amd64) ARCH=x86_64; SHA="$EPLUS_26_2_AMD64_SHA256"; SHA_25="$EPLUS_25_1_AMD64_SHA256" ;; \
      arm64) ARCH=arm64;  SHA="$EPLUS_26_2_ARM64_SHA256"; SHA_25="$EPLUS_25_1_ARM64_SHA256" ;; \
      *) echo "Unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    base=https://github.com/NREL/EnergyPlus/releases/download; \
    curl -fsSL -o /tmp/eplus.tgz \
      "$base/v${EPLUS_VER}/EnergyPlus-${EPLUS_VER}-${EPLUS_HASH}-Linux-Ubuntu24.04-${ARCH}.tar.gz"; \
    echo "$SHA  /tmp/eplus.tgz" | sha256sum -c -; \
    mkdir -p "$EPLUS_PREFIX"; \
    tar -xzf /tmp/eplus.tgz -C "$EPLUS_PREFIX" --strip-components=1; \
    curl -fsSL -o /tmp/eplus-25.tgz \
      "$base/v25.1.0/EnergyPlus-25.1.0-${EPLUS_25_1_HASH}-Linux-Ubuntu24.04-${ARCH}.tar.gz"; \
    echo "$SHA_25  /tmp/eplus-25.tgz" | sha256sum -c -; \
    mkdir -p /tmp/eplus-25; \
    tar -xzf /tmp/eplus-25.tgz -C /tmp/eplus-25 --strip-components=1; \
    sh /usr/local/bin/stage-energyplus-transitions /app/software/energyplus-transitions \
      /tmp/eplus-25/PreProcess/IDFVersionUpdater "$EPLUS_PREFIX/PreProcess/IDFVersionUpdater"; \
    # Large folders the server does not use; the updater's transitions are
    # now in energyplus-transitions (EPLUS_TRANSITION_DIR).
    rm -rf /tmp/eplus.tgz /tmp/eplus-25.tgz /tmp/eplus-25 \
      "$EPLUS_PREFIX/Documentation" "$EPLUS_PREFIX/MacroDataSets" \
      "$EPLUS_PREFIX/PreProcess/IDFVersionUpdater"

# -----------------------------------------------------------------------------
# 3. Python dependencies from uv.lock, then the package
# -----------------------------------------------------------------------------
FROM python:3.12-slim AS python-deps
WORKDIR /build
COPY energyplus-mcp-server/pyproject.toml energyplus-mcp-server/uv.lock ./
COPY energyplus-mcp-server/energyplus_mcp_server ./energyplus_mcp_server
RUN pip install --no-cache-dir uv \
    && uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt \
    && uv pip install --system --no-cache -r /tmp/requirements.txt \
    && uv pip install --system --no-cache --no-deps . \
    && pip uninstall -y uv

# -----------------------------------------------------------------------------
# 4. Runtime
# -----------------------------------------------------------------------------
FROM python:3.12-slim
ARG EPLUS_VER
ARG EPLUS_PREFIX=/app/software/EnergyPlusV26-2-0
ARG VERSION=dev
ARG REVISION=unknown

LABEL org.opencontainers.image.title="EnergyPlus MCP server" \
      org.opencontainers.image.description="Model Context Protocol server that inspects, edits and simulates EnergyPlus IDF models" \
      org.opencontainers.image.source="https://github.com/LBNL-ETA/EnergyPlus-MCP" \
      org.opencontainers.image.licenses="BSD-3-Clause-LBNL" \
      org.opencontainers.image.vendor="Lawrence Berkeley National Laboratory" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      gov.lbl.energyplus.version="${EPLUS_VER}" \
      io.modelcontextprotocol.server.name="io.github.LBNL-ETA/energyplus-mcp"

# graphviz draws hvac_manager diagrams as images (HTML diagrams need nothing).
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libxext6 libsm6 graphviz \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 mcp

COPY --from=energyplus /app/software /app/software
COPY --from=reference-docs /reference-docs ${EPLUS_PREFIX}/ReferenceDocs
COPY --from=python-deps /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=python-deps /usr/local/bin /usr/local/bin

WORKDIR /workspace/energyplus-mcp-server
COPY energyplus-mcp-server/config.yaml ./config.yaml
COPY energyplus-mcp-server/sample_files ./sample_files
COPY License.txt Copyright.txt /usr/share/doc/energyplus-mcp/
# /data is where users mount their own models; work/ holds derived models,
# runs and reports (mount it to keep them after the container exits).
RUN ln -s ${EPLUS_PREFIX}/energyplus /usr/local/bin/energyplus \
    && mkdir -p work logs /data \
    && chown -R mcp:mcp work logs /data

ENV PYTHONUNBUFFERED=1 \
    PATH="${EPLUS_PREFIX}:${PATH}" \
    WORKSPACE_ROOT=/workspace/energyplus-mcp-server \
    EPLUS_IDD_PATH=${EPLUS_PREFIX}/Energy+.idd \
    EPLUS_TRANSITION_DIR=/app/software/energyplus-transitions \
    MCP_HTTP_HOST=0.0.0.0 \
    MCP_HTTP_PATH=/mcp

USER mcp
EXPOSE 8000
ENTRYPOINT ["python", "-m", "energyplus_mcp_server.server"]
