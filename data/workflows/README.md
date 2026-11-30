# Workflow definitions (`data/workflows/`)

JSON files here are **deterministic pipelines**: fixed tool order, optional LLM only for `llm_prompt` / validation / branching. The orchestrator loads `*.json`, matches **explicit** triggers like `/note`, resolves **variables**, substitutes **`${...}`** in params, runs **steps** in order.

Use this document as the **format contract** when authoring or editing workflows (humans and agents). Implementation details live in `orchestrator/pipeline_executor.py` (`_extract_workflow_variables`, `_resolve_params`) and `orchestrator/workflow_loader.py`.

Private workflows can live in `data/workflows/personal/*.json`. That folder is gitignored for JSON workflow files, but loaded by the same workflow APIs and scheduler. Personal workflows with the same `id` as a shared workflow override the shared definition locally.

The optional [visual workflow builder](../../docs/WORKFLOW_BUILDER.md) creates
private drafts and publishes only personal recipes. Its reserved
`builder_policy_version: 1` field makes the shared executor enforce managed
recipe validation, environment restrictions, current Web/mode tool blocks, and
interactive approval requirements across every execution entrypoint. Legacy
filesystem recipes without that field retain their existing behavior. Upgrade
and restart all workflow executors before publishing managed recipes.
The publish review can explicitly authorize named tools for unattended runs of
that exact recipe revision. The server-owned `builder_unattended_approval`
records the recipe hash and tool names; recipe edits invalidate it. It does not
change global tool permissions, blocked tools, or mode availability. Without
this choice, managed recipes containing approval-required steps need the
builder's interactive approval channel, including when those steps are optional.

### GitHub AI Radar discovery and history

`/github_ai_radar` uses Brave for broad recent signals and optional
`tavily_search` for independent GitHub/Hugging Face project discovery. Tavily
uses one basic search per run when enabled and configured; it can consume
credits. Its repository pass does not require publication dates, because
undated project pages would be excluded. Results are discovery leads; dates
and current star-growth claims still need evidence. YouTube uses its own
search binding and this-week upload filter, so it cannot replace web crawl
inputs.

