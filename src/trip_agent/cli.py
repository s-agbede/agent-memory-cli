"""Interactive terminal interface for the trip recommendation agent."""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from uuid import uuid4

import httpx
import typer
from openai import OpenAI, OpenAIError
from pydantic import ValidationError
from redis_agent_memory import AgentMemory, errors
from rich.console import Console
from rich.prompt import Prompt
from rich.text import Text

from trip_agent.agent import (
    AgentReply,
    AssistantMemoryWarning,
    MemoryView,
    ProfileFact,
    TripAgent,
    TripAgentError,
)
from trip_agent.config import Settings
from trip_agent.formatting import render_reply

ONBOARDING_PROMPTS = (
    ("preferences", "What kinds of trips and places do you enjoy?"),
    ("dietary", "What food or dietary needs should I remember?"),
    ("budget", "What budget works for you?"),
    ("origin", "What city do you usually travel from?"),
)

app = typer.Typer(
    help="Chat with a friendly, memory-aware trip adviser.",
    invoke_without_command=True,
    no_args_is_help=False,
)


@dataclass(slots=True)
class SessionState:
    """Mutable CLI session identity for one process."""

    session_id: str
    user_id: str
    memory_enabled: bool = False
    last_retrieved_memories: tuple[MemoryView, ...] | None = None

    @classmethod
    def new(cls, user_id: str) -> "SessionState":
        """Create a fresh conversation for a stable traveler."""

        return cls(session_id=str(uuid4()), user_id=user_id)

    def reset(self) -> None:
        """Replace only the session identity."""

        self.session_id = str(uuid4())
        self.last_retrieved_memories = None

    def switch_user(self, user_id: str) -> None:
        """Change travelers and start a fresh session for that traveler."""

        self.user_id = user_id
        self.reset()


def normalize_user_id(display_name: str) -> str:
    """Convert a display name into a Redis Agent Memory owner ID."""

    normalized = re.sub(r"[^a-z0-9]+", "-", display_name.casefold()).strip("-")[:64]
    if not normalized:
        raise ValueError("Use at least one letter or number for the traveler name.")
    return normalized


def prompt_for_user_id(console: Console, default: str) -> str:
    """Prompt until the traveler supplies a name usable as an owner ID."""

    while True:
        display_name = Prompt.ask("Traveler name", default=default)
        try:
            return normalize_user_id(display_name)
        except ValueError as error:
            console.print(f"[yellow]{error}[/yellow]")


def show_session_started(state: SessionState, console: Console) -> None:
    """Show the active session identity without treating it as an account credential."""

    console.print("[green]Fresh session started.[/green]")
    session = Text("Session ID: ")
    session.append(state.session_id, style="cyan")
    console.print(session)
    show_memory_status(state, console)


def show_memory_status(state: SessionState, console: Console) -> None:
    """Show whether Redis Agent Memory is active for conversational turns."""

    line = Text("Memory: ")
    line.append(
        "on" if state.memory_enabled else "off",
        style="green" if state.memory_enabled else "yellow",
    )
    console.print(line)


def require_memory(state: SessionState, console: Console) -> bool:
    """Explain how to enable memory and return whether Redis access is allowed."""

    if state.memory_enabled:
        return True
    console.print("[yellow]Memory is off. Run /memory on to use Redis Agent Memory.[/yellow]")
    return False


def show_help(console: Console) -> None:
    """Show the supported interactive commands."""

    console.print("[bold]Commands[/bold]")
    console.print("  [cyan]/new[/cyan]                 Start a fresh conversation")
    console.print("  [cyan]/memory [on|off][/cyan]     Show or change the memory mode")
    console.print("  [cyan]/memories [query][/cyan]  View relevant long-term memories")
    console.print("  [cyan]/why[/cyan]                 Show memories retrieved for the last answer")
    console.print("  [cyan]/user <name>[/cyan]         Switch to another traveler")
    console.print("  [cyan]/onboard[/cyan]             Save travel preferences directly")
    console.print("  [cyan]/help[/cyan]                Show these commands")
    console.print("  [cyan]/exit[/cyan]                Leave the trip agent")


