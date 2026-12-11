"""Register the Discogs inspection command."""

import typer

from ..discogs_probe import probe


def register(app: typer.Typer) -> None:
    app.command()(probe)