The workflow saves a fresh brief **without prior Canvas content**, then
separately summarizes dated history. Canvas receives a deterministic
concatenation of these two files; the history model cannot rewrite the fresh
brief. Existing pages use two model calls per run, initial creation uses one.
The main view contains short takeaways, a project table and an optional recent
video. Evidence/caveats/sources and older runs use closed **Advanced details**
and **Recent history** sections. See the [Canvas markup example](../../jarvis-canvas/README.md#collapsible-details-in-a-page).

The prompt favors supplied primary repository/release URLs and avoids counting
forked digests as independent evidence. This is editorial guidance, not an
automatic GitHub parent/source metadata check; URLs are never repaired by
guessing upstream owners or issue numbers. Unavailable optional searches are
skipped through normal workflow availability rules.

### RSS digest

`/rss_digest daily_tech` reads the named private profile from
`config/rss_feeds.yaml`, shortlists fresh candidate IDs with one model call,
optionally reads selected incomplete articles with Tavily Extract in plain-text
format, and writes a concise complete Canvas
page with a second model call. The profile's exact Canvas title is reused on
later runs. Acknowledgment follows verified publication; no-new results keep
the existing page, and no recurring task is installed automatically. See
[RSS setup, coverage and state](../../docs/RSS_FEEDS.md). Input limits apply
per dataset, not to the total combined model prompt.

### Radar delivery history and watch health

Both upcoming radars use the active mode's `JARVIS_MEDIA_ORIGINAL_LANGUAGE`
setting during TMDB discovery. Set it to `en` for original-English picks.
The same preference applies to interactive movie and TV recommendations,
including Trakt recommendations. If no eligible pick remains, the radar's
discovery validation stops the run before Canvas or email.

The movie and TV radar recipes call `watch_state` through the normal workflow
executor. Each uses one permanent sent-ID ledger, shared across cloud/local
mode and all requested genres, under `upcoming_movie_radar` or
`upcoming_tv_radar`. `radar_history` returns `handled_ids` for TMDB discovery
exclusions; this means **previously emailed**, not merely observed or displayed.
The ten discovery candidates are never committed as a sent batch.

TMDB discovery currently accepts at most 500 excluded IDs. If a radar's permanent
sent history exceeds that input limit, the required history step stops before
discovery or email and reports the limit. It preserves the complete ledger rather
than truncating or resetting it; inspection remains available through paged
`watch_state handled` reads. The blocked check becomes a watch-health error;
a later successful check clears it without clearing sent history.

The reviewed migration helper imports numeric JSON-entry names from the matching
legacy Stash space, using the configured Stash root. Imports are idempotent and
recheck that exact legacy space so a late write from an older mode is not lost.
The helper accepts neither arbitrary paths nor arbitrary Stash spaces. Keep the
legacy history available while older processes may still write to it.

After Canvas succeeds, email remains optional. `record_delivery` records only
the selected TMDB ID when the email call succeeds and returns `status: sent`.
Its receipt contains the returned email data and its destination is the actual
returned recipient, which may differ from a configured contact alias. Canvas-only,
failed, and queued-email runs do not advance sent history. If recording fails
after email was sent, the workflow aborts with a **do not rerun** warning; repair
the acknowledgement before sending again. These ledgers preserve ever-emailed
identities independently from bounded recent comparison history.

`/jarvis_self_check` also reads watch health and adds a deterministic Watch State
section to its existing Canvas page. No registered watches is healthy; pending
deliveries without recorded failures are informational. Stale watches, errors,
parked deliveries, or an executed health check that fails produce a separate medium-severity alert with
immediate speech disabled, after Canvas is saved. Existing host-health thresholds
and alerts retain their behavior. The two on-demand radar ledgers have staleness
disabled rather than being treated as failed scheduled monitors.
New generic watches also default to no stale alerts; specify a positive
`stale_after_seconds` only when they have an expected checking schedule.

If the active profile or request disables the optional watch tool, self-check
reports Watch State as unavailable and skips that check without a watch alert.
A watch read that actually runs and fails still produces the unavailable-check
alert; neither case claims the watches are healthy.

---

## Top-level object (required shape)

| Field | Type | Notes |
|--------|------|--------|
| `id` | string | Unique workflow id; required or file is skipped. |
| `steps` | array | Non-empty; each step is an object with at least `step` (int), `tool` (string). |
| `enabled` | boolean | If `false`, loader ignores the file. Default treated as true when missing. |
| `name` | string | Display / documentation. |
| `description` | string | Display / documentation. |
| `version` | string | Optional; informational. |
| `allow_workflow_tool` | boolean | Optional; defaults to `true`. Set `false` to block Jarvis from discovering, describing, or running this recipe through the autonomous `workflow` meta-tool while preserving explicit commands, API execution, and scheduled tasks. |
| `triggers` | object | At minimum use `explicit`: list of command strings (e.g. `"/archive"`). |
| `variables` | object | Optional; see **Variables** below. |
| `workflow_llm_options` | object | Optional temporary options for the normal provider used by workflow-internal LLM calls. It does not select the dedicated Jarvis Helper provider. |
| `success_speech` | string | Resolved with `${variables}` when workflow completes. |
| `abort_speech` | string | Optional; used when workflow aborts. |

**Triggers:** Production matching is **explicit-only** by default (slash commands). `patterns` / `keywords` exist in the schema but are not the normal path; prefer `explicit`. Give each workflow one canonical command in `explicit`. That command may be a short, memorable name rather than the full workflow id. The loader still supports additional entries for deliberate, temporary backward compatibility after a command rename, but aliases should not be added as general shortcuts. Matching is exact prefix (`startswith`) with no hyphen/underscore normalization.

Normal orchestration can also discover workflows through the compact
`workflow(search|describe|run)` meta-tool. This does not enable keyword/pattern
trigger matching: the meta-tool searches workflow metadata, returns only
currently runnable recipes, and requires an exact workflow id for execution.
Shared and `personal/` workflows participate equally, including personal
same-id overrides.

Disabling the `workflow` tool in its manifest, the active tool profile, or the
Web blocked-tools list disables this **autonomous meta-tool path** for that
surface. It does not disable direct slash commands or scheduled workflow tasks.

For a per-workflow boundary, set top-level `"allow_workflow_tool": false`.
The recipe remains enabled for deliberate execution through an explicit slash
command, the workflow API, or a scheduled task, but the `workflow` meta-tool
will not return it from search and will reject exact describe/run attempts.
This is appropriate for personal or side-effecting recipes that Jarvis should
never choose on its own.

## Execution and context boundary

Literal `params.provider` selections in reviewed `generate_image`,
`generate_video`, or `generate_music` steps run in a temporary configuration
scope, like an explicit media-modal choice. They do not change the saved default.
Model-filled parameters and `${...}` provider substitutions do not create this
scope. `/heygen_intro` demonstrates an explicitly selected optional provider and
a Stash image-to-video handoff; see [HeyGen](../../docs/HEYGEN.md).

If a required HeyGen step fails after submission, the abort response and Web
failure card retain validated native video IDs, job kind, and request/receipt
handles. Use `heygen` status or collect for that existing video. If only a
request receipt is available, inspect it before another submission; no video ID
is invented. Rerunning the workflow starts new paid work rather than recovering
the earlier request.
For an aborted `for_each` step, speech identifies up to five failed items with
validated recovery handles; every remaining handle stays on its own item card.
Successful items are excluded from that failure summary.

For autonomous `workflow(run)` execution, a workflow can be understood as a
**bounded sub-agent**: the parent router LLM selects the recipe, then
`PipelineExecutor` runs its deterministic step order. The analogy stops there;
the workflow is not an open-ended agent choosing arbitrary tools.

Workflow `llm_prompt`, validation, branching, and completion-speech helpers use
workflow-scoped prompts and variables. Their complete prompts and outputs are
not automatically added to the parent router LLM's context. When the workflow
finishes, the parent receives a bounded result containing completion state,
step previews, and artifact handles. Provider-native continuation preserves
that parent call/result chain, but it does not expose unreturned helper state or
the contents of Canvas/Stash side effects.

In particular, Canvas `create` normally returns page metadata rather than the
saved Markdown body, and Stash `save` normally returns a reference rather than
the stored file. The parent may make a later read-only Canvas/Stash call when it
needs to inspect, quote, summarize, or verify the artifact. Such a read is not
a rerun of the workflow or a repeat of its create/save action. If the user only
needs completion confirmation, the parent can answer from the workflow result
without reading the artifact.

This parent-resume model applies to the autonomous meta-tool path. Explicit
slash commands, API execution, and scheduled runs may return the workflow's
success response directly without a parent routing turn.

---

## Runtime mode and shared artifacts

Workflow JSON is normally **mode-neutral**. A workflow does not need separate
cloud/local files unless the actual step behavior is different. It runs in the
mode of the Jarvis process or request that executed it.

Mode-aware tools should label the source they used when output is saved for
humans. For example, `/memory_scan` scans the active memory DB:

- cloud mode: `data/jarvis_memory.db`
- local mode: `data/jarvis_memory_local.db`

If the Web UI/API session is switched to local and `/memory_scan` runs, the
workflow should save a Canvas report that says it scanned the local memory DB.
If it runs in cloud mode, the report should say cloud memory DB.

Shared artifact surfaces are not split by cloud/local mode by default:

- Canvas pages are shared under `data/canvas/*.json`. The Canvas server has a
  startup mode for config, auth, URLs, and health reporting, but page storage is
  mode-agnostic.
- Stash uses one root from `STASH_DIR`, normally `data/stash`. If `STASH_DIR`
  is intentionally pointed somewhere else, all stash readers and writers should
  resolve that same root.
- Docs and workflow JSON files are repo files, not mode-scoped data stores.

Authoring rule: when a workflow reads mode-scoped data such as memory,
intelligence, or provider-specific runtime config, include the mode/source/path
in the tool result and in any saved Canvas or stash report. Do not create
duplicate workflow files just to rename cloud vs local output.

---

## Variables (exact formats)

After load, the runtime always has at least: `query`, `topic`, `content` (same as `topic`), `workflow_id`, `timestamp` (ISO-8601 for document metadata), and `filename_timestamp` (`YYYYMMDD-HHMMSS` for filesystem-safe artifact names). Your `variables` block **adds or overrides** named keys used as `${name}` in steps.

### 1. Static primitives

Any JSON string, number, or boolean is copied as-is:

```json
"variables": {
  "timeout_seconds": 30,
  "dry_run": false,
  "label": "example-label"
}
```

Use this for **non-sensitive defaults** that are not user- or deployment-specific.

### 2. From the user query (`from`: `"query"`)

Object form:

```json
"variables": {
  "topic": { "from": "query", "extract": "main_subject" },
  "url": { "from": "query", "extract": "url" },
  "stash_ref": { "from": "query", "extract": "stash_ref", "default": "" },
  "attachment_filename": { "from": "query", "extract": "attachment_filename", "default": "" },
  "host": { "from": "query", "extract": "main_subject", "default": "vps2" }
}
```

Query extraction supports `main_subject`, `url`, `http_url`, `stash_ref`,
`attachment_filename`, `short_title`, `first_words` (with optional `max_words`,
default `4`), and `location_date_context`. `stash_ref` accepts a direct
`stash://...` value or the structured stash reference included with a Web
attachment.

Supported **`extract`** values:

| `extract` | Meaning |
|-----------|---------|
| `main_subject` | Text after the command (the routed “topic”). |
| `url` | First explicit HTTP(S) URL or bare domain in the topic, excluding attachment metadata and Stash references. |
| `http_url` | First explicit HTTP(S) URL outside attachment metadata. Use for downloads when filenames and bare domains would be ambiguous. |
| `stash_ref` | First `stash://space_id/file_id` reference in the topic or structured Web attachment context. |
| `attachment_filename` | `Filename:` value from a Web attachment context block or `attachment_filename=...` in a workflow call. |
| `short_title` | Short title derived from topic (may use LLM where configured). |
| `first_words` | First `max_words` words from topic, joined with `_` (see `max_words`, default 4). |
| `location_date_context` | Reusable nested planning context containing an explicit location, normalized optional target date, and their sources. Default-location fallback and forecast-window fields are opt-in. |

If extraction yields empty and **`default`** is set, `default` is used.

For a reusable location/date context, keep the result nested instead of
injecting workflow-specific top-level variables:

```json
"variables": {
  "planning_context": {
    "from": "query",
    "extract": "location_date_context",
    "allow_default_location": true,
    "forecast_horizon_days": 10
  }
}
```

Use `${planning_context.location}`, `${planning_context.location_source}`,
`${planning_context.target_date}`, and `${planning_context.target_date_source}`
in later steps. When `forecast_horizon_days` is present, the context also
contains `forecast_eligible`, `forecast_skip_reason`, `forecast_window_start`,
`forecast_window_end`, and the bounded `forecast_horizon_days` value. The
forecast horizon is clamped to the weather tool's supported 1–10 day range.

`allow_default_location` defaults to `false`. Set it to JSON boolean `true`
only when the recipe is intentionally allowed to fall back to the active
mode's `JARVIS_DEFAULT_LOCATION`, then `JARVIS_DEFAULT_POSTAL_CODE`. Workflows
that require an explicit destination should omit it. Omitting
`forecast_horizon_days` keeps the helper reusable for non-weather workflows and
returns only location/date context fields.

### 3. From environment (`from`: `"env"`)

Reads **`os.environ`** at run time (values come from `config/cloud.env`, `config/local.env`, or the shell, depending on how Jarvis is started):

```json
"variables": {
  "location": {
    "from": "env",
    "key": "JARVIS_DEFAULT_LOCATION",
    "default": "City, Region"
  }
}
```

**Portable workflows:** For **default city/region** used by weather and similar tools, prefer this pattern with **`JARVIS_DEFAULT_LOCATION`** so forks set their own value in env—not a hardcoded city in JSON. Replace `"City, Region"` with whatever safe fallback you want when the env var is unset.

Optional: `key` defaults to the variable name if omitted (`"location": { "from": "env" }` uses env var `location`—usually you want an explicit `key`).

### 4. Static inline (`from`: `"static"`)

```json
"variables": {
  "mode": { "from": "static", "value": "summarize" }
}
```

### 5. Transforms (second pass; `from` references another variable)

The orchestrator runs a **second pass** for entries that have **`transform`**. Then **`from`** must be the name of another variable already resolved (often another key in the same `variables` block):

```json
"variables": {
  "url": { "from": "query", "extract": "url" },
  "url_domain": { "from": "url", "transform": "domain", "default": "unknown" }
}
```

Supported **`transform`** values: `domain`, `lowercase`, `uppercase`, `strip`,
and `kebab` (lowercase words joined by `-`).

---

## Substitutions in steps (`${…}`)

- `${var}` — simple variable.
- `${nested.path}` — dotted lookup into the variables dict (e.g. fields merged from tool results).
- `${arr[0]}` — list index lookup.
- `${nested.list[0].field}` — indexed lookup inside a dotted path.
- `${arr[:N]}` — slice notation for arrays.

Resolve rules and templating: see `_resolve_variable` / `_resolve_template_string` in `orchestrator/pipeline_executor.py`.

Bracket syntax is only special inside workflow variable expressions such as `${results[0].url}` and `extract` paths such as `results[0].url`. Literal markdown/text sent to tools or Canvas is not parsed as a path just because it contains brackets or parentheses.

---

## Steps (minimal expectations)

Each step typically includes:

- `step` — integer order.
- `tool` — registered tool name.
- `action` — for multi-action tools (e.g. `stash`, `canvas`).
- `params` — object; values may contain `${variables}` strings.
- `extract` — maps **new variable names** to paths under **`result.data`** (paths must **not** use a `data.` prefix).
- `output_var` — optional; stores step output under that variable name. If a built-in transform creates a workflow-friendly value with the same name, that value is preserved instead of being overwritten by the raw payload.
- `search_output_var` — optional; selects the normalized `{urls, data}` binding for a search step instead of the legacy shared `search_results`. Use separate names for web, secondary-engine and video searches so one cannot replace another's crawl inputs. An explicit binding is cleared to empty URLs when a successful search has no results; it does not promote a failed search to success without URLs.
- `validation.min_urls` — optional for `heuristic` validation (or `validation.heuristic.min_urls` for `hybrid`); requires at least that many URLs from the search URL extractor. Use it on a required search that feeds a crawl, because `min_results` alone can accept rows containing only titles. Omit it to keep existing validation behavior.
- `validation.llm_backend: "decisions"` lets an `llm` or `hybrid` validator use the active mode's Decisions provider. Hybrid validation applies its heuristic checks first. Scores from 0.80 up accept the result, and scores up to 0.20 reject it. Set `validation.decisions_prompt` for criteria tuned to the predicate, or omit it to use `validation.llm_prompt` for both models. The chat validator uses `validation.llm_prompt` when a score is uncertain, the provider fails, or Decisions is disabled. See [Decisions](../../docs/DECISIONS.md).
- `for_each` — repeats a step over an array such as `${search_results.urls[:5]}`; a text value must be one complete `${...}` expression. The object form `{"merge": ["${search_results.urls[:5]}", "${news_search_results.urls[:5]}"]}` merges several candidate lists in turn (first of each, then second of each) and drops repeated URLs; each entry must be one `${...}` expression, and a reference to a list an optional step did not produce is ignored. In the Workflow Builder, type either the bare expression or the JSON object. A plain JSON list remains a literal list of items.
- `retry.max_attempts` — when explicitly set on a `for_each` step, caps the number of input items attempted; the workflow-wide `max_total_retries` still caps accumulated failed attempts.
- `required_success_count` — for a `for_each` producer, stop after this many successful/validated results (default `1`).
- `process_all` — for a `for_each` consumer, process every input item instead of stopping after one success.
- `validated_output_var` — stores the successful/validated outputs from a `for_each` producer under an explicit semantic variable such as `validated_articles`.
- `prompt_guard_on_detect` — on a single step with `required: false`, `"skip_step"` drops a result Prompt Guard withheld and continues without that step's output; the incident is still recorded and reported. On a `for_each` step, `"skip_item"` drops an item whose returned content Prompt Guard withheld and continues with the remaining items. The default, `"stop"`, ends the workflow at the first detection; a non-loop step stops unless it uses `"skip_step"`. A skipped item counts as a failed attempt for `retry.max_attempts`, `max_total_retries`, `required_success_count`, and `on_all_fail`. Withheld content never reaches `validated_output_var`; the neutral receipt stays in `output_var`. A completed run reports the incident identifiers in `data.prompt_guard_withheld`, sets `degraded: true`, and appends a speech note. When skips leave the loop below its target and the loop policy aborts, the abort keeps the terminal Prompt Guard facts. A page already withheld in the run is not fetched again by any `skip_item` loop: the item reuses the original receipt, keeps its index, is neither counted nor stopped by attempt and retry budgets (they limit new tool calls), and carries the original incident into an abort. Notices count each withheld page once. See [Prompt Guard in workflows](../../docs/PROMPT_GUARD.md#workflows-and-article-readers).
- `set_variables_on_success` — assigns variables after a successful single step with an explicit `output_var`, or once after a successful whole `for_each` loop; see the rules below.
- `required` — default true. If explicitly false, an unavailable tool does not
  block workflow admission: the step is recorded as skipped and the run is
  marked degraded. If the available tool executes and fails, behavior depends
  on `on_fail`.
- `on_fail` — e.g. `"continue"` for optional steps.
- `llm_prompt` — optional; LLM fills params (uses tokens).
- For generated Stash text, set `params.name` explicitly; the LLM filler writes
  `text` and preserves that resolved filename. Give separate artifacts distinct
  names, and use `on_conflict: "version"` when retaining earlier copies is intended.
- A shrinking Canvas update can publish a deterministic full-page template or
  a validated full-page Stash brief read earlier in the workflow. The authoring
  checker recognizes a required text save with heading validation, followed
  by a required text read, when its content is the update's leading variable.
- `llm_variable_max_chars` — optional per-step cap for each structured `${...}` value inserted into `llm_prompt`; defaults to `3000` and is clamped to `500`–`50000`. Raise it only for bounded inputs whose complete rows must reach the helper model.
- Workflow-level `disable_server_side_tools` — optional boolean; when true, workflow LLM helper calls for `llm_prompt`, validation, branching, or completion speech run without provider-native search/tools. Explicit workflow steps such as Brave search, crawl, or other Jarvis tools still run normally.

Before any execution surface runs the recipe, every required step tool must
exist in the effective active-mode registry and must not be excluded for that
surface. Conditional steps remain required unless they explicitly set
`"required": false`. A manifest-disabled, profile-disabled,
configuration-unavailable, or Web/request-blocked optional tool is skipped
without being called; the workflow result reports `degraded: true` and lists it
under `optional_tools_skipped`, and completion speech names the skipped tools.
Required tools remain strict, workflows never
force-enable or substitute tools, and recursive steps with `"tool": "workflow"`
are always rejected. If one tool appears in both required and optional steps,
it remains required.

Authoritative step recipes and tool return shapes: **[AGENTS.md](AGENTS.md)**.

### Variables after success

For a single step, `set_variables_on_success` applies only when the step succeeds
and has an explicit `output_var`. For a `for_each` step, the assignments run once
after the whole loop succeeds, after its output list and any named
`validated_output_var` have been stored. Assignments can reference these results
with `${...}`. The output list uses `output_var`, or `stepN_results` when omitted,
where `N` is the step number.

Loop success follows `required_success_count` (default `1`), or requires every
input item to succeed when `process_all: true`. Only successful results that
pass any configured validation count. An empty `process_all` loop succeeds with
zero of zero items; an empty loop using the default required count does not.

If the loop falls below its required count but continues, the assignments do
not run. Aborted or cancelled loops do not apply them either.

---

## Authoring checklist (agents)

1. Valid JSON only—no `//` comments inside JSON files.
2. Include **`id`** and a non-empty **`steps`** array or the loader skips the file.
3. Use **`extract`** paths relative to tool **`data`** (never prefix with `data.`).
4. On validated `for_each` source steps, set **`validated_output_var`** explicitly; do not rely on tool-specific compatibility behavior.
5. When a later `for_each` step must save/process every validated result, set **`process_all: true`**.
6. For **`llm_prompt`** steps that produce user-visible markdown, instruct the model to emit **real values**, not literal `${var}` text.
7. Prefer **`JARVIS_DEFAULT_LOCATION`** (env-backed `variables`) for default geography instead of embedding a specific city in shared workflow JSON.
8. Set workflow-level **`disable_server_side_tools: true`** when deterministic source/tool steps already provide the facts and `llm_prompt` should only extract or synthesize from workflow variables.
9. For a single search → crawl workflow, **`output_var: "search_results"`** exposes `${search_results.urls[:N]}`. For multiple searches, give each step its own **`search_output_var`** and crawl that binding; `output_var` may use the same name for the normalized shape or a separate name for the raw payload.
10. For single URL crawl workflows, use **`output_var: "article"`** when later steps need `${article.content}`, `${article.url}`, or `${article.title}`.
11. For mode-scoped data such as memory or intelligence, expose the active mode/source in the workflow output and in saved Canvas/stash reports.
12. Assume autonomous foreground execution may select the recipe: keep `name`, `description`, explicit triggers, and query-derived variables clear enough for compact metadata search.
13. Set `"allow_workflow_tool": false` when the recipe must remain explicit, API-only, or scheduled-only—especially for personal workflows with sensitive side effects.
14. Make side effects and repeat behavior safe. Autonomous orchestration permits only one started workflow run per request, but scheduled or later explicit runs are independent.
15. Give downstream prompts and artifact steps truthful defaults for values
    produced by optional tools, because an unavailable optional tool can be
    skipped before execution.

---

## Quick Start

1. Add a new `something.json` under this folder.
2. Copy an existing workflow closest to your use case, then edit **`id`**, **`triggers.explicit`**, **`variables`**, **`steps`**.
3. Set **`enabled`: true**.
4. Run via CLI or Web UI using the explicit command.

You can also ask Jarvis normally and let the enabled `workflow` meta-tool find
the recipe. That path waits for completion and returns the workflow result to
the same orchestration turn; it is not a durable background run.

---

## Minimal skeleton (copy and rename)

```json
{
  "id": "example_pipeline",
  "name": "Example pipeline",
  "description": "Replace with real description",
  "version": "1.0",
  "enabled": true,
  "triggers": {
    "explicit": ["/example"],
    "patterns": [],
    "keywords": []
  },
  "variables": {
    "subject": { "from": "query", "extract": "main_subject" },
    "location": {
      "from": "env",
      "key": "JARVIS_DEFAULT_LOCATION",
      "default": "City, Region"
    }
  },
  "steps": [
    {
      "step": 1,
      "tool": "get_time",
      "params": {},
      "required": true,
      "description": "Example step"
    }
  ],
  "success_speech": "Done with ${subject}.",
  "abort_speech": "Example workflow aborted."
}
```

---

## Current workflows

| File | Command | Description |
|------|---------|-------------|
| `bookmark_search.json` | `* <query>` | Search Firefox bookmarks using the same prefix as the Firefox address bar |
| `buying_brief.json` | `/buying_brief <product>` | Compare Google Shopping Light, Amazon, and eBay results with configured localization, optional Stash evidence, and a Canvas recommendation |
| `craft_meme_maker.json` | `/craft_meme_maker [caption or theme]` | One uploaded/Stash photo → vision-written caption → PhotoCraft PNG with editable text, optional Canvas page; upload with **Save to Stash**; [usage and video ideas](../../jarvis-craft-tools/README.md#craft-meme-workflow-and-video-ideas) |
| `craft_meme_trailer.json` | `/craft_meme_trailer [theme or punchline]` | One photo → EffectCraft PNG title cards → silent 10-second FilmCraft MP4 with timed caption and editable timeline; optional Canvas links; [usage](../../jarvis-craft-tools/README.md#dramatic-meme-trailer) |
| `crypto_market_report.json` | `/crypto [coins]` | Crypto prices with canvas report |
| `daily_status.json` | `/status` | Weather, crypto (7d charts on Canvas), stocks, alerts, system health dashboard |
| `daily_status_visual.json` | `/status_visual` | Same as `/status` (including crypto charts) plus `generate_image` and dashboard image at top of Canvas |
| `deep_dive.json` | `/deep_dive <url>` | Screenshot + crawl + comprehensive canvas analysis with pros/cons and links |
| `deep_research.json` | `/research <topic>` | Multi-source research with validation |
| `game_brief.json` | `/game_brief <sport> <team>` | Create a current game Canvas brief from structured Google Sports details, with optional Brave narrative enrichment |
| `github_ai_radar_daily.json` | `/github_ai_radar` | Search for current GitHub AI project signals with Brave MCP, optionally feature a YouTube result, gather Brave LLM Context, and keep one current Canvas page refreshed |
| `jarvis_self_check.json` | `/jarvis_self_check` | Local host and watch-state health, separate deduped alerts, and one refreshed Canvas health page |
| `jarvis_dependency_security_check.json` | `/jarvis_security_check` | Read-only Python dependency advisory check with a current Canvas report and deduplicated findings/incomplete-check alerts; [weekly scheduling](../../docs/tools/dependency-security-check/README.md) |
| `knowledge_snapshot.json` | `/knowledge <topic>` | Search active-mode Memory, Intel, and prior conversations without new web research, then create or refresh one source-attributed Canvas briefing per topic |
| `local_services_compare.json` | `/local_services_compare <service>` | Compare Google Local Services, Google Local, and bounded Yelp review evidence using the active mode's configured location, optional Stash evidence, and a dated Canvas shortlist |
| `memory_scan.json` | `/memory_scan` | Run memory_deduper against the active cloud/local memory DB and save a labeled report to stash + canvas |
| `movie_night.json` | `/movie_night <mood, constraints, or favorite movies>` | Use required public Trakt metadata plus optional read-only account recommendations and deterministic watched filtering, TMDB artwork, YouTube trailers, and Brave streaming context to create a dated Canvas shortlist; no Trakt image hotlinking |
| `night_out.json` | `/night_out <occasion or preference>` | Build a date-aware evening plan from an explicit destination or the active mode default location/postal code and bounded local sources; weather runs only when no outing date is given or the parsed date fits the 10-day horizon |
| `notification_test.json` | `/notification_test` | Explicit manual UTC-time notification test using configured channels; no model calls or alerts |
| `upcoming_movie_radar.json` | `/upcoming_movie_radar <genre criteria>` | TMDB-first release radar with required genres, per-genre rolling Canvas, optional enrichment/email, and permanent shared watch-state sent IDs imported from legacy Stash history |
| `upcoming_tv_radar.json` | `/upcoming_tv_radar <genre criteria>` | TMDB-first series-premiere radar with required genres, per-genre rolling Canvas, optional enrichment/email, and permanent shared watch-state sent IDs imported from legacy Stash history |
| `pdf_ingest.json` | `/pdf_ingest <attached PDF, stash ref, or HTTP(S) URL>` | Extract searchable PDF text, use OCR for scanned documents when needed, create a semantic Intel file, ingest it synchronously, and publish a source-attributed Canvas briefing |
| `quick_note.json` | `/note <text>` | Quick note to memory and canvas |
| `rss_digest.json` | `/rss_digest [profile]` | Fresh configured RSS/Atom candidates, bounded editorial shortlist, optional selected-article reads, and a concise stable Canvas page with published-link deduplication |
| `serpapi_amazon_search.json` | `/serpapi_amazon <query>` | Search Amazon, save a normalized Stash export, and create a Canvas comparison report |
| `server_health_check.json` | `/health <host>` | SSH health check on remote server |
| `team_outlook.json` | `/team_outlook <sport> <team>` | Resolve one team ID for current games, focused team standings, and roster views, then add optional current news and a Canvas outlook; `football` means American football and `soccer` means association football |
| `trend_reality_check.json` | `/trend_reality_check <topic>` | Compare topic-specific Google Trends with the seedless Trending Now feed, optional current news, indexed source candidates, and a Canvas assessment |
| `tv_night.json` | `/tv_night <mood, constraints, or favorite shows>` | Use required public Trakt TV metadata plus optional read-only account recommendations and deterministic watched filtering, TMDB artwork/series commitment facts, YouTube trailers, and Brave streaming context; episode runtime remains distinct from total commitment |
| `url_ingest.json` | `/url_ingest <url>` | Fetch any URL, create intel file, ingest to memory for RAG queries |
| `vacation_reconnaissance.json` | `/vacation_reconnaissance <location>` | Create a crawl-free weather, attractions, dining, local pulse, image, Stash, and Canvas destination report for a required location |
| `verify_amazon.json` | `/verify_amazon <ASIN or Amazon product URL>` | Fetch one exact Amazon product page and save a dated listing evidence brief |
| `verify_ebay.json` | `/verify_ebay <item ID or eBay item URL>` | Fetch one exact eBay listing with seller details and save a dated evidence brief |
| `verify_shopping.json` | `/verify_shopping <precise product name and variant>` | Require one unambiguous Google Shopping product match, fetch its detailed store offers, and save a dated evidence brief |
| `weather_watch.json` | `/weather_watch` | Default-location weather watch with canvas report and condition-specific alerts |
| `web_archive.json` | `/archive <url>` | Fetch URL, save to stash, create canvas summary |
| `youtube_ingest.json` | `/youtube_ingest <url>` | Download video + transcript, extract important facts/keywords, create canvas briefing |
| `youtube_research.json` | `/youtube_research <url> [notes]` | Download transcript, summarize, extract keywords, create canvas study notes |
| `yt_dlp_release_watch.json` | `/yt_dlp_release_watch` | Check for a stable yt-dlp release, create Canvas release notes, alert once, and acknowledge the handled version |

---

## Stash `kind` values

The `stash` tool accepts:

- `text` — use param `text`
- `json` — use param `json`
- `base64` — use param `data`
- `url` — use param `url`
- `file` — use param `file_path` (screenshots and local artifacts)

---

## Canvas folder titles

```json
"params": {
  "title": "Workflows/Deep Dive/${url_domain}",
  "tags": ["workflow-type", "${url_domain}"]
}
```

---

## Resilient optional steps

```json
{
  "step": 4,
  "tool": "crawl_url",
  "params": { "url": "${url}" },
  "required": false,
  "on_fail": "continue",
  "description": "Optional crawl; pipeline continues if blocked"
}
```

---

## Built-in transformed output variables

Some tools return large/raw payloads, but workflows usually need a smaller, stable shape. The executor creates these convenience variables automatically and preserves them when they share the same name as `output_var`.

### Search results

Search-like tools, including `mcp_brave_search_brave_web_search`, expose:

```json
{
  "search_results": {
    "urls": ["https://example.com/a", "https://example.com/b"],
    "data": { "results": [] }
  }
}
```

Use this shape for crawl loops:

Each search that extracts URLs replaces the default `search_results` alias. Set
`search_output_var: "web_sources"` on the web step and
`search_output_var: "video_sources"` on the video step, then use
`${web_sources.urls[:N]}` for web crawling. These explicit bindings preserve
each engine's evidence independently. `output_var` continues to control the
raw payload unless it matches the normalized binding.

```json
{
  "step": 1,
  "tool": "mcp_brave_search_brave_web_search",
  "params": { "query": "${topic}", "count": 5 },
  "output_var": "search_results",
  "required": true
},
{
  "step": 2,
  "tool": "crawl_url",
  "for_each": "${search_results.urls[:3]}",
  "output_var": "crawl_attempts",
  "validated_output_var": "validated_articles",
  "required_success_count": 1,
  "on_all_fail": "continue"
}
```

`search_results.urls` is the normalized URL list. `search_results.data` keeps the original search payload for diagnostics or prompt context.

### Single URL crawl results

For a single `crawl_url` step, `output_var: "article"` exposes:

```json
{
  "article": {
    "title": "Page title",
    "content": "Markdown/text content",
    "url": "https://example.com/page",
    "results": []
  }
}
```

Use it for follow-up stash, Canvas, or summarizer steps:

```json
{
  "step": 1,
  "tool": "crawl_url",
  "params": { "url": "${url}" },
  "output_var": "article",
  "required": true
},
{
  "step": 2,
  "tool": "stash",
  "action": "save",
  "params": {
    "kind": "text",
    "text": "${article.content}",
    "name": "archive_${timestamp}.md"
  },
  "required": true
}
```

Do not use `${article.data.results[0].markdown}` for normal workflows. Prefer the flattened `${article.content}` unless you specifically need the raw result array.

---

## Validated multi-step recipes (`validated_output_var`)

Use `validated_output_var` when one repeated step gathers source material and later steps must consume the **validated source payloads**, not the output of an intervening save/export step.

### Contract

- Put `validated_output_var` on the **producer** `for_each` step—for example, `crawl_url`.
- The value is the list of successful outputs that passed the step's `validation`. If no `validation` block is present, successful tool outputs count as validated.
- `output_var` and `validated_output_var` are different:
  - `output_var` receives all loop outputs, including failures and validation failures.
  - `validated_output_var` receives only successful/validated outputs suitable for downstream synthesis.
- Consume the list with `${validated_articles}` (or the exact variable name you chose).
- Do **not** put `validated_output_var: "validated_articles"` on a later `stash`, export, email, or Canvas loop. That would redefine “articles” to mean save receipts or delivery metadata.
- A `crawl_url` loop has a legacy fallback to `validated_articles`, but new workflows must declare the variable explicitly so the data ownership is obvious and works for other producer tools.
- If a producer loop has an explicit `validated_output_var` and gathers zero valid items, the variable is still set to an empty list. In LLM prompts, `${validated_articles}` formats as `[No articles gathered]` so Canvas/Stash/email synthesis does not see a literal unresolved placeholder.

### Correct gather → save → synthesize recipe

```json
{
  "steps": [
    {
      "step": 1,
      "tool": "stash",
      "action": "open_space",
      "params": { "labels": ["research", "${topic}"] },
      "output_var": "research_space",
      "required": true
    },
    {
      "step": 2,
      "tool": "mcp_brave_search_brave_web_search",
      "params": { "query": "${topic}", "count": 5 },
      "output_var": "search_results",
      "required": true
    },
    {
      "step": 3,
      "tool": "crawl_url",
      "for_each": "${search_results.urls[:5]}",
      "output_var": "crawl_attempts",
      "validated_output_var": "validated_articles",
      "validation": {
        "type": "heuristic",
        "heuristic": {
          "min_length": 500,
          "reject_patterns": ["access denied", "subscribe to continue"]
        }
      },
      "required_success_count": 2,
      "on_all_fail": "abort_with_message"
    },
    {
      "step": 4,
      "tool": "stash",
      "action": "save",
      "for_each": "${validated_articles}",
      "process_all": true,
      "params": {
        "space_id": "${space_id}",
        "kind": "text"
      },
      "output_var": "saved_files",
      "required": true
    },
    {
      "step": 5,
      "tool": "canvas",
      "action": "create",
      "params": { "title": "Workflows/Research/${topic}" },
      "llm_prompt": "Summarize these source articles and cite their URLs:\n\n${validated_articles}",
      "required": true
    }
  ]
}
```

In this pattern:

1. `crawl_attempts` is the audit trail of every attempted crawl.
2. `validated_articles` remains the authoritative source material.
3. `search_results.urls` is the normalized URL list used by the crawl step; the raw search payload remains under `search_results.data`.
4. `saved_files` contains stash receipts and never replaces `validated_articles`.
5. `process_all: true` makes the stash step save every validated article. Without it, a `for_each` step defaults to one required success and may stop after the first item.
6. The Canvas LLM receives actual crawl payloads, including article text and URLs—not stash metadata.

### Incorrect pattern

```json
{
  "tool": "stash",
  "action": "save",
  "for_each": "${validated_articles}",
  "validated_output_var": "validated_articles"
}
```

This reassigns `validated_articles` to stash results. A later summarizer can then receive blank article text/URLs and produce a refusal or hallucinated report.

### Choosing loop controls

| Goal | Setting |
|------|---------|
| Try candidates until two good sources are found | `required_success_count: 2` |
| Save/process every item in an already validated list | `process_all: true` |
| Preserve all attempts for diagnostics | `output_var` |
| Preserve only usable source payloads for later LLM synthesis | `validated_output_var` |

Use `process_all` intentionally. It is opt-in so adding a consumer loop does not change the early-stop behavior of existing search/crawl workflows.

---

## Extract paths (tool results)

Paths in **`extract`** are relative to the tool’s **`data`** object.

CORRECT:

```json
"extract": {
  "temperature": "temperature",
  "cpu": "cpu.total_percent",
  "first_url": "results[0].url",
  "all_urls": "results[*].url"
}
```

WRONG:

```json
"extract": {
  "temperature": "data.temperature",
  "first_url": "data.results[0].url"
}
```

Use `results[0].url` for the first item in a returned list. Use `results[*].url` when you want the same field from every item in the list. Missing paths resolve to `None` and are skipped.

---

## Further reading

- Architecture and features: [docs/WORKFLOW_ORCHESTRATION.md](../../docs/WORKFLOW_ORCHESTRATION.md)
- Tool payloads and copy-paste patterns: [AGENTS.md](AGENTS.md)
