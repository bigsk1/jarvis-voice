# Decisions API

Jarvis code can use `lib/decisions.py` to pose named choice, predicate, or
rubric questions about shared text. It validates provider answers against
the questions and allowed choices. The caller decides what to do with them.

## Enable a provider

Decisions are off by default. Configure them independently in
`config/cloud.env` and `config/local.env`. Either mode can use either provider,
independently of the main chat model.

| Setting | Behavior |
|---|---|
| `JARVIS_DECISIONS_ENABLED` | Set to `true` to enable provider calls. Blank or `false` keeps them disabled. |
| `JARVIS_DECISIONS_PROVIDER` | `ollama` by default, or `openai`. |
| `JARVIS_DECISIONS_MODEL` | Blank uses `tev1:0.8b` for Ollama or `gpt-6-luna` for OpenAI. The Ollama alternatives include `tev1:4b` (`tev1:latest`) and `clef-flash:9b`. |
| `JARVIS_DECISIONS_OLLAMA_URL` | Blank uses the mode's `OLLAMA_BASE_URL` hosts in order. Set a single URL to pin Decisions to that daemon. |
| `JARVIS_DECISIONS_TIMEOUT_SECONDS` | Shared interactive request budget. Default is 10 seconds. A slow Ollama attempt can overlap with a fallback attempt. |
| `JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE` | Ollama duration such as `30m` or a number of seconds. Default is `30m`. `-1` removes idle expiry. `0` releases the model after each request and skips warm-up. |
| `JARVIS_DECISIONS_WARMUP_ENABLED` | Set to `false` to skip automatic startup warm-up. Default is `true` when Decisions is enabled for a local Ollama model. |
| `JARVIS_DECISIONS_WARMUP_TIMEOUT_SECONDS` | Separate warm-up timeout per host. Default is 45 seconds. |

