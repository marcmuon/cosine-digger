"""Run webbrowser in a process without Digger's API keys."""

import os
import sys
import webbrowser


def launch(url: str) -> bool:
    choices = [choice for choice in os.environ.get("BROWSER", "").split(os.pathsep) if choice.strip()]
    try:
        if choices:
            return any(webbrowser.get(choice).open(url) for choice in choices)
        return bool(webbrowser.open(url))
    except (webbrowser.Error, OSError):
        return False


if __name__ == "__main__":
    sys.exit(0 if launch(sys.argv[1]) else 1)
