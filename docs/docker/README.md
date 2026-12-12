# Jarvis Docker Guide

Run Jarvis **Web UIs, API, and background services** in Docker on your own machine. This is a **local build** workflow (`docker compose build`) — there is no published image on Docker Hub.

For architecture notes, networking deep-dives, and the original design doc, see **[DOCKER_PLANNING.md](../archive/docker/DOCKER_PLANNING.md)**.

For optional private HTTPS, see [Tailscale HTTPS](../TAILSCALE_HTTPS.md#docker-notes).
Serve runs on the Docker host and forwards to published UI ports; the shipped
Compose file already mounts the optional navigation configuration.

---

## What Docker covers

| In Docker | On the host (native) |
|-----------|----------------------|
| Main chat Web UI (`:5001`) | Wake word / `./jarvis` voice loop |
| API (`:8880`, localhost bind) | OpenCode server |
| Canvas, Memory, Intelligence, Docs UIs | Spotify OAuth, SSH tools, host shell |
| Background daemons (reminders, follow-up, scheduled tasks) | Tools that need host hardware or OAuth |

**Hybrid use is supported:** run Web UIs in Docker, use wake word or CLI natively when you need them. Stop native tmux services first so you do not run two stacks against the same `./data` and `./logs`.

Host-only tools (Spotify, phone, printer, OpenCode, etc.) are disabled by the tracked **`docker`** tool profile. Re-enable individual tools in `skills/profiles/docker.json` only if you wire up the host integration.

---

## Prerequisites

- Docker Engine + Docker Compose v2
- Git clone of this repo with `config/cloud.env` and/or `config/local.env` configured (same as native install), including `JARVIS_API_KEY` for Docker's default API authentication
- A reachable Ollama embedding daemon, or the [optional CPU Ollama service](#optional-cpu-ollama-service) below
- Existing `./data` databases are reused via bind mounts — nothing is wiped on container recreate
- `./jarvis-intel` is shared across API, Web, Memory, and Intelligence containers, so Web profile edits and ingestion operate on the same files
- `./jarvis-web/data/prompts/personal` is mounted read-write only into Jarvis Web,
  so Settings-created private prompts stay on the host and survive container
  recreation; ensure the container user can create, replace, and delete files there
- Web status-only TTS audio is cached under `./data/cache/status-tts-web/`, so repeated phrases can be reused after a container rebuild or recreation

---

## Quick start

```bash
cd ~/jarvis-voice

# One-time host prep (gitignored paths — Compose will not create the settings file)
# Cloud mode defaults to OpenAI and also needs Ollama for embeddings.
# Use an external daemon or the optional docker-compose.ollama.yml overlay below.
cp config/cloud.env.example config/cloud.env
# cp config/local.env.example config/local.env   # local/Ollama mode instead
mkdir -p audio jarvis-web/data/uploads
cp -n jarvis-web/config/web_config.json.example jarvis-web/config/web_config.json

# Compose settings (ports, UID, mode) — no API keys here
cp docker.env.example .env
printf "JARVIS_DOCKER_UID=%s\nJARVIS_DOCKER_GID=%s\n" "$(id -u)" "$(id -g)" >> .env
```

`docker-compose.yml` defines ten services. Five start with the default command;
four more, including the task worker, start with the **`extras`** profile.
The worker also retains its **`background-tasks`** profile for core-only deployments.
The separate workflow builder starts only through its **`workflows`** profile or
an explicit service selection; `extras` leaves it off.

| Service | Default `up` | `--profile extras` | Role |
|---------|:------------:|:------------------:|------|
| `jarvis-api` | yes | yes | FastAPI, webhooks, workflows (`:8880`, localhost bind) |
| `jarvis-web` | yes | yes | Main chat UI (`:5001`) |
| `jarvis-library-worker` | yes | yes | Separate Source Library import/index loop; no Web startup dependency |
| `jarvis-canvas` | yes | yes | Canvas viewer (`:8890`) |
| `jarvis-services` | yes | yes | Background daemons — reminders, follow-up, scheduled tasks, self-healing, optional ntfy delivery |
| `jarvis-memory` | — | yes | Memory browser UI (`:5002`) |
| `jarvis-intelligence` | — | yes | Intelligence dashboard (`:5003`) |
| `jarvis-docs` | — | yes | Docs reader (`:5004`) |
| `jarvis-task-worker` | — | yes | Long-running Web tool jobs; also available by itself with `--profile background-tasks` |
| `jarvis-workflows` | — | — | Optional visual workflow builder (`:5005`); `--profile workflows` |

```bash
# Edit config/cloud.env (or local.env) with provider credentials and JARVIS_API_KEY.
# Edit .env with mode, tool profile, and UID/GID, then build.
docker compose build

# Core stack: API, Web UI, Canvas, library worker, background daemons
docker compose up -d
```

```bash
# Optional but recommended: also start Memory, Intelligence, Docs, and the task worker
# (re-run after the core stack is already up — no rebuild needed)
docker compose --profile extras up -d
```

Start only the optional workflow builder, using the same image and existing
configuration/data mounts:

```bash
docker compose --profile workflows up -d --build jarvis-workflows
```

Open `http://<host-ip>:5005`. It uses the existing shared WebUI login when
configured. Authoring does not start the API, Tool RAG sync, or an embedding
model. Its runs still need their component tools and providers. The builder,
API, and background services read the current Web blocklist from a read-only
`jarvis-web/config/` directory mount. See [Workflow Builder](../WORKFLOW_BUILDER.md)
for publication, run recovery, and upgrade requirements.

Or bring everything up in one step:

```bash
docker compose --profile extras up -d
```

Open from your browser:

| Service | URL |
|---------|-----|
| Web UI | `http://<host-ip>:5001` |
| Canvas | `http://<host-ip>:8890` |
| Memory | `http://<host-ip>:5002` (extras profile) |
| Intelligence | `http://<host-ip>:5003` (extras profile) |
| Docs | `http://<host-ip>:5004` (extras profile) |
| API | `http://127.0.0.1:8880` on the Docker host only |

Check status:

```bash
docker compose ps
docker compose logs -f jarvis-web
curl -fsS http://127.0.0.1:8880/api/health
```

Stop (containers stop; data on disk stays):

```bash
docker compose down
```

Rebuild after code or dependency changes:

```bash
docker compose build
docker compose up -d --force-recreate
```

Python packages in the image come from `requirements.txt` with the transitive
security floors in `constraints-security.txt`. Keep those files together when
building. Native `uv sync` updates the host environment; existing images need a
rebuild to adopt dependency fixes. For certificate-store or base-image security
updates, use `docker compose build --pull --no-cache` before recreating containers.

### Background tasks and task callbacks

`jarvis-services` runs reminders, follow-ups and scheduled tasks; it is not the
long-running tool worker. `docker compose --profile extras up -d` starts the task
worker with the other extras. For a core-only deployment, start just the worker:

```bash
docker compose --profile background-tasks up -d --build jarvis-task-worker
docker compose logs --tail=50 jarvis-task-worker
```

The worker shares `./data`, `./config`, `./logs`, the container UID and the Docker
tool profile with Web. It also needs the existing
`jarvis-web/config/web_config.json` bind mount, so create that file before starting
it. Background admission and tool choices still default off; enable reviewed tools
in Web **Settings → Tools** after the worker reports ready. Conversion and remote
media use their existing skill runners, subject to the selected container profile,
dependencies and provider/network configuration. Compose rendering and worker
isolation have focused tests. A live Windows Docker `generate_image` background
journey has also been exercised; other tool journeys are not claimed here.

The services container also runs the optional [ntfy phone notification worker](../NTFY_NOTIFICATIONS.md).
Delivery defaults off and uses private `config/ntfy.json` through the existing
read-only config mount. Its delivery receipts persist under `data/`.
The shared `create_notification` tool also saves quiet notices in that store;
Web **Settings → Notifications** shows history and channel status. Stock Docker
keeps channel switches read-only: edit private `config/ntfy.json` on the host.
The worker reloads those settings each cycle. Rebuild/recreate affected images
for notification code upgrades, keeping existing mounts. See
[quiet notifications](../tools/notification-tool/README.md) for the new topic,
automatic schema additions, and cleanup-success behavior.

The FastAPI container includes the Phase 3a authenticated task-callback receiver.
Web, API and worker share the task database and credential keyring through `./data`.
The receiver defaults off, and the API's published host port is bound to
`127.0.0.1`; a third-party callback needs an intentionally configured HTTPS route.
The generic local-service submission form accepts only a literal loopback IP;
reviewed private HTTPS bindings are a separate path.
Inside the worker container, `127.0.0.1` is the worker itself, not `jarvis-api` or
another Compose service. Stock Compose therefore supplies the callback inbox but
no working cross-container callback producer. The existing
`JARVIS_OVERRIDE_JARVIS_API_INTERNAL_URL=http://jarvis-api:8880` configures ordinary
internal API calls, not the Browser Use callback URL. A value in the root `.env`
also does not reach a container unless Compose passes it through. Managed Browser
Use requires literal loopback for both submit and callback URLs, and Compose does
not start its helper service; replacing only the API hostname cannot complete that path.

**Browser Use is native-host only in the current integration.** Settings → Tools
marks it unavailable in Docker and does not offer managed setup actions. Its pinned
`docker-compose.browser.yml` image is a separate, per-job browser container, not
part of the ordinary Jarvis image build. The managed **Set up and enable** action
expects host Docker and tmux control; the default Web image has neither the Docker
CLI/socket nor tmux. Its managed submit and callback URLs are loopback-only and
cannot cross the Web/worker/API container namespaces. The MCP Compose override
gives a Docker socket only to Web for MCP tools; it does not supply a Browser Use
helper, fix those URLs, or make Browser Use work in this stack. Leave Browser Use
unconfigured in a stock Docker deployment. Request-time discovery hides it while
its service requirements are unmet, and a forced call fails without starting work.
Supporting it in Docker needs a separately reviewed helper lifecycle and
cross-container submission/callback transport; mounting a socket alone is not that
integration. See [Browser Use](../BROWSER-USE.md) and
[Task callbacks](../TASK-CALLBACKS.md) for the supported native path and protocol.
The Docker profile does not explicitly block the Browser Use manifest, so its
Settings row can still appear with the native-only explanation. It cannot be
selected for new work or started from the stock Web container.

### Pulling updates from Git

The image contains the app code (`COPY . /app` in `Dockerfile`). Bind mounts provide live config, personal tools, and runtime state: `config/`, `skills/personal/`, `data/`, `logs/`, `audio/`, Web UI settings, and uploads.

The Source Library keeps both mode databases and the large-import inbox in the
existing `./data:/app/data` mount. Drop offline documents into
`./data/source_library/inbox/local/` or `.../cloud/`, then use **Check inbox** and
**Queue inbox import** in Jarvis Web. The separate `jarvis-library-worker`
creates both private mode inboxes when it starts, so an updated deployment
needs that service recreated before the folders appear on the host. It
continues after the tab closes or Web restarts, and resumes after its own
container recreation. It does not delete inbox files. Back up both databases
using the verified CLI in
[Source Library](../SOURCE_LIBRARY.md); a custom `SOURCE_LIBRARY_DIR` must have
its own persistent bind mount, owned by the configured Web UID; the library
directory is made private (`0700`) on POSIX. The Source Library page warns if
its mode's worker is not running, and Compose reports the worker as unhealthy
if either mode's process lock is absent. This is a liveness check, not proof
that queued jobs are progressing; inspect library job states and
`docker compose logs jarvis-library-worker` when jobs are stuck. Web has no
startup dependency on this worker. Interactive PDF uploads/rendering and other
library requests still run inside Web, so a native crash or process OOM there
can still interrupt the UI. Docker Local mode alone is not an air gap:
review the complete Ollama host/fallback chain and perform a network-isolated
container exercise before claiming offline readiness.

Both Web and the worker use the configured numeric `JARVIS_DOCKER_UID`/`GID`.
If a host-created `data/source_library` or custom library mount appears under
a different UID *inside the container*, library requests return 503 and the
worker cannot claim that mode. Check `docker compose exec jarvis-web id` and
`docker compose exec jarvis-web ls -ldn /app/data/source_library` before
changing ownership; on Docker Desktop, the host's displayed owner may differ
from the container's numeric owner. A fresh clone needs no extra permission
step: the worker creates the directory as its own UID with mode `0700`.

With the optional MCP Compose overlay, Web uses the `jarvis-voice:mcp` image
while the library worker still uses `jarvis-voice:local`. After changing app
code, rebuild/recreate **both** services, not just Web:

```bash
docker compose -f docker-compose.yml -f docker-compose.mcp.yml up -d --build --force-recreate jarvis-web jarvis-library-worker
```

For the base Compose stack, omit both `-f` options. Review the uncommitted
launcher before packaging it; `bin/jarvis-library-worker` must retain Git's
executable mode (`100755`) so the image can execute it.

`.dockerignore` keeps host ENV files, runtime databases and secrets, task scratch space, logs, generated artifacts, personal data, and the standalone Firefox extension out of the image build. These rules only control what is baked into the image; the Compose bind mounts above still provide runtime files to the containers.

After changing only bind-mounted config or runtime files, recreate containers without rebuilding:

```bash
docker compose up -d --force-recreate
```

After pulling code, frontend, route, tool, script, Dockerfile, or dependency changes, rebuild the image:

```bash
docker compose down
git pull
docker compose build --pull
docker compose up -d --force-recreate
```

If the change adds or modifies tools, refresh Tool RAG after the stack is up:

```bash
docker compose exec jarvis-api python bin/sync-tools.py cloud --force
docker compose exec jarvis-api python bin/sync-tools.py local --force
```

For an MCP stack, keep `JARVIS_DOCKER_TOOL_PROFILE=docker` in root `.env` and
run discovery through the MCP-capable `jarvis-web` startup path instead of
`jarvis-api`:

```bash
docker compose -f docker-compose.yml -f docker-compose.mcp.yml exec -T jarvis-web rm -f data/.docker_tool_profile_synced
docker compose -f docker-compose.yml -f docker-compose.mcp.yml up -d --force-recreate jarvis-web
```

---

## Configuration files

Two layers — do not mix them up:

| File | Purpose |
|------|---------|
| **`.env`** (repo root) | Docker Compose only: ports, `JARVIS_MODE`, tool profile, UID/GID, API auth, and optional Docker-only Ollama/helper overrides. No secrets. |
| **`config/cloud.env`** / **`config/local.env`** | Jarvis runtime: API keys, LLM provider, `JARVIS_API_KEY`, Ollama URLs, etc. Bind-mounted read-only into containers. |

Compose mounts the `config/` directory read-only and validates only the file
selected by `JARVIS_MODE`. A local-only checkout therefore needs
`config/local.env` but does not need an empty `config/cloud.env` placeholder.

Mutable price-alert thresholds live in `data/price-alerts.yaml`, which Jarvis
creates from tracked `data/price-alerts.yaml.example` on first use; the base
stack already mounts that directory read-write. The Web tool and API therefore
share the same file without an additional Compose override. MCP still uses its
optional override:

```bash
docker compose -f docker-compose.yml -f docker-compose.mcp.yml up -d
```

This leaves env files, `ssh.json`, and the rest of `config/` read-only.

### `JARVIS_MODE` vs `JARVIS_SYNC_MODES`

- **`JARVIS_MODE`** — which stack runs (`cloud` or `local`). Set in `.env`.
- **`JARVIS_SYNC_MODES`** — optional; controls which DBs get `sync-tools.py` on first container boot. If omitted, sync follows `JARVIS_MODE`.

For normal use, set only:

```env
JARVIS_MODE=cloud
```

Every container, including Canvas, Memory, Intelligence, and Docs, uses this
startup mode and reports it as `startup_mode` from its health/status endpoint.

Use `JARVIS_SYNC_MODES="cloud local"` only if you want both tool databases synced on first bring-up while running one mode day-to-day.

### Ollama: local models vs Ollama Cloud

Ollama does not select Jarvis mode. The root `.env` value `JARVIS_MODE`
selects the config/database boundary; `LLM_PROVIDER=ollama` in that selected
config chooses Ollama as the chat backend.

| Docker mode | Config | Model variable | Ollama host |
|---|---|---|---|
| `local` | `config/local.env` | `OLLAMA_MODEL` (normal local model) | Host/LAN daemon, commonly `http://host.docker.internal:11434` |
| `cloud` | `config/cloud.env` | `OLLAMA_CLOUD_MODEL` (`*:cloud` or `*-cloud`) | Reachable daemon signed in with `ollama signin` |

Do not use `localhost:11434` for an Ollama daemon running on the Docker host;
inside a Jarvis container, localhost is the container. Cloud mode uses only the
hosts explicitly listed in `OLLAMA_BASE_URL` and does not silently append a
localhost fallback. When the mode ENV uses localhost for native Jarvis, set the
Docker-only endpoint in root `.env` instead:

```env
JARVIS_DOCKER_OLLAMA_BASE_URL=http://host.docker.internal:11434
```

This non-empty value overrides `OLLAMA_BASE_URL` inside every container. It is
used by Jarvis Embedding and all other daemon-backed Ollama paths. Multiple
intentional fallback hosts may be comma-separated. See
[Ollama in Jarvis](../ollama/README.md) for setup and diagnostics.

### Optional CPU Ollama service

If you do not already have a reachable Ollama daemon, include the opt-in
`docker-compose.ollama.yml` overlay. The base stack alone keeps the external
Ollama setup described above. The optional service uses the official
[`ollama/ollama` CPU image](https://docs.ollama.com/docker#cpu-only), pinned to
`0.40.12` by default; no GPU runtime or host Ollama installation is required.

After completing the normal config, API-key, UID/GID, and settings-file setup:

```bash
docker compose -f docker-compose.yml -f docker-compose.ollama.yml up -d --build
# Add --profile extras before up to include the optional UIs and task worker.
docker compose -f docker-compose.yml -f docker-compose.ollama.yml logs -f jarvis-ollama-init
docker compose -f docker-compose.yml -f docker-compose.ollama.yml ps -a
```

The overlay adds two services:

- `jarvis-ollama`: a CPU daemon on the private Compose network, with no published
  host port. Its `jarvis-ollama-models` named volume persists models across
  container recreation and ordinary `down` / `up` cycles.
- `jarvis-ollama-init`: a one-shot initializer using the Jarvis image, without
  config, credentials, or database mounts. It waits for Ollama, pulls
  `bigsk1/jarvis-embedding:bf16-v1` only when missing, verifies the canonical
  manifest digest, and checks that the model produces a finite, nonzero
  768-dimensional embedding. The nine ordinary Jarvis services wait for successful
  initialization before starting, including their initial Tool RAG sync.
  The optional workflow builder receives the selected daemon URL without this
  dependency, so its editor can open before the model is ready.

This dependency gate applies to Compose-managed `up` operations. Automatic
container restarts and `docker compose restart` do not rerun the one-shot gate;
Jarvis's existing runtime embedding checks still enforce the model identity.

An initializer exit code of zero is success. A failed download, wrong existing
model digest, or failed embedding probe stops startup; inspect its logs, correct
the cause, then repeat the same `up` command. Existing models are reused rather
than downloaded on each start. Initialization does not rebuild or change the
identity of existing database vectors. See the
[embedding artifact contract](../ollama/JARVIS_EMBEDDING_MODEL.md).

Selecting the overlay sets `http://jarvis-ollama:11434` as the Ollama endpoint for
every Jarvis container, taking precedence over native/LAN endpoints in `.env`
or the mode files. It also clears the embedding-only fallback URL in containers.
The mode files on the host remain unchanged. Omit the overlay to keep using your
external daemon. Do not point a container at its own `localhost` for this service.

The first download needs internet access and about 622 MB for the model weights,
plus the Ollama image and runtime overhead. Allow additional RAM and disk for
Ollama alongside the Jarvis services; CPU speed determines indexing latency.
Only the embedding model is automatic. Chat, helper, vision, TTS, and other
provider configuration still apply. For example, a cloud chat API can run with
this CPU embedding service; a local Ollama chat model needs a separate pull.

Keep both `-f` arguments on subsequent commands, including rebuilds and shutdown:

```bash
docker compose -f docker-compose.yml -f docker-compose.ollama.yml down
```

Do not add `--volumes` unless you intend to delete the downloaded models. With
the optional MCP overlay, append `-f docker-compose.mcp.yml` as the third file;
its existing socket/GID setup still applies. A Compose-based deployment platform
must likewise include both base and Ollama files. Published API/UI ports and
authentication are configured separately from the private Ollama service.

Optional root `.env` settings are listed in `docker.env.example`:
`JARVIS_DOCKER_OLLAMA_IMAGE` selects the image version, and
`JARVIS_OLLAMA_BOOTSTRAP_{READY,PULL,EMBED}_TIMEOUT_SECONDS` control the bounded
readiness, pull, and embedding requests (defaults: 120, 900, and 180 seconds).
Increase the pull timeout on a slow first download. After changing initializer
code, rebuild the Jarvis image before starting it again.

### Optional helper LLM

The helper model is not installed in the Jarvis image or pulled by the embedding
initializer. Pull it on the selected daemon first. For an external daemon:

```bash
ollama pull bigsk1/jarvis-helper:minicpm5-1b-q4_k_m-v3
```

For the optional Docker daemon, after it has started:

```bash
docker compose -f docker-compose.yml -f docker-compose.ollama.yml exec jarvis-ollama ollama pull bigsk1/jarvis-helper:minicpm5-1b-q4_k_m-v3
```

When `JARVIS_HELPER_LLM_BASE_URL` is unset, the helper uses the effective
`OLLAMA_BASE_URL`, including `JARVIS_DOCKER_OLLAMA_BASE_URL` when configured. A
dedicated helper URL in the mode ENV or root Docker ENV still takes precedence.

For a Docker-only endpoint or role selection, uncomment the
`JARVIS_DOCKER_*` helper values in root `.env`. Non-empty values override the
selected mode ENV inside containers. A typical host-Ollama setup is:

```env
JARVIS_DOCKER_STATUS_LLM_PROVIDER=helper
JARVIS_DOCKER_STASH_SUMMARIZE_LLM_PROVIDER=helper
```

Set `JARVIS_DOCKER_HELPER_LLM_BASE_URL` only when the helper intentionally uses
a different daemon from embeddings and the other Ollama paths.

Changing these runtime settings requires container recreation, not an image
rebuild:

```bash
docker compose up -d --force-recreate
```

### Tool profile

Compose uses `JARVIS_DOCKER_TOOL_PROFILE=docker` by default. The profile file **`skills/profiles/docker.json`** is git-tracked and baked into the image as a safe baseline for current container limitations.

For a hybrid setup where native wake word, CLI, and TUI should retain every tool, set:

```env
JARVIS_DOCKER_TOOL_PROFILE=default
```

Then use **Web UI Settings → Tools** to block Spotify, printer, host MCP, OpenCode, or other tools that do not yet work inside the Web UI container. The Web UI `tools.blocked` list applies only to Web UI chat; native terminal, TUI, and wake-word flows keep the full `default` tool surface.

This is a layered system:

1. `*.tool.json` provides the base enabled state.
2. `JARVIS_DOCKER_TOOL_PROFILE` selects a Tool RAG profile for the running stack.
3. Web UI `tools.blocked` removes tools only from Web UI requests.

The `docker` profile remains the safer choice when all requests execute inside containers. The `default` plus Web UI blocklist approach is useful for hybrid operation, but direct API/tool execution outside Web UI does not receive that Web UI-only blocklist.

### Personal tools

Compose automatically mounts `./skills/personal` at `/app/skills/personal` in
every Jarvis service, including when using the MCP override. No extra mount or
override file is needed. A fresh clone contains only the README and adds no
personal tools. Private files remain excluded from Git and the image build.

Put your scripts and `.tool.json` manifests directly in that folder. Docker
startup detects added, changed, or removed personal manifests and syncs Tool RAG
for the configured startup modes (`JARVIS_SYNC_MODES`, or `JARVIS_MODE` by
default). After editing personal tools, restart the stack so sync runs and the
running processes reload their registries:

```bash
docker compose restart
```

When first upgrading to this feature, rebuild and recreate the containers as
described above so they receive the new code and mount. Later personal-tool
edits do not require rebuilding unless you add dependencies to the image.
Normal profile and availability rules still apply; tools need their dependencies
and configuration inside the container. See the
[personal tools guide](../../skills/personal/README.md) for the manifest format.

### Optional Docker MCP tools

Brave Search and Fetch in `config/mcp-servers.json` are stdio MCP servers launched with `docker run`. The normal Jarvis image intentionally has neither the Docker CLI nor access to the host daemon. Use the opt-in Compose override to enable them:

Keep root `.env` set to `JARVIS_DOCKER_TOOL_PROFILE=docker`. The MCP override
changes only `jarvis-web` to `docker-mcp`; do not set `docker-mcp` as the
stack-wide profile because the API and other base services do not have the
Docker CLI or socket.

```bash
# Add the host Docker socket group to root .env (one time).
# Linux native shell:
printf 'JARVIS_DOCKER_SOCKET_GID=%s\n' \
  "$(stat -c '%g' /var/run/docker.sock)" >> .env
```

On **Windows (PowerShell)**, **macOS**, or any host without GNU `stat`, use the same socket path Compose mounts:

```powershell
$gid = docker run --rm -v /var/run/docker.sock:/var/run/docker.sock alpine stat -c '%g' /var/run/docker.sock
Add-Content -Path .env -Value "JARVIS_DOCKER_SOCKET_GID=$gid"
```

Optional on Windows with Docker Desktop’s WSL 2 backend: `wsl stat -c '%g' /var/run/docker.sock`

**Pull MCP sidecar images before first start.** Enabled stdio servers in `config/mcp-servers.json` use `docker run` from inside `jarvis-web`. Missing images are skipped during tool sync (logged as unavailable — same as disabled for Tool RAG). The Web UI still starts, but Docker init withholds its completed-sync marker so recreating `jarvis-web` retries Tool RAG sync after the images become available. Pull each image for enabled servers so discovery succeeds on first boot:

```bash
docker pull mcp/fetch
docker pull mcp/brave-search
# Add any other enabled server images from mcp-servers.json "args"
```

The MCP override sets `JARVIS_OVERRIDE_JARVIS_TOOL_PROFILE=docker` and `JARVIS_DEFER_TOOL_SYNC=1` on **all** Jarvis services. Only **`jarvis-web`** additionally gets the Docker CLI/socket mount and `docker-mcp` profile. Combine both compose files with **`--profile extras`** the same way as a normal bring-up.

```bash
# Build (jarvis-web uses the MCP image target; other services unchanged)
docker compose -f docker-compose.yml -f docker-compose.mcp.yml build

# APIs + all Web UIs (extras), no background daemons — same scope as the quick-start UIs-only command
docker compose -f docker-compose.yml -f docker-compose.mcp.yml --profile extras up -d \
  jarvis-api jarvis-web jarvis-canvas jarvis-memory jarvis-intelligence jarvis-docs

# Full stack including jarvis-services (reminders, scheduled tasks, self-healing) and jarvis-task-worker
docker compose -f docker-compose.yml -f docker-compose.mcp.yml --profile extras up -d

# Confirm Docker access and MCP discovery from jarvis-web
docker compose -f docker-compose.yml -f docker-compose.mcp.yml \
  exec -T jarvis-web docker version
docker compose -f docker-compose.yml -f docker-compose.mcp.yml \
  exec -T jarvis-web ./bin/test-mcp --discover
```

The override selects the tracked `docker-mcp` profile. It enables configured MCP tools while keeping host shell, SSH, Spotify, printer, phone, and OpenCode disabled. The base Compose file already mounts the full `config/` directory read-only, so server configuration changes do not require rebuilding the image; recreate `jarvis-web` after changing `config/mcp-servers.json`.

Remote MCP servers configured with `"type": "http"` or `"type": "sse"` do not need Docker socket access. Use a Compose service URL such as `http://my-mcp:PORT/mcp` for a server on `jarvis-net`, or `http://host.docker.internal:PORT/mcp` for a server running directly on the Docker host.

`/var/run/docker.sock` is effectively root-level control of the Docker host. Use this only on a trusted single-user machine with MCP images you trust. The socket is mounted only into `jarvis-web`; the API, background daemons, and other UIs do not receive it. Ordinary `docker compose up` remains socket-free.

To return to the standard image and profile:

```bash
docker compose up -d --build --force-recreate jarvis-web
```

---

## Native install vs Docker

### Reminder and alert speech

Docker sets `JARVIS_DEPLOYMENT=docker`. Jarvis Web forwards proactive reminder
and alert events to browser TTS only in that deployment mode, because the
container normally cannot play through the host speaker. Keep the Web tab open,
enable its audio control, and interact with the tab once if the browser blocks
autoplay.

Native installs keep the existing background-daemon → host-speaker path and do
not repeat proactive speech in the browser. This avoids double audio in hybrid
setups. See [MAC-WINDOWS.md](MAC-WINDOWS.md#proactive-speech-reminders-and-alerts)
for browser caveats and safe test requests.

**Before starting Docker**, stop native Jarvis:

```bash
./bin/start --stop
./bin/jarvis-services --stop
```

**Do not** run the native watchdog cron while Docker is up. If you installed it from the install guide, comment it out:

```bash
crontab -e
# */5 * * * * $HOME/jarvis-voice/bin/watchdog-services.sh >> ...
```

Docker manages its own `logs/docker/*.pid` files. The native watchdog skips recovery when it detects a running services container. If cron cannot see Docker and a native supervisor PID from this boot remains, cron can start duplicate host workers.

---

## API authentication (`JARVIS_DOCKER_API_AUTH`)

Docker defaults API authentication to **on**, independently of native settings:

```yaml
JARVIS_OVERRIDE_JARVIS_API_AUTH: "${JARVIS_DOCKER_API_AUTH:-true}"
```

Set your own nonblank `JARVIS_API_KEY` in the selected `config/cloud.env` or
`config/local.env`. The Docker API entrypoint refuses to start without it when
authentication is enabled, including when initialization is skipped. The example
placeholder is also rejected. The key stays in the read-only config mount; do
not put it in root `.env` or the image. If both cloud and local mode files are
configured, use the same `JARVIS_API_KEY` in both: this stack has one API server,
whose authentication identity is fixed by its startup mode.

The Compose override wins over the mode's `JARVIS_API_AUTH`. Existing root `.env`
files with `JARVIS_DOCKER_API_AUTH=false` retain their explicit opt-out. For local
testing without API authentication, set that value deliberately and recreate
containers. Native defaults are unchanged. This setting covers FastAPI; Web UI
login and reverse-proxy access rules remain separate.

Internal services (`jarvis-web`, background daemons) already call the API with `get_internal_api_headers()` and send `Authorization: Bearer …` when auth is on.

Health/status and the existing documentation/metrics routes remain public, and
requests originating inside the API container on loopback retain the existing
local trust rule. Ordinary browser API traffic proxied through `jarvis-web`
uses server-side authentication headers. Host-port forwarding may appear as a
bridge address to the API, so host scripts should send
`Authorization: Bearer YOUR_JARVIS_API_KEY` for protected routes too. Missing
credentials return 401; incorrect credentials return 403.

The API host port remains bound to `127.0.0.1` by default. A public HTTPS or remote
webhook deployment needs an intentionally configured reverse proxy and API token;
turning this flag on does not publish a new route.

---

## Services and restart policy

Long-running services use `restart: unless-stopped`. The optional Ollama
initializer is a one-shot service with no automatic restart. If Docker is
running, you intend the stack to stay up; stop with `docker compose down` when
you are done (retain any overlay `-f` arguments).

| Compose service | Role |
|---------------|------|
| `jarvis-api` | FastAPI, webhooks, workflows |
| `jarvis-web` | Main chat UI |
| `jarvis-canvas` | Canvas viewer |
| `jarvis-services` | Reminder, follow-up, scheduled tasks, self-healing, optional ntfy delivery (foreground wrapper) |
| `jarvis-memory` | Memory browser (extras) |
| `jarvis-intelligence` | Intelligence dashboard (extras) |
| `jarvis-docs` | Docs reader (extras) |
| `jarvis-workflows` | Optional workflow builder (workflows profile only) |
| `jarvis-task-worker` | Long-running Web tool jobs (extras or background-tasks profile) |

Background daemons run inside the `jarvis-services` container. Self-healing **does not** use host-style PID restart loops in Docker (`JARVIS_DEPLOYMENT=docker` disables that). Container restart policy handles crashes.

---

## Shell and CLI commands inside Docker

The image contains the repository source under `/app`, so you can start additional shell or CLI processes alongside the running Python server:

```bash
# Interactive shell in the running Web UI container
docker compose exec -it jarvis-web bash

# Inspect the active tool profile
docker compose exec -T jarvis-web ./bin/manage-tools.py profile show

# Run the full CLI in the existing container (answer-only by default)
docker compose exec -T jarvis-web ./bin/jarvis-cli "What reminders are pending?"

# Agent-facing JSON; -T keeps stdout free of terminal formatting
docker compose exec -T jarvis-web ./bin/jarvis-cli \
  "What reminders are pending?" --json --no-context

# Or use a temporary one-off container with the same mounts and network
docker compose run --rm --no-deps jarvis-web \
  ./bin/jarvis-cli "Summarize today's alerts"
```

The prompt may display `I have no name!@<container-id>`. Compose runs the container with your numeric host UID/GID so bind-mounted files keep correct ownership, but that UID usually has no matching name in the image's `/etc/passwd`. It is harmless; commands still run as the intended numeric user and `HOME` is set to `/tmp`.

`jarvis-dashboard` is still primarily native-oriented: it expects tmux and localhost-managed services, while Docker services use Compose DNS and separate containers. Run the dashboard natively for now; ordinary Jarvis CLI commands can run either natively or through `docker compose exec/run`.

The CLI uses the image's configured production `JARVIS_VENV=/opt/venv`.
Rebuild the image after pulling changes that add/update the launcher. See the
[CLI guide and agent skill](../../jarvis-cli/README.md) for stdin, diagnostics,
exit codes and structured job/file outputs.

---

## Hybrid: Docker Web UI + native voice/CLI

1. Keep Docker stack running for UIs and API.
2. Run wake word or CLI on the host against the same repo (`./data` is shared).
3. Keep native tmux API/web/canvas **stopped** to avoid port conflicts.
4. Native wake/CLI talks to `http://127.0.0.1:8880` — works with API localhost bind.
5. Set `JARVIS_DOCKER_TOOL_PROFILE=default` if native flows need all tools, then block container-incompatible tools in Web UI Settings.

---

## Troubleshooting

**`web_config.json` bind source does not exist**

Compose refuses to start `jarvis-web` until the host file exists (`create_host_path: false` on that bind). Copy the example before the first `docker compose up`:

```bash
cp -n jarvis-web/config/web_config.json.example jarvis-web/config/web_config.json
```

If an older bring-up created `jarvis-web/config/web_config.json` as a **directory**, stop the stack, remove that directory, copy the example file above, then rerun `docker compose up -d`. A directory mount lets the Web UI start but Settings saves fail with HTTP 500.

**Permission denied on startup (`jarvis-web/data/uploads`)**

Fixed in current entrypoint — rebuild the image. Only the web service creates the uploads path.

**TTS: “scheduler crashed, restarting…”**

Usually native watchdog or host daemons still running. Run `./bin/jarvis-services --stop`, kill stragglers, comment out watchdog cron, clear stale `logs/*.pid` (not `logs/docker/`).

**UI works from host IP but not `:5003` / extras**

Ensure extras profile is up: `docker compose --profile extras ps`.

**Files owned by root in `./data` or `./logs`**

Set `JARVIS_DOCKER_UID` / `JARVIS_DOCKER_GID` in `.env` to your host user (`id -u` / `id -g`).

---

## Related docs

- [MAC-WINDOWS.md](MAC-WINDOWS.md) - experimental Docker Desktop setup for macOS, PowerShell, and Command Prompt
- [INSTALL_GUIDE.md](../INSTALL_GUIDE.md) — full native install (watchdog cron notes)
- [DOCKER_PLANNING.md](../archive/docker/DOCKER_PLANNING.md) — design, auth matrix, MCP, TTS/mic TLS
- [skills/README.md](../../skills/README.md) — tool profiles
- [SECURITY_HARDENING.md](../SECURITY_HARDENING.md) — `JARVIS_API_AUTH` behavior
