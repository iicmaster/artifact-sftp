# Remote read-only MCP server. Build from the repository root:
#   docker build -f deploy/remote/Dockerfile -t artifact-sftp-remote .
# See docs/remote-mcp.md for the environment and the Cloudflare side.
FROM python:3.14-slim

RUN pip install --no-cache-dir --disable-pip-version-check uv==0.12.3 \
    && useradd --create-home --uid 10001 app

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE plugin.json ./
COPY src ./src
# The whole directory: the plugin root is recognised by publish.sh, though only s3_helper.py is used.
COPY skills/artifact-sftp/scripts ./skills/artifact-sftp/scripts
RUN uv sync --locked --no-dev --no-editable

ENV ARTIFACT_SFTP_PLUGIN_ROOT=/app \
    ARTIFACT_REMOTE_BIND_HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1
USER app
EXPOSE 8787
CMD ["/app/.venv/bin/artifact-sftp-remote"]
