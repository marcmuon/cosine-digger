#!/usr/bin/env python3
"""Two-part evaluation script for Approach A (Acoustic Rosetta Stone).

Explicitly separates:
  (a) Plumbing & Collapse Check — hold-out Recall@25 / Jaccard@25 vs true
      cosine.club neighbors (reported BOTH end-to-end including misses and
      conditional on matched seeds), using production single-origin fusion,
      recording-key + video-id alias exclusion, hub collapse rate, rank
      #1-#50 margin, and hop-1 proxy sim vs hop-2 direct audio sim.
      NOTE: Plumbing metrics verify retrieval mechanics only; they are NEVER
      evidence that recommendations are musically good.
  (b) Blind Human Listening Sheet — exports 10-15 recommendations in Markdown
      with proxy/model provenance hidden (plus a separate key file) so a listener
      can judge musical character directly. Cohorts are never silently mixed.

Usage:
    uv run python scripts/eval_rosetta.py --n 30 --sheet-out artifacts/rosetta_listening_sheet.md
"""

from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path
import random
import sqlite3
import sys
from typing import Any

from cosine_digger import api, embeddings
from cosine_digger.config import load_config
from cosine_digger.fusion import fuse_move_tracks
from cosine_digger.slice_types import MoveCandidate


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate Acoustic Rosetta Stone (plumbing/collapse + blind human listening sheet)."
    )
    parser.add_argument("--db", type=Path, default=None, help="Path to taste SQLite DB (default: configured db_path)")
    parser.add_argument("--model", default=embeddings.DEFAULT_MODEL_ID, help="Hop-1 embedding model ID")
    parser.add_argument(
        "--hop2-model",
        default=None,
        help="Optional Hop-2 direct audio re-ranking model ID (e.g. mert or laion-clap) to compare against --model",
    )
    parser.add_argument("--n", type=int, default=30, help="Number of indexed tracks to hold out for plumbing check")
    parser.add_argument(
        "--unindexed-folder",
        default=None,
        help="Optional folder/album substring of unindexed local tracks for collapse check & blind sheet",
    )
    parser.add_argument("--k", type=int, default=5, help="CSLS proxies per seed")
    parser.add_argument("--min-sim", type=float, default=embeddings.DEFAULT_MIN_SIM, help="Minimum raw cosine sim")
    parser.add_argument("--limit", type=int, default=25, help="Top-N recommendations for Recall@N / Jaccard@N")
    parser.add_argument(
        "--allow-small-pool",
        action="store_true",
        help="Bypass the 1,000-track / 500-artist minimum diversity gate (debugging only)",
    )
    parser.add_argument(
        "--sheet-out",
        type=Path,
        default=Path("artifacts/rosetta_listening_sheet.md"),
        help="Output path for the blind human listening sheet Markdown",
    )
    parser.add_argument("--sheet-picks", type=int, default=15, help="Number of blind picks to export (10-15)")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    return parser.parse_args(argv)


