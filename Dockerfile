FROM python:3.14-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
ARG PUID=1000
ARG PGID=1000
RUN groupadd --gid "$PGID" udl && useradd --uid "$PUID" --gid "$PGID" --no-create-home udl \
    && install -d -o udl -g udl -m 0750 /data
WORKDIR /opt/universaldl

FROM base AS egress
COPY unidl/__init__.py unidl/net.py unidl/egress.py ./unidl/
COPY deploy/egress-requirements.lock ./egress-requirements.lock
RUN python -m pip install --no-cache-dir --require-hashes -r egress-requirements.lock \
    && install -d -o udl -g udl -m 0750 /run/udl-egress
USER udl
CMD ["python", "-m", "unidl.egress"]

FROM base AS dependencies
COPY requirements.lock ./
RUN python -m pip install --no-cache-dir --require-hashes -r requirements.lock
COPY unidl ./unidl
COPY extension /tmp/udl-extension
RUN python -c "import sys; from pathlib import Path; sys.path.insert(0, '/tmp/udl-extension'); from package import build; build(Path('/tmp/udl-extension-build'))" \
    && install -d /opt/universaldl/unidl/extension_packages \
    && cp /tmp/udl-extension-build/*.zip /opt/universaldl/unidl/extension_packages/ \
    && rm -rf /tmp/udl-extension /tmp/udl-extension-build
COPY deploy/entrypoint.sh /usr/local/bin/udl-start
RUN chmod 0755 /usr/local/bin/udl-start
ENTRYPOINT ["udl-start"]

FROM dependencies AS browser
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && python -m playwright install --with-deps chromium --only-shell \
    && chmod -R a+rX /opt/playwright && rm -rf /var/lib/apt/lists/*
USER udl
CMD ["browser"]

FROM dependencies AS app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG TARGETARCH
COPY deploy/install-stream-tool.py /tmp/install-stream-tool.py
RUN TARGETARCH="$TARGETARCH" python /tmp/install-stream-tool.py && rm /tmp/install-stream-tool.py
USER udl
CMD ["web"]

FROM browser AS standalone
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=app /usr/local/bin/N_m3u8DL-RE /usr/local/bin/N_m3u8DL-RE
ENV UDL_CHROMIUM_SANDBOX=1 UDL_COOKIE_FILE=/data/cookies.txt
USER udl
EXPOSE 8787
HEALTHCHECK --interval=20s --timeout=5s --start-period=10s --retries=4 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=3).close()"
ENTRYPOINT ["python", "-m", "unidl.standalone"]
