# browser-use-cdp: MCP Streamable HTTP server (port 8765) that drives an
# already-running Chrome over CDP. This image never installs or starts a browser.
FROM python:3.12-slim

LABEL org.opencontainers.image.title="browser-use-cdp" \
      org.opencontainers.image.description="MCP server driving an external Chrome via CDP" \
      org.opencontainers.image.source="https://github.com/jcleng/browser-use-cdp"

# Unbuffered stdout so `docker logs` shows MCP request logs immediately.
# MCP_HOST must be 0.0.0.0 inside a container: with 127.0.0.1 the process would
# only be reachable from itself, so the published port could not be used.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8765 \
    CDP_HOST=127.0.0.1 \
    CDP_PORT=9222 \
    LOG_LEVEL=INFO

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY browser_use_cdp.py ./

# Run as a non-root user; the server needs no filesystem write access.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin mcp
USER mcp

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/health'%os.getenv('MCP_PORT','8765'),timeout=4).read()"]

CMD ["python", "browser_use_cdp.py"]
