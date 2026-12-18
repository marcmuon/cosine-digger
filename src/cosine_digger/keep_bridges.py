"""Keep-neighbor cache and unheard sonic-bridge discovery ("Near your keeps").

Caches per-keep cosine.club neighbor lists in ``keep_neighbor_fetches`` and
``keep_neighbors`` using safe non-transactional HTTP fetches, then ranks
unheard tracks that sit near 2+ effective keeps.
"""
from __future__ import annotations

from contextlib import closing
import json
import math
import sqlite3
from typing import Any

from . import api, storage, youtube
from .client import CosineClientError, CosineHTTPError
from .models import Track
from .playlists import Exclusions, PlanTrack, load_exclusions
from .profile import build_feed_profile
from .taste import normalize_artist
from .web.slice_library import _point, keeps_library

NEIGHBOR_LIMIT = 50
SYNC_BATCH = 40


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _json(value, fallback):
    try:
        parsed = json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback
    return parsed if isinstance(parsed, type(fallback)) else fallback


def _has_neighbor_tables(conn: sqlite3.Connection) -> bool:
    found = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('keep_neighbor_fetches', 'keep_neighbors')"
    ).fetchone()[0]
    return found == 2


def _cached_fetches(conn: sqlite3.Connection) -> dict[str, dict]:
    if not _has_neighbor_tables(conn):
        return {}
    return {
        row["track_key"]: row
        for row in storage._rows(
            conn,
            "SELECT track_key,cosine_id,requested,returned,fetched_at,error FROM keep_neighbor_fetches",
        )
    }


def _valid_cosine_id(cosine_id: str | None) -> bool:
    return bool(cosine_id and isinstance(cosine_id, str) and not cosine_id.startswith("yt:"))