def show_memories(
    memories: Sequence[MemoryView],
    console: Console,
    query: str | None = None,
) -> None:
    """Render long-term memory search results."""

    if not memories:
        if query is None:
            console.print("[yellow]No long-term memories are saved for this traveler yet.[/yellow]")
        else:
            console.print(
                "[yellow]No relevant memories matched that search. Try a different or more "
                "specific query. Recently learned chat details may still be processing.[/yellow]"
            )
        return

    console.print("[bold magenta]Long-term memories[/bold magenta]")
    _show_memory_rows(memories, console)


def show_why(memories: tuple[MemoryView, ...] | None, console: Console) -> None:
    """Show the long-term context retrieved for the most recent answer in this session."""

    if memories is None:
        console.print("[yellow]Ask a travel question first, then try /why.[/yellow]")
        return
    console.print("[bold magenta]Memories retrieved for your last answer[/bold magenta]")
    if not memories:
        console.print("[yellow]No long-term memories were retrieved for that answer.[/yellow]")
        return
    _show_memory_rows(memories, console)


def _show_memory_rows(memories: Sequence[MemoryView], console: Console) -> None:
    """Render provenance labels and text for memory records."""

    for memory in memories:
        line = Text("  ")
        line.append(memory.source, style="cyan")
        line.append("  ")
        line.append(_memory_kind(memory.memory_type), style="dim")
        line.append("  ")
        line.append(memory.text)
        console.print(line)


def _memory_kind(memory_type: str) -> str:
    """Turn supported Redis memory kinds into friendly display labels."""

    return {
        "semantic": "semantic fact",
        "episodic": "episodic event",
        "message": "retained message",
    }.get(memory_type, memory_type)


def show_reply(reply: AgentReply, console: Console) -> None:
    """Render an answer with inline links and a source list."""

    rendered, sources = render_reply(reply.text, reply.citations)
    console.print("\n[bold green]Trip agent[/bold green]")
    console.print(rendered)
    if sources:
        console.print("\n[bold]Sources[/bold]")
        for source in sources:
            console.print("  • ", source, sep="")


def run_onboarding(
    agent: TripAgent,
    console: Console,
    read_input: Callable[[], str] | None = None,
) -> None:
    """Collect explicit travel preferences and save them directly to long-term memory."""

    console.print("[bold]Quick travel profile[/bold]")
    console.print(
        "Your answers are briefly rewritten into clear profile facts, then saved directly "
        "to long-term memory."
    )
    console.print("Enter [cyan]/cancel[/cyan] at any question to stop without saving changes.")
    reader = read_input or _read_input
    facts: list[ProfileFact] = []
    for category, question in ONBOARDING_PROMPTS:
        console.print("[bold green]Trip agent[/bold green]: ", question, sep="")
        try:
            answer = reader().strip()
        except (EOFError, KeyboardInterrupt):
            console.print("[yellow]Onboarding cancelled. No profile changes were saved.[/yellow]")
            return
        if answer == "/cancel":
            console.print("[yellow]Onboarding cancelled. No profile changes were saved.[/yellow]")
            return
        if answer:
            facts.append(ProfileFact(category=category, text=answer))

    if not facts:
        console.print("[yellow]Nothing was saved because all answers were blank.[/yellow]")
        return

    try:
        with console.status(
            "[bold cyan]Creating concise travel memories…[/bold cyan]", spinner="dots"
        ):
            rewritten_facts = agent.rewrite_profile(tuple(facts))
    except TripAgentError as error:
        console.print(Text(str(error), style="red"))
        console.print("[yellow]No profile changes were saved. Try /onboard again.[/yellow]")
        return

    try:
        result = agent.save_profile(rewritten_facts)
    except TripAgentError as error:
        console.print(Text(str(error), style="red"))
        console.print("[yellow]The profile save did not finish. Try /onboard again.[/yellow]")
        return

    created_categories = _categories_in_submitted_order(result.created_categories, rewritten_facts)
    updated_categories = _categories_in_submitted_order(result.updated_categories, rewritten_facts)
    failed_categories = _categories_in_submitted_order(result.failed_categories, rewritten_facts)
    created_count = len(created_categories)
    updated_count = len(updated_categories)
    saved_count = created_count + updated_count
    failed_count = len(failed_categories)
    if saved_count:
        saved_details: list[str] = []
        if created_categories:
            saved_details.append(f"{created_count} created: {', '.join(created_categories)}")
        if updated_categories:
            saved_details.append(f"{updated_count} updated: {', '.join(updated_categories)}")
        console.print(
            f"[green]Saved {saved_count} long-term profile "
            f"{'memory' if saved_count == 1 else 'memories'} "
            f"({'; '.join(saved_details)}).[/green]"
        )
    if failed_count:
        failed_detail = (
            f"{failed_count} profile "
            f"{'memory was' if failed_count == 1 else 'memories were'} not saved: "
            f"{', '.join(failed_categories)}."
        )
        if not saved_count:
            console.print(
                "[yellow]No profile changes were saved "
                f"({failed_detail}) Try /onboard again.[/yellow]"
            )
            return
        console.print(f"[yellow]{failed_detail} Try /onboard again.[/yellow]")
    if saved_count:
        console.print("Next, run [cyan]/memories[/cyan] to inspect your profile.")


