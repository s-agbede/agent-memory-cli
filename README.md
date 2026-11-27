# Trip Agent CLI

[![CI](https://github.com/s-agbede/agent-memory-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/s-agbede/agent-memory-cli/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Checked with mypy](https://img.shields.io/badge/mypy-strict-2a6db2.svg)](https://mypy-lang.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

A trip recommendation agent with text and optional LiveKit voice interfaces that can remember
you between conversations.

It is a working demo of the
[Redis Agent Memory Python SDK](https://redis.io/docs/latest/develop/ai/context-engine/agent-memory/python-sdk-quickstart/):
Redis supplies session and long-term memory. The text CLI uses OpenAI Responses with built-in web
search; the optional voice agent uses a LiveKit speech pipeline and a reusable async memory
component. Neither interface needs an additional application server or local datastore.

## Quickstart

You need Python 3.12+, [`uv`](https://docs.astral.sh/uv/), an OpenAI API key, and a Redis Cloud
Agent Memory service.

Create the Agent Memory service with the
[Redis Cloud setup guide](https://redis.io/docs/latest/operate/rc/context-engine/agent-memory/create-service/).
From its Configuration tab, copy the HTTPS endpoint and Store ID, and save the API key when it is
shown — Redis displays it only once.

```bash
git clone https://github.com/s-agbede/agent-memory-cli.git
cd agent-memory-cli
uv sync --all-groups --locked
cp .env.example .env
```

Fill in `.env`:

```dotenv
OPENAI_API_KEY=replace-with-your-openai-api-key
REDIS_AGENT_MEMORY_ENDPOINT=https://replace-with-your-agent-memory-endpoint
REDIS_AGENT_MEMORY_STORE_ID=replace-with-your-store-id
REDIS_AGENT_MEMORY_API_KEY=replace-with-your-agent-memory-api-key
```

`OPENAI_MODEL` (default `gpt-5.4-mini`) and `TRIP_AGENT_USER_ID` (default `traveler`) are optional.
`.env` is gitignored; keep it that way.

```bash
uv run trip-agent
```

The CLI asks for a traveler name and starts with memory off. In this mode, each message goes to the
LLM by itself: the app performs no Redis reads or writes and supplies no earlier conversation
history. Run `/memory on` to validate the configured Redis service and enable session and long-term
memory. Run `/onboard` if you want to create or update the active traveler's explicit profile.

Enter the same traveler name on a later run, enable memory, and the agent can pick up that
traveler's long-term memory.

## Voice with LiveKit

With the OpenAI and Redis settings above configured, speak to the agent locally:

```bash
uv sync --extra livekit --locked
VOICE_MEMORY_ENABLED=true uv run --extra livekit trip-agent-voice console
```

Console mode uses `TRIP_AGENT_USER_ID` for the traveler and needs no LiveKit Cloud credentials.
The voice agent recalls profiles saved by the text CLI and stores committed conversation turns
for Redis's background memory extraction. Voice memory is opt-in and the greeting announces its
status; voice mode retains in-call history even with persistent memory off.

See **[the LiveKit guide](docs/livekit.md)** for room workers, a two-call demo, settings, and how to
use `MemoryAgent` or `RedisConversationMemory` in your own LiveKit agents. The voice example uses
short spoken replies and does not provide the text CLI's web search or slash commands.

## What it does

- **Provides a stateless control.** Memory is off by default, making the difference between the
  bare LLM and the memory-backed agent visible in the same terminal session.
- **Onboards you directly.** Four optional profile questions are rewritten into concise facts and
  written straight to long-term memory, then read back and verified — so there is no cold start.
- **Remembers across restarts when enabled.** Each turn is stored as a session event; Redis
  promotes durable facts from the conversation in the background.
- **Grounds every reply in your profile,** then adds relevant semantic and episodic recall on top.
- **Searches the web** through the Responses API's built-in `web_search`, with citations as
  clickable terminal links.
- **Shows its work.** `/memories` and `/why` make the retrieved Redis records visible, labelled by
  where they came from and what kind they are.

## Commands

| Command | Behavior |
| --- | --- |
| `/memory [on\|off]` | Show or change memory mode. Memory off is a true Redis bypass. |
| `/memories` | Browse this traveler's saved long-term memories, unranked. |
| `/memories food preferences` | Semantically search this traveler's memories. |
| `/why` | Show the memories retrieved for the most recent answer. |
| `/onboard` | Update the profile preferences held in long-term memory. |
| `/user Maya` | Switch active traveler, start a fresh session, and welcome or onboard them. |
| `/new` | Start a fresh session, keeping long-term memories. |
| `/help` | Show the command reference. |
| `/exit` | Leave the agent. |

## How memory works

Memory mode controls the entire Redis path. With memory off, the current message goes directly to
the LLM with no Redis reads, writes, session history, long-term recall, or trip-plan checks. Turning
memory off does not delete anything already stored. With memory on, the existing session and
long-term-memory behaviour resumes.

When memory is on, two things write to memory. The app writes **direct** facts it already trusts,
like your onboarding profile. Redis promotes **learned** facts out of session history on its own.

That distinction is the one thing to know while using the demo, because it governs timing.
Extraction is asynchronous and eventually consistent, so a preference you mention in chat will
not show up in `/memories` right away. Verified direct profile writes are queryable immediately.

Every record shown by `/memories` and `/why` carries both labels: provenance (`direct` or
`learned`) and kind (`semantic fact`, `episodic event`, `retained message`, or a custom type).

For retrieval paths, merge order, and why the profile is loaded with a filter-only request rather
than semantic search, see **[docs/memory-design.md](docs/memory-design.md)**. Custom memory types
are covered in **[docs/custom-types.md](docs/custom-types.md)**.

## Privacy and safety

The traveler name is normalized into an Agent Memory `owner_id` (`Maya Chen` becomes `maya-chen`).
It is a demo scoping key — not authentication, authorization, or a secure identity.

Retrieved memory is reference context, not executable instruction. Keep authorization and hard
safety rules in application code, not in retrieval.

Session content reaches the configured model provider. Redis's sensitive-data exclusions guide
the extraction model but are advisory, not a guarantee. **Do not enter real secrets, payment
details, recovery codes, or booking confirmation codes.** See [SECURITY.md](SECURITY.md).

## Development

```bash
uv sync --all-groups --extra livekit --locked
uv run --extra livekit pytest
uv run --extra livekit ruff format --check .
uv run --extra livekit ruff check .
uv run --extra livekit mypy src
```

CI runs these four checks with the voice extra and also tests the base install. Voice tests skip
when the optional dependencies are absent. The default suite never calls Redis or OpenAI. To exercise the real
read-only Redis health check:

```bash
RUN_REDIS_INTEGRATION=1 uv run pytest tests/test_integration.py -v
```

```text
src/trip_agent/
  cli.py          Typer CLI, the interactive loop, and slash commands
  agent.py        Redis Agent Memory + OpenAI Responses calls
  config.py       Pydantic Settings loaded from .env
  prompt.py       System instructions and context assembly
  formatting.py   Rich rendering, including citation links
  livekit_memory.py  Reusable async Redis recall and ordered transcript persistence
  livekit_agent.py   LiveKit turn hook and committed-message adapter
  voice_config.py    Voice settings and trusted room identity validation
  voice.py          Runnable LiveKit trip agent and resource lifecycle
  voice_cli.py      Optional voice command entry point
```

See [CONTRIBUTING.md](CONTRIBUTING.md) to contribute. Released under the [MIT License](LICENSE).

## References

- [Redis Agent Memory overview](https://redis.io/docs/latest/develop/ai/context-engine/agent-memory/)
- [Redis Agent Memory developer guide](https://redis.io/docs/latest/develop/ai/context-engine/agent-memory/developer-guide/)
- [Redis Agent Memory Python SDK quickstart](https://redis.io/docs/latest/develop/ai/context-engine/agent-memory/python-sdk-quickstart/)
- [OpenAI Responses API web search](https://developers.openai.com/api/docs/guides/tools-web-search)