def sync_keep_neighbors(
    db_path,
    client,
    *,
    limit: int = NEIGHBOR_LIMIT,
    force: bool = False,
    before: str | None = None,
    batch: int = SYNC_BATCH,
    track_keys: set[str] | None = None,
    redact=None,
) -> tuple[dict[str, Any], Exception | None]:
    """Cache each indexed keep's cosine.club top-``limit`` neighbors.

    One request per keep, none while a database transaction is open, and each
    keep commits immediately so a mid-batch failure preserves earlier lists.
    A 404 is recorded as an error on that keep without failing the batch.
    """
    started = before or storage._now_iso()
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        keeps = keeps_library(conn)["keeps"]
        cached = _cached_fetches(conn)

    if track_keys is not None:
        keeps = [k for k in keeps if k["track_key"] in track_keys]
    indexed = [keep for keep in keeps if _valid_cosine_id(keep.get("cosine_id"))]

    def is_due(keep: dict) -> bool:
        row = cached.get(keep["track_key"])
        if row is None:
            return True
        if row["fetched_at"] >= started:
            return False
        return bool(force or row["error"] or row["requested"] < limit or row["cosine_id"] != keep["cosine_id"])

    due = [keep for keep in indexed if is_due(keep)]
    report: dict[str, Any] = {
        "limit": limit,
        "keeps": len(keeps),
        "not_indexed": len(keeps) - len(indexed),
        "already_cached": len(indexed) - len(due),
        "fetched": 0,
        "unknown": 0,
        "remaining": len(due),
        "before": started,
    }
    failure: Exception | None = None

    for keep in due[:batch]:
        error: str | None = None
        neighbors = []
        try:
            neighbors = client.similar(keep["cosine_id"], limit=limit).similar_tracks
        except CosineHTTPError as exc:
            if exc.status_code != 404:
                failure = exc
                break
            raw_err = str(exc)
            error = redact(raw_err) if redact is not None else api.scrub(raw_err)
        except CosineClientError as exc:
            failure = exc
            break

        rows = []
        seen: set[str] = set()
        for track in neighbors:
            title = track.track or track.name
            neighbor_key = api._key(track.artist, title)
            if neighbor_key == keep["track_key"] or neighbor_key in seen:
                continue
            seen.add(neighbor_key)
            rows.append((
                keep["track_key"],
                len(rows) + 1,
                track.id,
                neighbor_key,
                track.artist,
                title,
                track.video_id,
                track.score,
            ))

        with closing(storage.connect(db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                conn.execute("DELETE FROM keep_neighbors WHERE track_key=?", (keep["track_key"],))
                conn.executemany(
                    "INSERT INTO keep_neighbors "
                    "(track_key,rank,neighbor_id,neighbor_key,artist,title,video_id,score) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    rows,
                )
                conn.execute(
                    """INSERT INTO keep_neighbor_fetches
                       (track_key,cosine_id,requested,returned,fetched_at,error)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(track_key) DO UPDATE SET
                         cosine_id=excluded.cosine_id,
                         requested=excluded.requested,
                         returned=excluded.returned,
                         fetched_at=excluded.fetched_at,
                         error=excluded.error""",
                    (keep["track_key"], keep["cosine_id"], limit, len(rows), storage._now_iso(), error),
                )
        report["unknown" if error else "fetched"] += 1
        report["remaining"] -= 1

    return report, failure


def _step_seed_sims(step: dict, pick: dict):
    route = _json(pick["route"], {})
    if route.get("hop") == 1 or route.get("attribution") == "via_parent":
        return
    scores = route.get("seed_scores")
    for point_id, score in scores.items() if isinstance(scores, dict) else ():
        seed = step["seed_keys"].get(point_id)
        sim = _number(score)
        if seed is not None and sim is not None and seed != pick["track_key"]:
            yield seed, sim


def _is_permanently_excluded(
    *,
    track_key: str,
    cosine_id: str | None,
    video_id: str | None,
    artist: str,
    ex: Exclusions,
    keep_keys: set[str],
) -> bool:
    """Check permanent exclusions (owned, muted, passed, kept) independent of served."""
    if track_key in keep_keys:
        return True
    ids = {i for i in (cosine_id, video_id) if i}
    if (cosine_id and cosine_id in ex.owned_ids) or track_key in ex.owned_keys:
        return True
    artist_norm = normalize_artist(artist or "")
    label = ex.artist_labels.get(artist_norm)
    if (
        artist_norm in ex.muted_artists
        or artist_norm in ex.muted_label_artists
        or (label and normalize_artist(label) in ex.muted_labels)
    ):
        return True
    if (ids & ex.passed_ids) or track_key in ex.passed_keys:
        return True
    if (ids & ex.kept_ids) or track_key in ex.kept_keys:
        return True
    return False


def compute_keep_bridges(
    conn: sqlite3.Connection,
    *,
    limit: int = 30,
    include_served: bool = True,
    min_keeps: int = 2,
    youtube_target: str | None = None,
    live_only: bool = False,
) -> dict[str, Any]:
    """Rank unheard tracks sitting near ``min_keeps`` or more effective keeps."""
    with storage._slice_read(conn):
        keeps = keeps_library(conn)["keeps"]
        keep_by_key = {keep["track_key"]: keep for keep in keeps}
        keep_keys = set(keep_by_key)
        profile = build_feed_profile(conn)
        ex = load_exclusions(conn, profile, scope="feed")
        fetches = _cached_fetches(conn)

        # candidate_key -> {artist, title, cosine_id, video_id, play, sources, matches: {keep_key: sim}}
        candidates: dict[str, dict[str, Any]] = {}
        play_by_key: dict[str, dict[str, Any]] = {}

        # Read step picks for play occurrences (and step-history fallback when not live_only)
        steps = storage._rows(
            conn,
            "SELECT id,dig_id,number,origins FROM steps ORDER BY number",
        )
        step_by_id = {}
        for step in steps:
            origins = [p for p in _json(step["origins"], []) if isinstance(p, dict)]
            step["seed_keys"] = {
                p["point_id"]: p["track_key"]
                for p in origins
                if p.get("kind") == "track"
                and isinstance(p.get("track_key"), str)
                and isinstance(p.get("point_id"), str)
            }
            step_by_id[step["id"]] = step

        picks = storage._rows(
            conn,
            """SELECT p.step_id,p.rank,p.track_key,p.artist,p.title,p.cosine_id,p.video_id,p.route,s.dig_id
               FROM step_picks p JOIN steps s ON s.id=p.step_id JOIN digs d ON d.id=s.dig_id
               ORDER BY d.created_at,d.id,s.number,p.rank""",
        )
        for pick in picks:
            pkey = pick["track_key"]
            play_by_key[pkey] = {"dig_id": pick["dig_id"], "step_id": pick["step_id"], "rank": pick["rank"]}
            if not live_only:
                step = step_by_id.get(pick["step_id"])
                if step:
                    for seed_key, sim in _step_seed_sims(step, pick):
                        if seed_key in keep_by_key and pkey not in keep_by_key:
                            entry = candidates.setdefault(
                                pkey,
                                {
                                    "track_key": pkey,
                                    "artist": pick["artist"] or "",
                                    "title": pick["title"] or "",
                                    "cosine_id": pick["cosine_id"],
                                    "video_id": pick["video_id"],
                                    "sources": set(),
                                    "matches": {},
                                },
                            )
                            entry["sources"].add("step")
                            if sim > entry["matches"].get(seed_key, -1.0):
                                entry["matches"][seed_key] = sim

        if _has_neighbor_tables(conn):
            for row in storage._rows(
                conn,
                "SELECT track_key,rank,neighbor_id,neighbor_key,artist,title,video_id,score "
                "FROM keep_neighbors ORDER BY track_key,rank",
            ):
                kkey = row["track_key"]
                nkey = row["neighbor_key"]
                sim = _number(row["score"])
                if kkey not in keep_by_key or nkey == kkey or nkey in keep_by_key or sim is None:
                    continue
                entry = candidates.setdefault(
                    nkey,
                    {
                        "track_key": nkey,
                        "artist": row["artist"] or "",
                        "title": row["title"] or "",
                        "cosine_id": row["neighbor_id"],
                        "video_id": row["video_id"],
                        "sources": set(),
                        "matches": {},
                    },
                )
                entry["sources"].add("live")
                if row["neighbor_id"] and not entry["cosine_id"]:
                    entry["cosine_id"] = row["neighbor_id"]
                if row["video_id"] and not entry["video_id"]:
                    entry["video_id"] = row["video_id"]
                if sim > entry["matches"].get(kkey, -1.0):
                    entry["matches"][kkey] = sim

        legacy = storage.legacy_judgments(conn) if candidates else {}
        ranked = []
        for nkey, entry in candidates.items():
            if len(entry["matches"]) < min_keeps:
                continue
            if _is_permanently_excluded(
                track_key=nkey,
                cosine_id=entry["cosine_id"],
                video_id=entry["video_id"],
                artist=entry["artist"],
                ex=ex,
                keep_keys=keep_keys,
            ):
                continue
            ids = {i for i in (entry["cosine_id"], entry["video_id"]) if i}
            already_served = bool((ids & ex.served_ids) or nkey in ex.served_keys)
            if already_served and not include_served:
                continue
            matched_keeps = sorted(
                (
                    {
                        "track_key": kkey,
                        "artist": keep_by_key[kkey]["artist"],
                        "title": keep_by_key[kkey]["title"],
                        "sim": round(sim, 4),
                    }
                    for kkey, sim in entry["matches"].items()
                ),
                key=lambda m: (-m["sim"], m["artist"].casefold(), m["title"].casefold()),
            )
            sims = [m["sim"] for m in matched_keeps]
            keeps_matched = len(matched_keeps)
            min_sim = min(sims)
            mean_sim = sum(sims) / keeps_matched
            control = storage._row(conn, "SELECT revision FROM judgment_controls WHERE track_key=?", (nkey,))
            judgment = {
                **storage.effective_judgment(conn, nkey, legacy=legacy),
                "revision": control["revision"] if control else 0,
            }
            ranked.append({
                "track_key": nkey,
                "artist": entry["artist"],
                "title": entry["title"],
                "cosine_id": entry["cosine_id"],
                "video_id": entry["video_id"],
                "youtube_url": youtube.watch_url(entry["video_id"], target=youtube_target)
                if entry["video_id"]
                else None,
                "keeps_matched": keeps_matched,
                "min_sim": round(min_sim, 4),
                "mean_sim": round(mean_sim, 4),
                "max_sim": round(max(sims), 4),
                "matched_keeps": matched_keeps,
                "already_served": already_served,
                "sources": sorted(entry["sources"]),
                "play": play_by_key.get(nkey),
                "point": _point(nkey, entry, indexed=_valid_cosine_id(entry["cosine_id"])),
                "judgment": judgment,
            })

        ranked.sort(
            key=lambda item: (
                -item["keeps_matched"],
                -item["min_sim"],
                -item["mean_sim"],
                item["artist"].casefold(),
                item["title"].casefold(),
                item["track_key"],
            )
        )

        indexed_keeps = [k for k in keeps if _valid_cosine_id(k.get("cosine_id"))]
        cached_ok = [
            fetches[k["track_key"]]
            for k in indexed_keeps
            if k["track_key"] in fetches and not fetches[k["track_key"]]["error"]
            and fetches[k["track_key"]]["cosine_id"] == k["cosine_id"]
        ]
        failed_keeps = [
            fetches[k["track_key"]]
            for k in indexed_keeps
            if k["track_key"] in fetches and fetches[k["track_key"]]["error"]
        ]
        uncached = len(indexed_keeps) - len(cached_ok)
        return {
            "tracks": ranked[:limit],
            "total_matches": len(ranked),
            "sync": {
                "keeps_total": len(keeps),
                "keeps_indexed": len(indexed_keeps),
                "keeps_cached": len(cached_ok),
                "keeps_uncached": max(0, uncached),
                "keeps_failed": len(failed_keeps),
                "last_fetched_at": max((f["fetched_at"] for f in cached_ok), default=None),
                "batch": SYNC_BATCH,
            },
        }


def bridge_plan_tracks(
    conn: sqlite3.Connection,
    ex: Exclusions,
    *,
    limit: int = 12,
    min_similarity: float = 0.70,
) -> list[PlanTrack]:
    """Optional playlist stream from cached ``keep_neighbors`` (0 slots if uncached)."""
    if limit <= 0 or not _has_neighbor_tables(conn):
        return []
    count = conn.execute("SELECT COUNT(*) FROM keep_neighbors").fetchone()[0]
    if not count:
        return []
    data = compute_keep_bridges(conn, limit=limit * 3, include_served=False, min_keeps=2, live_only=True)
    out: list[PlanTrack] = []
    for item in data["tracks"]:
        if not item.get("video_id"):
            continue
        if item["min_sim"] < min_similarity:
            continue
        track = Track(
            id=item["cosine_id"] or f"yt:{item['video_id']}",
            name=item["title"],
            artist=item["artist"],
            track=item["title"],
            video_id=item["video_id"],
        )
        if ex.reason(track) is not None:
            continue
        matched = item["matched_keeps"]
        summary = ", ".join(
            f"{m['artist'] or m['title']} ({m['sim']:.2f})" for m in matched[:3]
        )
        why = f"Near {item['keeps_matched']} of your keeps: {summary}"
        out.append(
            PlanTrack(
                track=track,
                score=float(item["min_sim"]),
                why=why,
                matched_seeds=[f"{m['artist']} - {m['title']}" if m["artist"] else m["title"] for m in matched],
                via="bridge",
                hop=0,
                source="bridge",
                max_sim=float(item["max_sim"]),
            )
        )
        if len(out) >= limit:
            break
    return out