def _select_indexed_holdouts(
    conn: sqlite3.Connection, model_id: str, n: int, rng: random.Random
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT t.id, t.artist, t.title, t.cosine_track_id, t.path, te.dim, te.vector
           FROM tracks t
           JOIN track_embeddings te
             ON te.entity_kind = 'library'
            AND te.entity_id = CAST(t.id AS TEXT)
            AND te.model_id = ?
           WHERE t.cosine_verified = 1
             AND t.cosine_track_id IS NOT NULL
             AND trim(t.cosine_track_id) != ''
           ORDER BY t.id""",
        (model_id,),
    ).fetchall()
    items = [
        {
            "library_id": int(r[0]),
            "artist": r[1] or "",
            "title": r[2] or "",
            "cosine_id": str(r[3]),
            "path": r[4] or "",
            "vector": embeddings.unpack_vector(r[6], int(r[5])),
        }
        for r in rows
    ]
    rng.shuffle(items)
    return items[:n]


def _select_unindexed_tracks(
    conn: sqlite3.Connection, model_id: str, folder_filter: str
) -> list[dict[str, Any]]:
    like = f"%{folder_filter}%"
    rows = conn.execute(
        """SELECT t.id, t.artist, t.title, t.path, te.dim, te.vector
           FROM tracks t
           JOIN track_embeddings te
             ON te.entity_kind = 'library'
            AND te.entity_id = CAST(t.id AS TEXT)
            AND te.model_id = ?
           WHERE (t.cosine_verified IS NULL OR t.cosine_verified = 0)
             AND (t.path LIKE ? OR COALESCE(t.folder, '') LIKE ? OR COALESCE(t.album, '') LIKE ?)
           ORDER BY t.id""",
        (model_id, like, like, like),
    ).fetchall()
    return [
        {
            "library_id": int(r[0]),
            "artist": r[1] or "",
            "title": r[2] or "",
            "path": r[3] or "",
            "vector": embeddings.unpack_vector(r[5], int(r[4])),
        }
        for r in rows
    ]


def _filter_excluded_candidates(
    candidates: list[MoveCandidate],
    *,
    exclude_ids: set[str],
    exclude_keys: set[str],
    exclude_videos: set[str],
) -> list[MoveCandidate]:
    """Exclude self/proxy recordings by cosine ID, recording track_key, and video_id aliases."""
    kept: list[MoveCandidate] = []
    seen_artists: set[str] = set()
    for cand in candidates:
        t = cand.ranked.track
        tkey = api.track_key(t)
        aliases = cand.route.get("aliases") or [{"cosine_id": t.id, "video_id": t.video_id}]
        alias_ids = {a["cosine_id"] for a in aliases if a.get("cosine_id")} | {t.id}
        alias_videos = {a["video_id"] for a in aliases if a.get("video_id")}
        if t.video_id:
            alias_videos.add(t.video_id)
        if (alias_ids & exclude_ids) or (tkey != "|" and tkey in exclude_keys) or (alias_videos & exclude_videos):
            continue
        art_key = t.artist.strip().lower()
        if art_key and art_key in seen_artists:
            continue
        if art_key:
            seen_artists.add(art_key)
        kept.append(cand)
    return kept


def _bridge_single_origin(
    proxies: list[embeddings.ProxyMatch],
    client: Any,
    *,
    exclude_ids: set[str],
    exclude_keys: set[str],
    exclude_videos: set[str],
    limit_per_seed: int = 100,
) -> list[MoveCandidate]:
    """Run production single-origin fusion across proxies and exclude self/proxy aliases."""
    proxy_ids = [p.cosine_id for p in proxies]
    proxy_priors = {p.cosine_id: max(0.05, float(p.raw_sim)) for p in proxies}
    candidates = fuse_move_tracks(
        proxy_ids,
        client,
        seed_to_origin={pid: "seed" for pid in proxy_ids},
        origin_order=["seed"],
        limit_per_seed=limit_per_seed,
        seed_priors=proxy_priors,
        ignorable_404_seeds=set(proxy_ids),
    )
    all_exclude_ids = set(exclude_ids) | set(proxy_ids)
    all_exclude_keys = set(exclude_keys) | {
        api._key(p.artist, p.title) for p in proxies if p.artist and p.title
    }
    all_exclude_videos = set(exclude_videos) | {p.video_id for p in proxies if p.video_id}
    return _filter_excluded_candidates(
        candidates,
        exclude_ids=all_exclude_ids,
        exclude_keys=all_exclude_keys,
        exclude_videos=all_exclude_videos,
    )


def _evaluate_hop2(
    conn: sqlite3.Connection,
    seed_vec: Any,
    candidates: list[MoveCandidate],
    *,
    proxy_sim: float,
    model_id: str,
    encoder: embeddings.AudioEncoder | None,
) -> tuple[list[MoveCandidate], float | None, list[dict]]:
    cand_vecs: dict[str, Any] = {}
    for cand in candidates[:75]:
        vec = embeddings.get_or_embed_catalog_track(
            conn, cand.ranked.track, encoder, model_id=model_id
        )
        if vec is not None:
            cand_vecs[cand.ranked.track.id] = vec
    reranked, notes = embeddings.rerank_candidates_by_seed_audio(
        candidates,
        {"seed": seed_vec},
        cand_vecs,
        proxy_sims_by_origin={"seed": proxy_sim},
        model_id=model_id,
    )
    top_direct = [
        float(c.route["direct_audio_sim"])
        for c in reranked[:10]
        if c.route.get("direct_audio_sim") is not None
    ]
    mean_direct = (sum(top_direct) / len(top_direct)) if top_direct else None
    return reranked, mean_direct, notes


def _write_blind_listening_sheet(
    picks: list[dict[str, Any]],
    sheet_path: Path,
    rng: random.Random,
    max_picks: int,
) -> tuple[Path, Path]:
    selected = list(picks)
    rng.shuffle(selected)
    selected = selected[: max(1, max_picks)]

    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    key_path = sheet_path.with_name(f"{sheet_path.stem}_key{sheet_path.suffix or '.md'}")

    sheet_lines = [
        "# Blind Human Listening Sheet — Acoustic Rosetta Stone",
        "",
        "Rate each recommendation purely on **musical & emotional character** relative to the seed track.",
        "All proxy tracks, similarity scores, and model names are intentionally hidden in this sheet.",
        "",
        "| Pick | Seed Track | Recommended Track | Listen | Character (1–5) | Keep? (Y/N) | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    key_lines = [
        "# Blind Listening Sheet — Provenance Key (Open AFTER Rating)",
        "",
        "| Pick | Seed Track | Recommended Track | Method / Hop-2 Model | Proxies Used | Hop-1 Proxy Sim | Hop-2 Direct Sim | Pre→Post Rank |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for idx, item in enumerate(selected, start=1):
        pick_id = f"Pick #{idx:02d}"
        yt = f"[YouTube](https://youtu.be/{item['video_id']})" if item.get("video_id") else "—"
        sheet_lines.append(
            f"| {pick_id} | {item['seed_label']} | {item['rec_label']} | {yt} | | | |"
        )
        direct_str = f"{item['direct_sim']:.3f}" if item.get("direct_sim") is not None else "n/a"
        key_lines.append(
            f"| {pick_id} | {item['seed_label']} | {item['rec_label']} | {item['method']} | "
            f"{item['proxies']} | {item['proxy_sim']:.3f} | {direct_str} | "
            f"{item['pre_rank']}→{item['post_rank']} |"
        )

    sheet_path.write_text("\n".join(sheet_lines) + "\n", encoding="utf-8")
    key_path.write_text("\n".join(key_lines) + "\n", encoding="utf-8")
    return sheet_path, key_path


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    rng = random.Random(args.seed)
    cfg = load_config()
    db_path = args.db or cfg.db_path
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    hop1_encoder = None
    hop2_encoder = None
    if embeddings.has_audio_extra():
        try:
            hop1_encoder = embeddings.get_encoder(args.model, download=False)
        except Exception:
            hop1_encoder = None
        if args.hop2_model and args.hop2_model != args.model:
            try:
                hop2_encoder = embeddings.get_encoder(args.hop2_model, download=False)
            except Exception:
                hop2_encoder = None

    with closing(api.open_db(db_path)) as conn:
        audit = embeddings.audit_embedding_pool(conn, model_id=args.model)
        print("=" * 72)
        print("PART (A): PLUMBING & COLLAPSE DIAGNOSTICS")
        print("NOTE: Recall@25 & Jaccard verify retrieval plumbing ONLY — NEVER musical quality.")
        print("=" * 72)
        print(
            f"Pool ({args.model}): {audit.pool_tracks} tracks / {audit.pool_artists} artists "
            f"(gate >= {audit.min_pool_tracks}/{audit.min_pool_artists}: "
            f"{'PASS' if audit.passes_gate else 'FAIL'})"
        )
        if not audit.passes_gate and not args.allow_small_pool:
            print(
                "Refusing evaluation on undersized pool. Build a broad stratified pool first "
                "(`cosine-digger embed landmarks --stratified --target 3000`) or pass --allow-small-pool.",
                file=sys.stderr,
            )
            return 2

        holdouts = _select_indexed_holdouts(conn, args.model, args.n, rng)
        if not holdouts:
            print("No embedded verified library tracks available for hold-out evaluation.", file=sys.stderr)
            return 1

        recalls_pre_e2e: list[float] = []
        jaccards_pre_e2e: list[float] = []
        recalls_post_e2e: list[float] = []
        jaccards_post_e2e: list[float] = []
        recalls_pre_cond: list[float] = []
        jaccards_pre_cond: list[float] = []
        recalls_post_cond: list[float] = []
        jaccards_post_cond: list[float] = []
        margins: list[float] = []
        flat_count = 0
        hop1_sims: list[float] = []
        hop2_sims: list[float] = []
        hop2_alt_sims: list[float] = []
        proxy_results_by_seed: dict[str, embeddings.ProxySearchResult] = {}
        holdout_blind: list[dict[str, Any]] = []
        unindexed_blind: list[dict[str, Any]] = []
        unindexed_count = 0

        with api.make_client(cfg) as client:
            for item in holdouts:
                seed_label = f"{item['artist']} - {item['title']}"
                seed_key = api._key(item["artist"], item["title"])
                truth_resp = client.similar(item["cosine_id"], limit=args.limit)
                seed_video = truth_resp.source_track.video_id if truth_resp.source_track else None
                truth_keys = {
                    api.track_key(t) for t in truth_resp.similar_tracks
                    if api.track_key(t) != "|" and api.track_key(t) != seed_key
                }
                if not truth_keys:
                    continue

                res = embeddings.nearest_indexed_proxies(
                    conn,
                    item["vector"],
                    model_id=args.model,
                    exclude_library_id=item["library_id"],
                    exclude_cosine_ids={item["cosine_id"]},
                    exclude_recording_keys={seed_key} - {"|"},
                    top_k=args.k,
                    min_sim=args.min_sim,
                    allow_small_pool=args.allow_small_pool,
                )
                proxy_results_by_seed[seed_label] = res
                if res.margin_1_50 is not None:
                    margins.append(res.margin_1_50)
                if res.flat_margin:
                    flat_count += 1
                if not res.proxies:
                    recalls_pre_e2e.append(0.0)
                    jaccards_pre_e2e.append(0.0)
                    recalls_post_e2e.append(0.0)
                    jaccards_post_e2e.append(0.0)
                    continue

                top_proxy_sim = res.proxies[0].raw_sim
                hop1_sims.append(top_proxy_sim)

                bridged = _bridge_single_origin(
                    res.proxies,
                    client,
                    exclude_ids={item["cosine_id"]},
                    exclude_keys={seed_key} - {"|"},
                    exclude_videos={seed_video} if seed_video else set(),
                    limit_per_seed=100,
                )
                pre_keys = {
                    api.track_key(c.ranked.track) for c in bridged[: args.limit]
                    if api.track_key(c.ranked.track) != "|"
                }
                r_pre = len(pre_keys & truth_keys) / len(truth_keys)
                j_pre = len(pre_keys & truth_keys) / max(1, len(pre_keys | truth_keys))
                recalls_pre_e2e.append(r_pre)
                jaccards_pre_e2e.append(j_pre)
                recalls_pre_cond.append(r_pre)
                jaccards_pre_cond.append(j_pre)

                reranked, mean_direct, _notes = _evaluate_hop2(
                    conn,
                    item["vector"],
                    bridged,
                    proxy_sim=top_proxy_sim,
                    model_id=args.model,
                    encoder=hop1_encoder,
                )
                post_keys = {
                    api.track_key(c.ranked.track) for c in reranked[: args.limit]
                    if api.track_key(c.ranked.track) != "|"
                }
                r_post = len(post_keys & truth_keys) / len(truth_keys)
                j_post = len(post_keys & truth_keys) / max(1, len(post_keys | truth_keys))
                recalls_post_e2e.append(r_post)
                jaccards_post_e2e.append(j_post)
                recalls_post_cond.append(r_post)
                jaccards_post_cond.append(j_post)
                if mean_direct is not None:
                    hop2_sims.append(mean_direct)

                if args.hop2_model and args.hop2_model != args.model:
                    alt_seed_vec = embeddings.load_embedding(
                        conn, "library", str(item["library_id"]), args.hop2_model
                    )
                    if alt_seed_vec is not None:
                        _, alt_direct, _ = _evaluate_hop2(
                            conn,
                            alt_seed_vec,
                            bridged,
                            proxy_sim=top_proxy_sim,
                            model_id=args.hop2_model,
                            encoder=hop2_encoder,
                        )
                        if alt_direct is not None:
                            hop2_alt_sims.append(alt_direct)

                pre_rank_map = {c.ranked.track.id: i + 1 for i, c in enumerate(bridged)}
                proxy_summary = ", ".join(f"{p.artist} - {p.title}" for p in res.proxies[:3])
                for post_rank, cand in enumerate(reranked[:2], start=1):
                    t = cand.ranked.track
                    holdout_blind.append(
                        {
                            "seed_label": seed_label,
                            "rec_label": f"{t.artist} - {t.track or t.name}",
                            "video_id": t.video_id,
                            "method": f"holdout+hop2({args.model})",
                            "proxies": proxy_summary,
                            "proxy_sim": top_proxy_sim,
                            "direct_sim": cand.route.get("direct_audio_sim"),
                            "pre_rank": pre_rank_map.get(t.id, "?"),
                            "post_rank": post_rank,
                        }
                    )

            unindexed_collapse = None
            if args.unindexed_folder is not None:
                unindexed = _select_unindexed_tracks(conn, args.model, args.unindexed_folder) if args.unindexed_folder else []
                unindexed_count = len(unindexed)
                unindexed_results: dict[str, embeddings.ProxySearchResult] = {}
                for item in unindexed:
                    seed_label = f"{item['artist']} - {item['title']}"
                    seed_key = api._key(item["artist"], item["title"])
                    res = embeddings.nearest_indexed_proxies(
                        conn,
                        item["vector"],
                        model_id=args.model,
                        exclude_library_id=item["library_id"],
                        exclude_recording_keys={seed_key} - {"|"},
                        top_k=args.k,
                        min_sim=args.min_sim,
                        allow_small_pool=args.allow_small_pool,
                    )
                    unindexed_results[seed_label] = res
                    if not res.proxies:
                        continue
                    bridged = _bridge_single_origin(
                        res.proxies,
                        client,
                        exclude_ids=set(),
                        exclude_keys={seed_key} - {"|"},
                        exclude_videos=set(),
                        limit_per_seed=100,
                    )
                    reranked, _, _ = _evaluate_hop2(
                        conn,
                        item["vector"],
                        bridged,
                        proxy_sim=res.proxies[0].raw_sim,
                        model_id=args.model,
                        encoder=hop1_encoder,
                    )
                    pre_rank_map = {c.ranked.track.id: i + 1 for i, c in enumerate(bridged)}
                    proxy_summary = ", ".join(f"{p.artist} - {p.title}" for p in res.proxies[:3])
                    for post_rank, cand in enumerate(reranked[:3], start=1):
                        t = cand.ranked.track
                        unindexed_blind.append(
                            {
                                "seed_label": seed_label,
                                "rec_label": f"{t.artist} - {t.track or t.name}",
                                "video_id": t.video_id,
                                "method": f"unindexed+hop2({args.model})",
                                "proxies": proxy_summary,
                                "proxy_sim": res.proxies[0].raw_sim,
                                "direct_sim": cand.route.get("direct_audio_sim"),
                                "pre_rank": pre_rank_map.get(t.id, "?"),
                                "post_rank": post_rank,
                            }
                        )
                unindexed_collapse = embeddings.check_batch_collapse(unindexed_results)

        collapse = embeddings.check_batch_collapse(proxy_results_by_seed)

    def _avg(vals: list[float]) -> str:
        return f"{sum(vals) / len(vals):.3f}" if vals else "n/a"

    print(f"Held-out seeds evaluated:              {len(recalls_pre_e2e)} (matched: {collapse.matched_seeds})")
    print(f"End-to-end Recall@{args.limit} (pre-hop2):   {_avg(recalls_pre_e2e)}  [conditional: {_avg(recalls_pre_cond)}]")
    print(f"End-to-end Jaccard@{args.limit} (pre-hop2):  {_avg(jaccards_pre_e2e)}  [conditional: {_avg(jaccards_pre_cond)}]")
    print(f"End-to-end Recall@{args.limit} (post-hop2):  {_avg(recalls_post_e2e)}  [conditional: {_avg(recalls_post_cond)}]")
    print(f"End-to-end Jaccard@{args.limit} (post-hop2): {_avg(jaccards_post_e2e)}  [conditional: {_avg(jaccards_post_cond)}]")
    print(f"Mean rank #1–#50 margin:               {_avg(margins)} (flat-margin flags: {flat_count})")
    print(f"Mean hop-1 proxy sim:                  {_avg(hop1_sims)}")
    print(f"Mean hop-2 direct sim ({args.model}): {_avg(hop2_sims)}")
    if args.hop2_model and args.hop2_model != args.model:
        print(f"Mean hop-2 direct sim ({args.hop2_model}): {_avg(hop2_alt_sims)}")
    print(
        f"Batch hub collapse rate:               {collapse.collapse_rate:.1%} "
        f"(top proxy: {collapse.top_proxy_label or 'none'}, collapsed={collapse.collapsed})"
    )
    if collapse.warning:
        print(f"WARNING: {collapse.warning}")
    if unindexed_collapse is not None:
        print(
            f"Unindexed cohort ({args.unindexed_folder!r}): {unindexed_count} track(s), "
            f"collapse rate {unindexed_collapse.collapse_rate:.1%} "
            f"(top proxy: {unindexed_collapse.top_proxy_label or 'none'}, collapsed={unindexed_collapse.collapsed})"
        )
        if unindexed_collapse.warning:
            print(f"WARNING: {unindexed_collapse.warning}")

    print("\n" + "=" * 72)
    print("PART (B): BLIND HUMAN LISTENING SHEET")
    print("=" * 72)
    if args.unindexed_folder is not None:
        if unindexed_blind:
            sheet_file, key_file = _write_blind_listening_sheet(
                unindexed_blind, args.sheet_out, rng, args.sheet_picks
            )
            print(f"Blind listening sheet (unindexed cohort) written to: {sheet_file}")
            print(f"Provenance key written to:                           {key_file}")
        else:
            print(
                f"Requested unindexed cohort {args.unindexed_folder!r} produced 0 bridged picks "
                f"({unindexed_count} matching embedded tracks); no blind sheet written (cohorts kept separate)."
            )
    elif holdout_blind:
        sheet_file, key_file = _write_blind_listening_sheet(
            holdout_blind, args.sheet_out, rng, args.sheet_picks
        )
        print(f"Blind listening sheet (holdout cohort) written to: {sheet_file}")
        print(f"Provenance key written to:                         {key_file}")
    else:
        print("No bridged picks available to build a blind listening sheet.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
