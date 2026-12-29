FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --uid 10001 --create-home --home-dir /home/runner --shell /usr/sbin/nologin runner \
    && mkdir /workspace \
    && chown runner:runner /workspace

COPY runner.py /opt/runner/runner.py

USER runner
WORKDIR /workspace
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2)"]

CMD ["python", "-I", "/opt/runner/runner.py"]
