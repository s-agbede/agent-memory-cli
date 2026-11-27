# Trip Agent CLI

[![CI](https://github.com/s-agbede/agent-memory-cli/actions/workflows/ci.yml/badge.svg?branch=feat%2Flivekit-voice)](https://github.com/s-agbede/agent-memory-cli/actions/workflows/ci.yml?query=branch%3Afeat%2Flivekit-voice)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Checked with mypy](https://img.shields.io/badge/mypy-strict-2a6db2.svg)](https://mypy-lang.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

A trip adviser you can talk to through LiveKit or use from a text CLI. Try a voice call with an
OpenAI API key, then add Redis Agent Memory to recall travel preferences across calls.

## Quickstart

### Voice with LiveKit

You'll need Python 3.12+, [uv](https://docs.astral.sh/uv/), an OpenAI API key, and a microphone
and speakers. The local console runs without a LiveKit Cloud account or a Redis service.

```bash
git clone --branch feat/livekit-voice https://github.com/s-agbede/agent-memory-cli.git
cd agent-memory-cli
uv sync --extra livekit --locked
cp .env.example .env
```

Set `OPENAI_API_KEY` in `.env`, then start the adviser:

```bash
uv run --extra livekit trip-agent-voice console
```

Allow microphone access when prompted. The adviser should greet you and say that persistent
memory is off. Try “Where could I go for a quiet weekend from Glasgow?” Press Ctrl+C to end
the call.

### Remember preferences across calls

[Create a Redis Agent Memory service](https://redis.io/docs/latest/operate/iris/agent-memory/create-service/).
Copy its HTTPS endpoint and Store ID from the Configuration tab and create an API key for the
service. Set these values in the same `.env`:

```dotenv
REDIS_AGENT_MEMORY_ENDPOINT=https://replace-with-your-agent-memory-endpoint
REDIS_AGENT_MEMORY_STORE_ID=replace-with-your-store-id
REDIS_AGENT_MEMORY_API_KEY=replace-with-your-redis-api-key
VOICE_MEMORY_ENABLED=true
TRIP_AGENT_USER_ID=maya
```

1. Run `uv run --extra livekit trip-agent-voice console` again. The greeting should say that
   persistent memory is on. Say “I prefer vegan food and quiet museums. I usually travel from Glasgow.”
2. End the call with Ctrl+C and allow time for the store's background extraction to run.
3. Start a new call with the same command and traveler ID. Ask “What would you recommend for a
   city break?” Listen for the preferences you gave in the first call.

The [LiveKit guide](docs/livekit.md) covers how recall works, how to connect a LiveKit room,
and how to add the memory component to another agent.

### Use the text CLI

With the OpenAI and Redis credentials configured in `.env`, run `uv run trip-agent`. Enter a
traveler name, then use `/memory on` to enable Redis. Use `/onboard` to save a profile for
immediate recall. Enter the same name on a later run to retrieve it again.

## Text CLI features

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

In the text CLI, memory mode controls the entire Redis path. With memory off, the current message goes directly to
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