def _categories_in_submitted_order(
    categories: Sequence[str], facts: Sequence[ProfileFact]
) -> tuple[str, ...]:
    """Return profile result categories in the order the traveler answered them."""

    selected = set(categories)
    return tuple(fact.category for fact in facts if fact.category in selected)


def offer_profile_onboarding(
    agent: TripAgent,
    console: Console,
    read_input: Callable[[], str],
) -> None:
    """Welcome returning travelers or collect a profile for new ones."""

    try:
        has_profile = agent.has_profile()
    except TripAgentError as error:
        console.print(Text(str(error), style="yellow"))
        console.print(
            "[yellow]I couldn't check whether a saved travel profile is available. "
            "Run /onboard when you're ready.[/yellow]"
        )
        return

    if has_profile:
        console.print("[green]Welcome back — your travel profile is available.[/green]")
        return

    run_onboarding(agent, console, read_input)


def handle_command(
    line: str,
    state: SessionState,
    agent: TripAgent,
    console: Console,
    read_input: Callable[[], str] | None = None,
) -> bool:
    """Handle one slash command and return whether the REPL should continue."""

    command, _, argument = line.partition(" ")
    if command == "/exit":
        console.print("[green]Safe travels![/green]")
        return False
    if command == "/new":
        state.reset()
        show_session_started(state, console)
        return True
    if command == "/memory":
        mode = argument.strip().casefold()
        if not mode:
            show_memory_status(state, console)
            return True
        if mode == "off":
            state.memory_enabled = False
            state.last_retrieved_memories = None
            show_memory_status(state, console)
            return True
        if mode == "on":
            if not state.memory_enabled:
                try:
                    agent.validate_memory()
                except TripAgentError as error:
                    console.print(Text(str(error), style="red"))
                    return True
            state.memory_enabled = True
            state.last_retrieved_memories = None
            show_memory_status(state, console)
            return True
        console.print(Text("Usage: /memory [on|off]", style="yellow"))
        return True
    if command == "/memories":
        if not require_memory(state, console):
            return True
        query = argument.strip()
        try:
            if query:
                show_memories(agent.search_memories(query, limit=10), console, query=query)
            else:
                show_memories(agent.browse_memories(limit=100), console)
        except TripAgentError as error:
            console.print(f"[red]{error}[/red]")
        return True
    if command == "/why":
        if not require_memory(state, console):
            return True
        show_why(state.last_retrieved_memories, console)
        return True
    if command == "/help":
        show_help(console)
        return True
    if command == "/user":
        try:
            user_id = normalize_user_id(argument)
        except ValueError as error:
            console.print(f"[yellow]{error}[/yellow]")
            return True
        state.switch_user(user_id)
        agent.set_user(user_id)
        traveler = Text("Active traveler: ")
        traveler.append(user_id, style="cyan")
        console.print(traveler)
        show_session_started(state, console)
        if state.memory_enabled:
            offer_profile_onboarding(agent, console, read_input or _read_input)
        return True
    if command == "/onboard":
        if not require_memory(state, console):
            return True
        run_onboarding(agent, console, read_input or _read_input)
        return True

    console.print("[yellow]I don't know that command yet. Try /help.[/yellow]")
    return True


def _read_input() -> str:
    return Prompt.ask("\n[bold cyan]You[/bold cyan]")


