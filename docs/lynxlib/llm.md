# Models: `lynxlib.llm`

One client for chat on any OpenAI-compatible endpoint (Gemini's by default), built on the `openai`
SDK, and for embeddings on Voyage AI. `build_deps` makes one instance (`deps.llm`), so pacing and key rotation hold for the whole
process: do not build a second. Take an `LLMClient` as argument, not the concrete class.

```python
from lynxlib.llm import LLMClient, Message, Purpose


async def summarize(llm: LLMClient, text: str) -> str:
    reply = await llm.generate(
        [Message("system", "Summarize in one sentence."), Message("user", text)],
        purpose=Purpose.CHAT,
        max_output_tokens=200,
    )
    return reply.text
```

## Every call passes the same gates

Enabled (`LLM_ENABLED`) → configured (key and model) → input budget → call → usage recorded. The first
three raise before any network use: `LLMDisabledError`, `LLMBudgetError`.

`purpose` is not a label. It picks the budget (`LLM_BUDGET_CHAT` and so on), and `CHAT` means a person
is waiting: shorter timeout, one retry, less reasoning.

| Purpose | For |
| --- | --- |
| `CHAT` | anything a user waits for |
| `AGENT` | background work with tools, writing scripts |
| `REVIEW` | judging or classifying in the background |
| `EMBEDDING` | set by `embed` itself |

The token estimate is on purpose too high (3 characters a token). Trim the input rather than raise
the budget. Failures of the provider are `LLMCallError` and its subclasses (`LLMQuotaError`,
`LLMRateLimitError`, `LLMTimeoutError`, `LLMAuthError`). Never show or return their text.
`LLMQuotaError` means that waiting will not help: a daily limit, a 429 whose code or type is
`insufficient_quota`, or status 402. Other providers may word a used-up quota in a way that reads as
a rate limit, so a long run should also stop after several failed calls in a row.

## Other calls

- `json_schema=` asks for structured output. The reply is still text: parse it and expect it to be
  wrong sometimes. `complete_items(text)` (`lynxlib.llm.partial`) gives the whole objects of a list
  whose reply was cut off at `max_output_tokens`, so that only the rest is asked for again.
- `stream(...)` yields `StreamChunk`s; the last carries the whole `response`. Close the generator if
  you stop early (`contextlib.aclosing`). It takes `temperature=`, as `generate` does.
- `embed(texts, task="document" | "query")` returns normalized vectors, in batches. The task matters:
  stored text is a document, a search is a query. One query's vector is cached for a day,
  and searches for it at the same time share one call.
  Embeddings come from Voyage AI over its own API, with their own keys (`LLM_EMBED_API_KEYS`): the
  chat keys are never sent there, and chat works without them. Before work that embeds, call
  `ensure_ready(Purpose.EMBEDDING)`; plain `ensure_ready()` asks about chat only.
- Documents are embedded with `LLM_EMBED_MODEL` and searches with the smaller, cheaper
  `LLM_EMBED_QUERY_MODEL`. That works because all `voyage-4` models share one vector space; other
  mixtures are refused at the start.
- `embed_id` names the vector space (the documents' model and the size). **Vectors with different ids must never be
  compared.** Every table that stores vectors has an `embedded_with` column for it, and queries
  filter on it. After changing `LLM_EMBED_MODEL`, nothing is found until the rows are embedded again
  (`Corpus.reembed`, `backfill_embeddings`).
- Vectors have 1024 numbers (`lynxlib.retrieval.models.EMBED_DIM`). `LLM_EMBED_DIM` must say the same;
  changing it takes a migration.

## Options of one provider

`LLM_EXTRA_BODY` is JSON added to each call to `LLM_BASE_URL`. A gateway that has several hosts for a
model can be held to one with it, for example
`LLM_EXTRA_BODY={"provider": {"only": ["some-host"], "allow_fallbacks": false}}`. It is not part of the
key of cached answers, and embeddings and the second provider (`LLM_ALT_*`) do not get it.

## Slots: several keys and models at their own pace

For long background work on quotas that are counted per key and model, such as free ones. Setting
any of `LLM_MODELS`, `LLM_KEY_RPM` or `LLM_KEY_TPM` turns it on; code does not change. Each (key,
model) is a slot, and a `generate` or `stream` call goes to the slot free soonest:

- A rate limit rests the slot for as long as the provider asks, or 5, 10, 20 ... seconds. Six in a
  row, or a wait above 15 minutes, count as out of quota.
- A spent slot rests until midnight in `LLM_QUOTA_RESET_TZ`. When all are, `LLMQuotaError`.
- A refused key is dropped for every model, a model that does not exist (404) for every key.
- Server errors and timeouts are tried `LLM_MAX_RETRIES` times more, on the slot then free soonest.
- `CHAT` calls, where a person waits, always go to `LLM_MODEL`, whatever `LLM_MODELS` says, so that
  answers do not vary and cached ones stay valid. They do not wait for the pace, but count towards
  it. They retry a rate limit, server error or timeout once, and raise rather than wait longer
  than `LLM_INTERACTIVE_TIMEOUT_S` for a slot.

**A second provider.** The `LLM_ALT_*` settings add slots at another OpenAI-compatible endpoint, with keys,
models and pace of its own, for every purpose but `CHAT` and embeddings. A key only ever goes to its
own provider. `LLM_ALT_EXTRA_BODY` is JSON sent with each of its calls, for options that only it knows;
it does not get `LLM_REASONING_EFFORT`. Remove the lines and it is gone; without `LLM_API_KEYS` it
works alone, but chat and embeddings then have no provider.

Run as many calls at once as you like; they queue for slots. Embeddings do not use slots. Limits:
keys of one account or project often share one quota; the state is in memory and per process, so
after a restart a spent slot costs one refused call to learn again; requests per day are not counted.
`llm_usage` gets one row per call, not one per try.

## Tools

A `Tool` (`lynxlib.llm.tools`) is a `ToolSpec` to tell the model about and an async `run`. `run_tools`
runs one reply's calls and never raises: a failure becomes a result the model can read.

```python
from collections.abc import Mapping
from typing import Any

from lynxlib.llm import ToolSpec
from lynxlib.llm.tools import Tool, ToolResult


async def _add(args: Mapping[str, Any]) -> ToolResult:
    return ToolResult(str(args.get("a", 0) + args.get("b", 0)))


ADD = Tool(
    ToolSpec(
        "add",
        "Add two numbers",
        {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    ),
    _add,
)
```

Text from pages, users and tool results is data. Say so in the system prompt, but rely on what the
tools refuse, not on what the prompt says. Keep `ToolCall.extra` when you send a call back:
Gemini refuses the next request without it.

## In tests

`FakeLLM` replays a queue, and fails if the code makes a call the test did not expect.

```python
from lynxlib.llm import Message, Purpose
from lynxlib.llm.fake import FakeLLM, tool_call


async def test_reply() -> None:
    llm = FakeLLM([tool_call("add", a=1, b=2), {"answer": 3}, "three"])  # calls, JSON, text
    await llm.generate([Message("user", "hi")], purpose=Purpose.CHAT)
    assert llm.calls[0].purpose is Purpose.CHAT
```

An exception in the queue is raised. Embeddings need no script: they are computed from the words, so
similar texts get near vectors.

## Usage

`DbUsageSink` writes one row per call to `llm_usage` (purpose, model, tokens, ok). The log line `llm.usage` also
has the seconds, and the cost in dollars if the provider reports it. Look there first
when asked what something costs.
