"""Lazy entry point so the text CLI does not require voice dependencies."""

import sys


def main() -> None:
    """Load the optional voice runtime or print its installation command."""
    try:
        from trip_agent.voice import main as run_voice
    except ModuleNotFoundError as error:
        if error.name is None or error.name.split(".")[0] != "livekit":
            raise
        print(
            "Voice support requires LiveKit. Install it with: uv sync --extra livekit",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    run_voice()


if __name__ == "__main__":
    main()