def run_repl(
    agent: TripAgent,
    state: SessionState,
    console: Console,
    read_input: Callable[[], str] = _read_input,
) -> None:
    """Run the interactive chat loop."""

    console.print("[bold green]Hi! I'm your friendly trip-planning companion.[/bold green]")
    traveler = Text("Traveler: ")
    traveler.append(state.user_id, style="cyan")
    console.print(traveler)
    show_session_started(state, console)
    console.print("Type [cyan]/help[/cyan] to see the available commands.")

    while True:
        try:
            line = read_input().strip()
        except EOFError:
            console.print("\n[green]Safe travels![/green]")
            return
        except KeyboardInterrupt:
            console.print("\n[yellow]Cancelled.[/yellow]")
            continue

        if not line:
            continue
        if line.startswith("/"):
            if not handle_command(line, state, agent, console, read_input):
                return
            continue

        try:
            with console.status("[bold cyan]Planning your trip…[/bold cyan]", spinner="dots"):
                reply = agent.reply(
                    state.session_id,
                    line,
                    memory_enabled=state.memory_enabled,
                )
            state.last_retrieved_memories = reply.memories if state.memory_enabled else None
            show_reply(reply, console)
            if state.memory_enabled:
                console.print(
                    "[dim]Saved to session memory. Redis evaluates salient details for "
                    "background promotion.[/dim]"
                )
            else:
                console.print(
                    "[dim]Memory is off. This turn was not read from or saved to Redis.[/dim]"
                )
        except AssistantMemoryWarning as warning:
            state.last_retrieved_memories = warning.reply.memories
            show_reply(warning.reply, console)
            console.print(f"[yellow]{warning}[/yellow]")
        except TripAgentError as error:
            console.print(f"[red]{error}[/red]")
        except KeyboardInterrupt:
            console.print("\n[yellow]Request cancelled.[/yellow]")


def _missing_configuration(error: ValidationError) -> str:
    names = sorted({str(item["loc"][0]).upper() for item in error.errors()})
    return ", ".join(names)


@app.callback()
def main() -> None:
    """Start the interactive trip adviser."""

    console = Console()
    try:
        settings = Settings()
    except ValidationError as error:
        console.print(
            "[red]Missing or invalid configuration:[/red] "
            f"{_missing_configuration(error)}. See .env.example."
        )
        raise typer.Exit(code=2) from None

    try:
        with AgentMemory(
            str(settings.redis_agent_memory_endpoint),
            store_id=settings.redis_agent_memory_store_id,
            api_key=settings.redis_agent_memory_api_key.get_secret_value(),
        ) as memory:
            try:
                memory.health()
            except (errors.AgentMemoryError, errors.NoResponseError, httpx.RequestError):
                console.print(
                    "[red]Couldn't connect to Redis Agent Memory. Check "
                    "REDIS_AGENT_MEMORY_ENDPOINT and API connectivity.[/red]"
                )
                raise typer.Exit(code=1) from None

            try:
                memory.list_sessions(limit=1, include_all=True)
            except (errors.AgentMemoryError, errors.NoResponseError, httpx.RequestError):
                console.print(
                    "[red]Couldn't validate Redis Agent Memory Store ID. Check "
                    "REDIS_AGENT_MEMORY_STORE_ID and API access.[/red]"
                )
                raise typer.Exit(code=1) from None

            openai = OpenAI(api_key=settings.openai_api_key.get_secret_value())
            user_id = prompt_for_user_id(console, settings.trip_agent_user_id)
            agent = TripAgent(
                memory=memory,
                openai=openai,
                model=settings.openai_model,
                user_id=user_id,
            )
            run_repl(
                agent,
                SessionState.new(user_id),
                console,
                offer_onboarding=True,
            )
    except (errors.AgentMemoryError, errors.NoResponseError, httpx.RequestError):
        console.print(
            "[red]Couldn't connect to Redis Agent Memory. Check "
            "REDIS_AGENT_MEMORY_ENDPOINT and API connectivity.[/red]"
        )
        raise typer.Exit(code=1) from None
    except OpenAIError:
        console.print("[red]Couldn't initialize OpenAI. Check OPENAI_API_KEY and try again.[/red]")
        raise typer.Exit(code=1) from None
