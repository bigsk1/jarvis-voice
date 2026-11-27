# Upstream v2.7.1, reviewed source: 6df4ad5a9fd1209f1e946c12cdffa64226b5f694.
FROM ghcr.io/taylorwilsdon/google_workspace_mcp:2.7.1@sha256:3fcc9fdc718641ad1f2000adbc22efd0eb7a0f9222c4fc9dd85ae0e3e3fa78af
RUN uv --no-config pip check --python /app/.venv/bin/python
COPY --chown=app:app google-workspace/entrypoint.py /app/jarvis_entrypoint.py
COPY --chown=app:app lib/http_observation.py /app/jarvis_http_observation.py
ENTRYPOINT ["/app/.venv/bin/python", "/app/jarvis_entrypoint.py"]
CMD ["--transport", "streamable-http", "--single-user", "--tool-tier", "complete", "--tools", "gmail", "drive", "calendar", "docs", "sheets", "slides", "forms", "tasks", "contacts", "appscript"]
