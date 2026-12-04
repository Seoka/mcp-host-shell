# Build from the repository root:  docker build -f server/Dockerfile .
FROM python:3.13-slim

ARG VERSION=0.0.0
LABEL org.opencontainers.image.title="mcp-host-shell" \
      org.opencontainers.image.description="MCP server giving Claude a sandboxed shell on your own Linux/Docker host" \
      org.opencontainers.image.source="https://github.com/Seoka/mcp-host-shell" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}"

RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client \
 && rm -rf /var/lib/apt/lists/*

COPY server/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore -r /app/requirements.txt

COPY VERSION /app/VERSION
COPY server/server.py /app/server.py

EXPOSE 8000
CMD ["python", "-u", "/app/server.py"]
