# Upstream v2.11.0, reviewed source: 4ab7b4f2d68b65ce0911cf47ea00aeecb62dbfae.
FROM ghcr.io/taylorwilsdon/google_workspace_mcp:2.11.0@sha256:202480443cd21a1e980f490617426cfc8f84825d5bd4bc738271bb5587ec9c8c
RUN uv --no-config pip check --python /app/.venv/bin/python
COPY --chown=app:app google-workspace/entrypoint.py /app/jarvis_entrypoint.py
COPY --chown=app:app lib/http_observation.py /app/jarvis_http_observation.py
ENTRYPOINT ["/app/.venv/bin/python", "/app/jarvis_entrypoint.py"]
CMD ["--transport", "streamable-http", "--single-user", "--tool-tier", "complete", "--tools", "gmail", "drive", "calendar", "docs", "sheets", "slides", "forms", "tasks", "contacts", "appscript"]
