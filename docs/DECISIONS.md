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
| `JARVIS_DECISIONS_MODEL` | Blank uses `tev1:0.8b` for Ollama or `gpt-6-luna` for OpenAI. The Ollama alternatives are `tev1:latest` and `clef-flash:9b`. |
| `JARVIS_DECISIONS_OLLAMA_URL` | Blank uses the mode's `OLLAMA_BASE_URL` hosts in order. Set a single URL to pin Decisions to that daemon. |
| `JARVIS_DECISIONS_TIMEOUT_SECONDS` | Positive request time budget shared across Ollama host attempts. Default is 10 seconds. |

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
