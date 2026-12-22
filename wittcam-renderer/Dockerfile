# syntax=docker/dockerfile:1
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg openssl \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --only-binary=:all: -r /tmp/requirements.txt && pip check
WORKDIR /opt/wittcam-renderer
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY renderer.py video.py ./
COPY tests/ ./tests/
# Pillow only draws the test photos.
RUN pip install --no-cache-dir --only-binary=:all: --target /tmp/pillow pillow==13.0.0 \
    && PYTHONPATH=/tmp/pillow python -m unittest discover -s tests -v \
    && rm -rf tests /tmp/pillow
USER 65532:65532
CMD ["python", "renderer.py"]
LABEL org.opencontainers.image.source="https://github.com/JaneJeon/homeassistant-apps"
