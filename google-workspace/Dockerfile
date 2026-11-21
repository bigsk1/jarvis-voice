# Upstream v2.6.0, reviewed source: 21ad3daa6562ee09c6f39ab6a8b0e9150c449c69.
FROM ghcr.io/taylorwilsdon/google_workspace_mcp:2.6.0@sha256:0f91da6e5c8a526f4ef89589afdde48255c9f7c162c5ec1547281f55ecf4ef49
RUN uv --no-config pip check --python /app/.venv/bin/python
COPY --chown=app:app google-workspace/entrypoint.py /app/jarvis_entrypoint.py
COPY --chown=app:app lib/http_observation.py /app/jarvis_http_observation.py
ENTRYPOINT ["/app/.venv/bin/python", "/app/jarvis_entrypoint.py"]
CMD ["--transport", "streamable-http", "--single-user", "--tool-tier", "complete", "--tools", "gmail", "drive", "calendar", "docs", "sheets", "slides", "forms", "tasks", "contacts", "appscript"]
