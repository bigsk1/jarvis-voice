# Upstream v2.9.0, reviewed source: 329397ceef0cfe55a5c9af5f7720ce0c969281da.
FROM ghcr.io/taylorwilsdon/google_workspace_mcp:2.9.0@sha256:bb6b7634e6258c64e1c8d4df7c304315575d5d21f6e240c5c9a323b0805f6ca0
RUN uv --no-config pip check --python /app/.venv/bin/python
COPY --chown=app:app google-workspace/entrypoint.py /app/jarvis_entrypoint.py
COPY --chown=app:app lib/http_observation.py /app/jarvis_http_observation.py
ENTRYPOINT ["/app/.venv/bin/python", "/app/jarvis_entrypoint.py"]
CMD ["--transport", "streamable-http", "--single-user", "--tool-tier", "complete", "--tools", "gmail", "drive", "calendar", "docs", "sheets", "slides", "forms", "tasks", "contacts", "appscript"]
