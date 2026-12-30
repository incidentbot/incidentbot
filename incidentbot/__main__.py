"""
Commands for whoever runs the bot.

    python -m incidentbot check
    python -m incidentbot convert-config config.yaml [new.yaml]
"""

import argparse
import sys
from pathlib import Path


def check() -> int:
    try:
        from incidentbot.configuration import settings  # noqa: F401
    except Exception as error:
        return _unreadable(error)
    from incidentbot import checks, startup

    startup.load()
    failed = False
    for name, problems in checks.everything():
        print(f"{'✗' if problems else '✓'} {name}")
        for problem in problems:
            failed = True
            print(f"    {problem.what}\n    Fix: {problem.fix}")
    print("\nSome things need attention." if failed else "\nEverything looks good.")
    return int(failed)


def _unreadable(error: Exception) -> int:
    """The settings did not load at all, so name each one that is wrong."""
    print("✗ Settings")
    if hasattr(error, "errors"):
        for item in error.errors():
            name = ".".join(str(part) for part in item["loc"])
            print(f"    {name}: {item['msg']}")
        print(
            "    Fix: set these in the environment, .env or config.yaml. See "
            ".env.sample."
        )
    else:
        print(f"    {error}")
    return 1


def convert(source: Path, target: Path) -> int:
    # Must not load the settings, which refuse a v2 config.
    from incidentbot.configuration.convert import convert_file

    try:
        notes = convert_file(source, target)
    except (OSError, ValueError) as error:
        print(f"Nothing was written: {error}", file=sys.stderr)
        return 1
    first, *rest = notes
    print(first)
    for note in rest:
        print(f"- {note}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m incidentbot")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="say what is wrong, and how to fix it")
    converting = commands.add_parser(
        "convert-config", help="turn a v2 config into a v3 one"
    )
    converting.add_argument("source", type=Path)
    converting.add_argument("target", type=Path, nargs="?")
    chosen = parser.parse_args()
    if chosen.command == "check":
        return check()
    target = chosen.target or chosen.source.with_name("config.v3.yaml")
    return convert(chosen.source, target)


if __name__ == "__main__":
    sys.exit(main())
