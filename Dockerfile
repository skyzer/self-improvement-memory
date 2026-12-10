FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --gid 10001 wisemem \
    && useradd --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin wisemem \
    && mkdir -p /app /data/sim-log \
    && chown -R 10001:10001 /app /data

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/

RUN pip install --no-cache-dir --no-deps .

USER 10001:10001
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=2)"]

ENTRYPOINT ["wisemem-server"]
CMD ["--store", "/data/sim-log", "--host", "0.0.0.0", "--port", "8765"]
