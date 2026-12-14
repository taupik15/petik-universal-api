# Multi-stage Dockerfile for Petik Universal API (hardened & slim runtime image).
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DENO_NO_UPDATE_CHECK=1 \
    DENO_NO_PROMPT=1

# Build-time dependencies for BgUtils (Deno npm:canvas) and Python packages.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git unzip \
    build-essential pkg-config python3-venv \
    libcairo2-dev libpango1.0-dev libjpeg-dev libgif-dev librsvg2-dev \
    && rm -rf /var/lib/apt/lists/*

# Pinned Deno release (>= 2.3.0 required by yt-dlp EJS).
ARG DENO_VERSION=2.3.3
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s -- "v${DENO_VERSION}" \
    && test -x /usr/local/bin/deno \
    && deno --version \
    && deno eval 'const [major, minor] = Deno.version.deno.split(".").map(Number); if (major < 2 || (major === 2 && minor < 3)) { console.error("Deno >= 2.3.0 is required"); Deno.exit(1); }'

# Pin both the PO Token plugin and local HTTP provider to the same upstream release.
ARG BGUTIL_PROVIDER_VERSION=2.0.2
RUN git clone --depth 1 --single-branch --branch "${BGUTIL_PROVIDER_VERSION}" \
      https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git \
      /opt/bgutil-ytdlp-pot-provider \
    && cd /opt/bgutil-ytdlp-pot-provider/server \
    && deno install --allow-scripts=npm:canvas --frozen

# Optional free egress for YouTube: Cloudflare WARP (wgcf + wireproxy) with SHA-256 verification.
ARG WGCF_VERSION=2.3.1
ARG WIREPROXY_VERSION=1.1.3
RUN ARCH="$(dpkg --print-architecture)" \
    && case "${ARCH}" in \
         amd64) \
           WGCF_SHA256="4fb7a136aa470ece11d17949c7db07b040ec9c604742dc8680bcf1889f85d0c8"; \
           WIREPROXY_SHA256="e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c"; \
           ;; \
         arm64) \
           WGCF_SHA256="710ab2d8ac145d81a4cf0c11bdb0e05914f77ae2a45f67b87e718d84b4cb7301"; \
           WIREPROXY_SHA256="370e00bd2167960d1ecd1c3c1439715bbaa94a0a110a2040468670c9af6021b6"; \
           ;; \
         *) echo "Unsupported architecture: ${ARCH}" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /tmp/wgcf \
       "https://github.com/ViRb3/wgcf/releases/download/v${WGCF_VERSION}/wgcf_${WGCF_VERSION}_linux_${ARCH}" \
    && echo "${WGCF_SHA256}  /tmp/wgcf" | sha256sum -c - \
    && install -m 755 /tmp/wgcf /usr/local/bin/wgcf \
    && rm -f /tmp/wgcf \
    && curl -fsSL -o /tmp/wireproxy.tar.gz \
       "https://github.com/windtf/wireproxy/releases/download/v${WIREPROXY_VERSION}/wireproxy_linux_${ARCH}.tar.gz" \
    && echo "${WIREPROXY_SHA256}  /tmp/wireproxy.tar.gz" | sha256sum -c - \
    && tar -xz -C /usr/local/bin -f /tmp/wireproxy.tar.gz wireproxy \
    && chmod 755 /usr/local/bin/wireproxy \
    && rm -f /tmp/wireproxy.tar.gz \
    && wgcf --help >/dev/null && wireproxy -v

# Install Python dependencies into an isolated venv for clean copy to runtime stage.
WORKDIR /build
COPY requirements.txt ./requirements.txt
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# ---------- Slim Runtime Stage ----------
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DENO_NO_UPDATE_CHECK=1 \
    DENO_NO_PROMPT=1 \
    PATH="/opt/venv/bin:${PATH}"

# Runtime-only shared libraries (no compilers or -dev headers).
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg ca-certificates curl tini \
    libcairo2 libpango-1.0-0 libpangocairo-1.0-0 libjpeg62-turbo libgif7 librsvg2-2 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /usr/local/bin/deno /usr/local/bin/deno
COPY --from=builder /usr/local/bin/wgcf /usr/local/bin/wgcf
COPY --from=builder /usr/local/bin/wireproxy /usr/local/bin/wireproxy
COPY --from=builder /opt/bgutil-ytdlp-pot-provider /opt/bgutil-ytdlp-pot-provider
COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY app.py ./app.py
COPY petik_core/ ./petik_core/
COPY pot_telemetry.py ./pot_telemetry.py
COPY start.sh ./start.sh
COPY warp_rotate.sh ./warp_rotate.sh
RUN chmod 755 ./start.sh ./warp_rotate.sh \
    && useradd -m -u 10001 -s /bin/sh petik \
    && chown -R petik:petik /app

USER petik
EXPOSE 10000
# Use tini as PID 1 to reap backgrounded wireproxy/rotation subshells cleanly.
ENTRYPOINT ["/usr/bin/tini", "--"]
# Start the BgUtils service on container loopback only, then start the API.
CMD ["sh", "/app/start.sh"]
