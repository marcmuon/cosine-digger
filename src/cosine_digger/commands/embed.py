"""`cosine-digger embed`: local audio embeddings, stratified landmark pool, and pool audit."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
import json
import sqlite3

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn
from rich.table import Table

from .. import embeddings
from ..api import make_client, open_db
from ..client import CosineClientError
from ..config import load_config

embed_app = typer.Typer(help="Local audio embeddings and stratified acoustic landmark pool")


def register(app: typer.Typer) -> None:
    app.add_typer(embed_app, name="embed")


def _render_audit(console: Console, audit: embeddings.PoolAudit) -> None:
    gate_str = "[green]PASS[/]" if audit.passes_gate else "[red]FAIL[/]"
    console.print(f"\n[bold]Audio Embedding Pool Audit[/] [dim](model: {escape(audit.model_id)})[/dim]")
    console.print(f"  Library embedded:   {audit.embedded_library} / {audit.total_library}")
    console.print(f"  Indexed library:    {audit.indexed_library} (cosine_verified=1)")
    console.print(f"  Landmarks embedded: {audit.landmarks}")
    console.print(
        f"  Combined pool:      {audit.pool_tracks} tracks / {audit.pool_artists} distinct artists"
    )
    console.print(
        f"  Diversity gate:     {gate_str} "
        f"(requires >= {audit.min_pool_tracks} tracks and >= {audit.min_pool_artists} artists)"
    )

    if audit.style_buckets:
        bucket_table = Table(title="Landmark Style Buckets", border_style="dim")
        bucket_table.add_column("Style Bucket")
        bucket_table.add_column("Tracks", justify="right")
        for bucket, count in list(audit.style_buckets.items())[:25]:
            bucket_table.add_row(escape(bucket), str(count))
        console.print(bucket_table)

    if audit.top_hubs:
        hub_table = Table(title="Top-10 Nearest-Neighbor Hubs (Pool Hubness)", border_style="dim")
        hub_table.add_column("Rank", justify="right")
        hub_table.add_column("Artist - Title")
        hub_table.add_column("Cosine ID")
        hub_table.add_column("NN Count", justify="right")
        hub_table.add_column("Mean r_k", justify="right")
        for i, hub in enumerate(audit.top_hubs, start=1):
            label = f"{hub.artist} - {hub.title}" if hub.artist else hub.title
            hub_table.add_row(
                str(i),
                escape(label),
                escape(hub.cosine_id),
                str(hub.nn_count),
                f"{hub.mean_rk:.3f}",
            )
        console.print(hub_table)


@embed_app.command(name="scan")
def embed_scan(
    model: str = typer.Option(embeddings.DEFAULT_MODEL_ID, "--model", help="Audio encoder model ID"),
    limit: int | None = typer.Option(None, "--limit", min=1, help="Maximum number of unembedded files to process"),
    batch_size: int = typer.Option(20, "--batch-size", min=1, help="Commit to SQLite every N files"),
) -> None:
    """Incrementally embed local library audio files (strictly read-only, resumable)."""
    console = Console()
    try:
        encoder = embeddings.get_encoder(model, download=True)
    except (embeddings.AudioExtraMissingError, ValueError, FileNotFoundError) as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from None

    cfg = load_config()
    with closing(open_db(cfg.db_path)) as conn:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:
            task_id = progress.add_task("Embedding local library...", total=None)

            def on_progress(done: int, total: int, label: str) -> None:
                progress.update(task_id, completed=done, total=total, description=escape(label[:60]))

            stats = embeddings.scan_library_embeddings(
                conn,
                encoder,
                limit=limit,
                batch_size=batch_size,
                on_progress=on_progress,
            )

    console.print(
        f"[green]Done.[/] Embedded {stats['embedded']} new track(s) "
        f"({stats['already_embedded']} already embedded, {stats['skipped']} skipped, "
        f"{stats['errors']} unreadable; {stats['total_tracks']} total in library)."
    )


@embed_app.command(name="landmarks")
def embed_landmarks(
    stratified: bool = typer.Option(
        True,
        "--stratified/--no-stratified",
        help="Sample broadly across diverse Discogs style buckets (required; anti-bias guard)",
    ),
    target: int = typer.Option(3000, "--target", min=1, help="Target total stratified landmark count"),
    model: str = typer.Option(embeddings.DEFAULT_MODEL_ID, "--model", help="Audio encoder model ID"),
    max_per_artist: int = typer.Option(2, "--max-per-artist", min=1, help="Max landmarks per artist"),
    concurrency: int = typer.Option(8, "--concurrency", min=1, max=16, help="Concurrent preview fetch/embed workers"),
) -> None:
    """Build a broad, stratified cosine.club landmark pool via 30s in-memory previews."""
    console = Console()
    if not stratified:
        console.print(
            "[red]Refused:[/] Hand-picked / non-stratified landmark lists cause confirmation bias "
            "and hub collapse. Use `--stratified` to sample broadly across diverse style buckets."
        )
        raise typer.Exit(code=2)

    try:
        encoder = embeddings.get_encoder(model, download=True)
    except (embeddings.AudioExtraMissingError, ValueError, FileNotFoundError) as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from None

    cfg = load_config()
    try:
        client = make_client(cfg)
    except CosineClientError as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from None

    try:
        with closing(client), closing(open_db(cfg.db_path)) as conn:
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                TaskProgressColumn(),
                console=console,
            ) as progress:
                task_id = progress.add_task("Building stratified landmarks...", total=target)

                def on_progress(done: int, total: int, label: str) -> None:
                    progress.update(task_id, completed=done, total=total, description=escape(label[:60]))

                stats = embeddings.build_stratified_landmarks(
                    conn,
                    client,
                    encoder,
                    target=target,
                    max_per_artist=max_per_artist,
                    concurrency=concurrency,
                    on_progress=on_progress,
                )
            audit = embeddings.audit_embedding_pool(conn, model_id=encoder.model_id)
    except CosineClientError as exc:
        console.print(f"[red]Error:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from None

    console.print(
        f"[green]Landmarks updated:[/] +{stats['added']} new "
        f"({stats['total_landmarks']}/{stats['target']} total, "
        f"{stats['skipped_no_preview']} without preview, {stats['errors']} decode errors)."
    )
    _render_audit(console, audit)


def _run_audit(model: str, json_output: bool) -> None:
    cfg = load_config()
    if cfg.db_path.exists():
        conn = open_db(cfg.db_path)
    else:
        conn = sqlite3.connect(":memory:")
    with closing(conn):
        audit = embeddings.audit_embedding_pool(conn, model_id=model)
    if json_output:
        typer.echo(json.dumps(asdict(audit), ensure_ascii=False))
        return
    _render_audit(Console(), audit)


@embed_app.command(name="audit")
def embed_audit(
    model: str = typer.Option(embeddings.DEFAULT_MODEL_ID, "--model", help="Audio encoder model ID"),
    json_output: bool = typer.Option(False, "--json", help="Emit audit metrics as JSON"),
) -> None:
    """Audit embedding coverage, diversity gate status, and pool hubness."""
    _run_audit(model, json_output)


@embed_app.command(name="status")
def embed_status(
    model: str = typer.Option(embeddings.DEFAULT_MODEL_ID, "--model", help="Audio encoder model ID"),
    json_output: bool = typer.Option(False, "--json", help="Emit pool status as JSON"),
) -> None:
    """Show embedding pool coverage, diversity gate status, and hubness stats."""
    _run_audit(model, json_output)


def _find_library_track(conn: sqlite3.Connection, query: str) -> tuple[int, str, str] | None:
    q = query.strip()
    if q.isdigit():
        row = conn.execute(
            "SELECT id, COALESCE(artist, ''), COALESCE(title, '') FROM tracks WHERE id = ?",
            (int(q),),
        ).fetchone()
        return (int(row[0]), str(row[1]), str(row[2])) if row else None

    if " - " in q:
        artist, title = (part.strip() for part in q.split(" - ", 1))
        row = conn.execute(
            """SELECT id, COALESCE(artist, ''), COALESCE(title, '') FROM tracks
               WHERE lower(COALESCE(artist, '')) = lower(?)
                 AND lower(COALESCE(title, '')) = lower(?)
               LIMIT 1""",
            (artist, title),
        ).fetchone()
        if row:
            return int(row[0]), str(row[1]), str(row[2])

    like = f"%{q}%"
    row = conn.execute(
        """SELECT id, COALESCE(artist, ''), COALESCE(title, '') FROM tracks
           WHERE COALESCE(artist, '') || ' - ' || COALESCE(title, '') LIKE ?
              OR COALESCE(title, '') LIKE ?
              OR COALESCE(artist, '') LIKE ?
           ORDER BY id LIMIT 1""",
        (like, like, like),
    ).fetchone()
    return (int(row[0]), str(row[1]), str(row[2])) if row else None


@embed_app.command(name="nearest")
def embed_nearest(
    query: str = typer.Argument(..., help="Library track ID or 'Artist - Title'"),
    k: int = typer.Option(5, "--k", min=1, help="Number of CSLS proxies to return"),
    model: str = typer.Option(embeddings.DEFAULT_MODEL_ID, "--model", help="Audio encoder model ID"),
    min_sim: float = typer.Option(embeddings.DEFAULT_MIN_SIM, "--min-sim", help="Minimum raw cosine similarity"),
    allow_small_pool: bool = typer.Option(
        False, "--allow-small-pool", help="Bypass the 1,000-track / 500-artist diversity gate"
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit results as JSON"),
) -> None:
    """Find the top-k CSLS-corrected indexed proxies for an embedded library track."""
    console = Console()
    cfg = load_config()
    if not cfg.db_path.exists():
        console.print("[red]No taste database found.[/] Run `cosine-digger taste-scan` first.")
        raise typer.Exit(code=1)

    with closing(open_db(cfg.db_path)) as conn:
        found = _find_library_track(conn, query)
        if found is None:
            console.print(f"[red]No library track matching[/] {escape(query)!r}")
            raise typer.Exit(code=1)
        track_id, artist, title = found
        vec = embeddings.load_embedding(conn, "library", str(track_id), model)
        if vec is None:
            console.print(
                f"[red]No stored {escape(model)} embedding for library track {track_id}[/] "
                f"({escape(artist)} - {escape(title)}). Run `cosine-digger embed scan` first."
            )
            raise typer.Exit(code=1)
        result = embeddings.nearest_indexed_proxies(
            conn,
            vec,
            model_id=model,
            exclude_library_id=track_id,
            top_k=k,
            min_sim=min_sim,
            allow_small_pool=allow_small_pool,
        )

    if json_output:
        payload = {
            "library_id": track_id,
            "artist": artist,
            "title": title,
            "model_id": model,
            **asdict(result),
        }
        typer.echo(json.dumps(payload, ensure_ascii=False))
        return

    console.print(f"\n[bold]Nearest indexed proxies for:[/] {escape(artist)} - {escape(title)} [dim](id={track_id})[/dim]")
    console.print(f"[dim]Pool: {result.pool_tracks} tracks / {result.pool_artists} artists[/dim]")
    if result.rank_1_sim is not None and result.rank_50_sim is not None and result.margin_1_50 is not None:
        console.print(
            f"[dim]Margin #1–#50: {result.rank_1_sim:.3f} − {result.rank_50_sim:.3f} = {result.margin_1_50:.3f}[/dim]"
        )
    for warning in result.warnings:
        console.print(f"[yellow]Warning:[/] {escape(warning)}")
    if not result.proxies:
        console.print("[yellow]No proxies returned.[/]")
        return

    table = Table(border_style="dim")
    table.add_column("Rank", justify="right")
    table.add_column("Artist - Title")
    table.add_column("Cosine ID")
    table.add_column("Source")
    table.add_column("Raw Cos", justify="right")
    table.add_column("CSLS", justify="right")
    for idx, proxy in enumerate(result.proxies, start=1):
        label = f"{proxy.artist} - {proxy.title}" if proxy.artist else proxy.title
        table.add_row(
            str(idx),
            escape(label),
            escape(proxy.cosine_id),
            proxy.entity_kind,
            f"{proxy.raw_sim:.4f}",
            f"{proxy.csls_score:.4f}",
        )
    console.print(table)