Ollama uses [System One](https://ollama.com/library/tev1) on Ollama 0.35 or later
with the chosen model already available on each daemon. With the override
blank, local mode also tries localhost last if it is absent from the host
list. Ollama Decisions needs no OpenAI key.
If Ollama reports that its downloaded model format is obsolete, pull the same
model again on that daemon.
OpenAI uses the [Decisions endpoint](https://developers.openai.com/api/docs/guides/decisions)
and the selected mode's `OPENAI_API_KEY`. Selecting OpenAI sends the
decision's text and questions to OpenAI. Each request stays with the configured
provider.

## Cold starts and warm-up

A cold load can exceed the interactive request budget. On standard Jarvis
startup, the Web launcher starts one background warm-up for the selected mode.
This uses a synthetic question on each configured local Ollama host, including
fallback hosts. Services that share the same daemon and model benefit from the
warm-up. Starting the Web server can proceed before the probes finish. Warm-up
skips disabled Decisions, OpenAI, and Ollama Cloud models.

Each live Ollama decision sends `keep_alive` to extend model residency. For
infrequent requests on a daemon with room for the model, set
`JARVIS_DECISIONS_OLLAMA_KEEP_ALIVE=-1` in the mode env to keep it loaded
through idle periods. Ollama can still evict it to make room for another
model, and a daemon restart clears residency. [Ollama System One reference](https://docs.ollama.com/api/systemone)

Ollama starts with the preferred host. With two hosts and a 10-second budget,
Jarvis starts the backup after 5 seconds if the first host is still working.
A quick retryable error starts the backup immediately. Both attempts share
the original deadline, and the first valid decision ends the request.

For a headless or standalone launch, warm a mode explicitly in the Jarvis
runtime environment:

```bash
"${JARVIS_VENV:-$HOME/jarvis-venv}/bin/python" ./bin/warm-decisions --mode cloud
```

Use `--mode local` for the local configuration. In Docker, use the existing
entrypoint to apply the same Ollama host settings as the Web service:

```bash
docker compose exec jarvis-web /app/docker/entrypoint.sh /app/bin/warm-decisions
```

Python services that own their own startup can call
`warm_ollama_decisions(mode="cloud")` in the background. The warm-up results
identify daemons by position in the host list. Call logs use
`prompt_type=decisions_warmup`.

## Pick a model for the decision

| Model | Where it fits |
|---|---|
| `tev1:0.8b` | Small local baseline for narrow text classification. |
| `tev1:4b` or `tev1:latest` | The more accurate Tev1 variant according to Ollama. Compare it against 0.8B on ambiguous or varied inputs. [Tev1 model card](https://ollama.com/library/tev1) |
| `clef-flash:9b` | A separate local classifier to evaluate on the same examples. Its provider API also supports image evidence. [Clef Flash model card](https://ollama.com/library/clef-flash:9b) |
| `gpt-6-luna` | OpenAI's Decisions model, which also supports image evidence. [OpenAI Decisions guide](https://developers.openai.com/api/docs/guides/decisions) |

Jarvis exposes a common text-input contract for both providers. A predicate
can flag an ambiguous request, a choice can select a route, and an ordered score
can rank evidence against a rubric. A single call can ask several named
questions about the same text. Each feature chooses its thresholds and what
to do on ambiguous answers. Compare models on labeled examples from that use
case and measure warm and cold latency separately.

## Call it from Jarvis code

```python
from decisions import DecisionError, DecisionOption, DecisionQuestion, decide, decisions_enabled

question = DecisionQuestion(
    name="route",
    kind="choice",
    instructions="Which route should receive this request?",
    choices=(
        DecisionOption("support", "Requests for technical assistance"),
        DecisionOption("other", "Everything else"),
    ),
)
if decisions_enabled():
    try:
        route = decide("Help me sign in.", [question])["route"].choice
    except DecisionError:
        route = None
```

The default scope is the current Jarvis mode. Both functions accept
`mode="cloud"` or `mode="local"` for an explicit scope. Calling `decide` when
disabled raises `DecisionDisabled` before any network access. A predicate
returns a probability and a rubric returns a score. The caller handles
ambiguous evidence and decides whether it justifies an action.

Decision requests appear in `logs/llm-calls-YYYY-MM-DD.jsonl` with
`prompt_type=decisions`. The log records the selected provider, model, outcome,
duration, and token counts when supplied. Request text and answers stay out of
that log. A provider error during speaker selection also produces a short
diagnostic when Jarvis uses the default speaker.

## Crypto report article screening

The crypto market report uses Decisions to check whether an article excerpt
contains substantive reporting for its topic. Tavily and Crawl4AI excerpts
pass the workflow's length and access-page checks first. Both validators use
a 2,000-character preview. The predicate's criteria explicitly cover price
statistics written as prose and rule proposals that have yet to take effect.
Scores of at least 0.80 accept an excerpt, and scores of at most 0.20 reject it.
Uncertain scores, provider errors, and modes with Decisions disabled use the
existing chat validator.

The recipe opts in with `validation.llm_backend: "decisions"` and supplies
predicate criteria as `validation.decisions_prompt`. The chat fallback uses
the recipe's original `validation.llm_prompt`. See [workflow validation](../data/workflows/README.md#steps-minimal-expectations).

## Scheduled voice delivery

When a request comes from native wake word or a registered Echo, deferred
speech goes to that speaker by default. The normal Jarvis model can use the
tools' structured `delivery` option to pick a named speaker or silence.
When Decisions are enabled, the scheduling tool can also interpret an omitted
override from the original utterance. An override needs at least 80 percent
probability. An unavailable provider or a lower score uses the default
speaker. With Decisions disabled, Jarvis skips the additional model request.
An Echo allowed to use voice chat without a speaker registration defaults to
the Jarvis host's speaker. Jarvis validates the destination before saving it
with the task or reminder.

See [voice satellite setup](VOICE_SATELLITE.md) for registering an Echo and
[scheduled tasks](tools/scheduled-tasks/scheduled-tasks.md) for delivery and run history.
