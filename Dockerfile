# Build stage: compile/install Python, Deno and BgUtils assets with toolchains.
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DENO_NO_UPDATE_CHECK=1 \
    DENO_NO_PROMPT=1 \
    DENO_DIR=/opt/deno

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git unzip tar \
    build-essential pkg-config python3 \
    libcairo2 libcairo2-dev libpango-1.0-0 libpango1.0-dev \
    libjpeg62-turbo libjpeg-dev libgif7 libgif-dev librsvg2-2 librsvg2-dev \
    && rm -rf /var/lib/apt/lists/*

# Pin Deno so a future upstream release cannot silently change the build.
ARG DENO_VERSION=2.9.8
RUN set -eux; \
    if [ "${DENO_VERSION}" != "2.9.8" ]; then echo "Update the pinned Deno checksums before changing DENO_VERSION" >&2; exit 1; fi; \
    case "$(dpkg --print-architecture)" in \
      amd64) DENO_ARCH=x86_64; DENO_SHA256=e890975bc2549807bbcc0b584ffafda72cc7c93349dd99c80483dd784f6c4609 ;; \
      arm64) DENO_ARCH=aarch64; DENO_SHA256=d49596c20b9788cf8f5d8ddf644103d4bde56ed239753f0bdb92ba9361d51905 ;; \
      *) echo "Unsupported architecture for Deno" >&2; exit 1 ;; \
    esac; \
    DENO_FILE="deno-${DENO_ARCH}-unknown-linux-gnu.zip"; \
    curl -fsSL -o "/tmp/${DENO_FILE}" "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/${DENO_FILE}"; \
    printf '%s  %s\n' "$DENO_SHA256" "/tmp/${DENO_FILE}" | sha256sum -c -; \
    unzip -q "/tmp/${DENO_FILE}" -d /tmp/deno-bin; \
    install -m 0755 /tmp/deno-bin/deno /usr/local/bin/deno; \
    deno --version; \
    deno eval 'const [major, minor] = Deno.version.deno.split(".").map(Number); if (major < 2 || (major === 2 && minor < 3)) { console.error("Deno >= 2.3.0 is required"); Deno.exit(1); }'; \
    rm -rf "/tmp/${DENO_FILE}" /tmp/deno-bin

# Pin both the PO Token plugin and local HTTP provider to the same upstream release.
ARG BGUTIL_PROVIDER_VERSION=2.0.2
RUN git clone --depth 1 --single-branch --branch "${BGUTIL_PROVIDER_VERSION}" \
      https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git \
      /opt/bgutil-ytdlp-pot-provider \
    && cd /opt/bgutil-ytdlp-pot-provider/server \
    && deno install --allow-scripts=npm:canvas --frozen

# Optional userspace WARP SOCKS5 binaries, pinned for both supported architectures.
ARG WGCF_VERSION=2.3.1
ARG WIREPROXY_VERSION=1.1.3
RUN set -eux; \
    ARCH="$(dpkg --print-architecture)"; \
    if [ "${WGCF_VERSION}" != "2.3.1" ] || [ "${WIREPROXY_VERSION}" != "1.1.3" ]; then \
      echo "Update pinned WARP binary checksums before changing versions" >&2; exit 1; fi; \
    case "$ARCH" in \
      amd64) WGCF_SHA256=4fb7a136aa470ece11d17949c7db07b040ec9c604742dc8680bcf1889f85d0c8; WIREPROXY_SHA256=e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c ;; \
      arm64) WGCF_SHA256=710ab2d8ac145d81a4cf0c11bdb0e05914f77ae2a45f67b87e718d84b4cb7301; WIREPROXY_SHA256=370e00bd2167960d1ecd1c3c1439715bbaa94a0a110a2040468670c9af6021b6 ;; \
      *) echo "Unsupported architecture for WARP binaries" >&2; exit 1 ;; \
    esac; \
    WGCF_FILE="wgcf_${WGCF_VERSION}_linux_${ARCH}"; \
    WIREPROXY_FILE="wireproxy_linux_${ARCH}.tar.gz"; \
    curl -fsSL -o "/tmp/${WGCF_FILE}" "https://github.com/ViRb3/wgcf/releases/download/v${WGCF_VERSION}/${WGCF_FILE}"; \
    printf '%s  %s\n' "$WGCF_SHA256" "/tmp/${WGCF_FILE}" | sha256sum -c -; \
    install -m 0755 "/tmp/${WGCF_FILE}" /usr/local/bin/wgcf; \
    curl -fsSL -o "/tmp/${WIREPROXY_FILE}" "https://github.com/windtf/wireproxy/releases/download/v${WIREPROXY_VERSION}/${WIREPROXY_FILE}"; \
    printf '%s  %s\n' "$WIREPROXY_SHA256" "/tmp/${WIREPROXY_FILE}" | sha256sum -c -; \
    tar -xzf "/tmp/${WIREPROXY_FILE}" -C /usr/local/bin wireproxy; \
    chmod 755 /usr/local/bin/wireproxy; \
    wgcf --help >/dev/null; wireproxy -v; \
    rm -f "/tmp/${WGCF_FILE}" "/tmp/${WIREPROXY_FILE}"

# Keep the venv path identical in both stages; the runtime stage uses the same
# Python base tag and only receives the installed environment, not build tools.
RUN python -m venv /opt/venv
COPY requirements.txt ./requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# Runtime stage: only runtime libraries and application artifacts are copied in.
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DENO_NO_UPDATE_CHECK=1 \
    DENO_NO_PROMPT=1 \
    DENO_DIR=/opt/deno \
    PATH=/opt/venv/bin:/usr/local/bin:${PATH}

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg ca-certificates curl tini \
    libcairo2 libpango-1.0-0 libjpeg62-turbo libgif7 librsvg2-2 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --create-home petik

COPY --from=builder /usr/local/bin/deno /usr/local/bin/deno
COPY --from=builder /usr/local/bin/wgcf /usr/local/bin/wgcf
COPY --from=builder /usr/local/bin/wireproxy /usr/local/bin/wireproxy
COPY --from=builder --chown=petik:petik /opt/venv /opt/venv
COPY --from=builder --chown=petik:petik /opt/deno /opt/deno
COPY --from=builder --chown=petik:petik /opt/bgutil-ytdlp-pot-provider /opt/bgutil-ytdlp-pot-provider

WORKDIR /app
COPY --chown=petik:petik app.py ./app.py
COPY --chown=petik:petik pot_telemetry.py ./pot_telemetry.py
COPY --chown=petik:petik start.sh ./start.sh
RUN chmod 755 ./start.sh \
    && mkdir -p /tmp/petik-media \
    && chown petik:petik /app \
    && chown -R petik:petik /tmp/petik-media

EXPOSE 10000
USER petik
HEALTHCHECK --interval=30s --timeout=5s --start-period=45s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.getenv('PORT','10000'), timeout=3).read()" || exit 1
ENTRYPOINT ["tini", "--"]
CMD ["sh", "/app/start.sh"]
