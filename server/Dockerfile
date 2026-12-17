FROM python:3.13-slim

RUN pip install --no-cache-dir "aiohttp>=3.11,<4" \
    && useradd --uid 10001 --no-create-home clips \
    && install -d -o clips -g clips /data

COPY clipserver.py /app/clipserver.py

ENV DATA_DIR=/data PYTHONUNBUFFERED=1
USER clips
VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s CMD ["python", "-c", \
    "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]

CMD ["python", "/app/clipserver.py"]
