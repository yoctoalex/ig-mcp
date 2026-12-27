FROM python:3.15.2-slim

# Large form uploads spill to TMPDIR; only /data is writable at runtime.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TMPDIR=/data

RUN export TMPDIR=/tmp \
    && apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN TMPDIR=/tmp pip install -r requirements.txt \
    && useradd --system --uid 10001 media \
    && install -d -o media /data

COPY app.py .
USER media

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"]

CMD ["python", "app.py"]
