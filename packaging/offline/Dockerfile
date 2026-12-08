FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    binutils ca-certificates libpython3.11 python3-venv python3-gi \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv --system-site-packages /build-venv
COPY linux/requirements.txt /tmp/offline-requirements.txt
COPY wheels /tmp/build-wheels
RUN /build-venv/bin/pip install --no-index --find-links=/tmp/build-wheels --no-cache-dir -r /tmp/offline-requirements.txt pyinstaller==6.22.0
