FROM node:24-trixie-slim AS codex

ARG CODEX_VERSION=0.173.0
RUN arch="$(node -p 'process.arch')" \
    && npm install --prefix /opt/codex --no-audit --no-fund --omit=optional \
        "@openai/codex@${CODEX_VERSION}" \
        "@openai/codex-linux-${arch}@npm:@openai/codex@${CODEX_VERSION}-linux-${arch}" \
    && /opt/codex/node_modules/.bin/codex --version

FROM python:3.13-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    DATA_DIR=/data

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates ffmpeg fonts-dejavu-core git libatomic1 ripgrep tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 smm \
    && useradd --system --uid 10001 --gid smm --create-home smm \
    && install -d -m 0700 -o smm -g smm /data /home/smm/.codex

COPY --from=codex /usr/local/bin/node /usr/local/bin/node
COPY --from=codex /opt/codex/node_modules /opt/codex/node_modules
RUN ln -s /opt/codex/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex

WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt 'yt-dlp[default]'
COPY smm/ ./smm/

USER smm
RUN codex exec --help | grep -q -- --output-schema \
    && yt-dlp --version \
    && python -m smm --help

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=45s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/healthz', timeout=3).close()"]
CMD ["python", "-m", "smm"]
