"""Library label adapters, independent of routes and either job runtime."""

from collections import defaultdict
from contextlib import closing
import json

from .. import api, storage, taste


def _pick_meta(pick):
    """A pick's display fields, preferring facts from any ready occurrence."""
    facts = {}
    if pick["facts_state"] == "ready" and pick["facts"]:
        try:
            candidate = json.loads(pick["facts"])
        except (TypeError, ValueError):
            candidate = {}
        if isinstance(candidate, dict):
            facts = candidate
    year = facts.get("year")
    styles = facts.get("styles")
    if not isinstance(styles, list):
        styles = []
    return {
        "artist": pick["artist"] or "",
        "title": pick["title"] or "",
        "cosine_id": pick["cosine_id"],
        "video_id": pick["video_id"],
        "year": year if isinstance(year, int) and not isinstance(year, bool) else None,
        "styles": list(dict.fromkeys(style.strip() for style in styles or []
                                     if isinstance(style, str) and style.strip())),
    }


def _point(key, meta, *, indexed):
    artist, title = meta.get("artist") or "", meta.get("title") or ""
    name = f"{artist} - {title}" if artist else title or key
    return {"point_id": f"track:{key}", "kind": "track", "name": name, "track_key": key,
            "artist": artist or None, "title": title or None,
            "cosine_id": meta.get("cosine_id") if indexed else None,
            "video_id": meta.get("video_id"), "indexed": True if indexed else None}


def digs_library(conn) -> dict:
    """Every dig with two different current-state keep counts.

    kept_here counts decisions made in this dig's steps. keeps_seen counts every
    effectively kept track that appears in the dig's steps, wherever it was kept.
    Legacy keeps have no step and can be seen, but were not decided in a dig.
    """
    with storage._slice_read(conn):
        digs = storage._rows(conn, "SELECT id,name,created_at FROM digs ORDER BY created_at DESC,id")
        steps = storage._rows(conn, "SELECT id,dig_id,number,parent_id FROM steps ORDER BY dig_id,number")
        picks = storage._rows(conn, "SELECT p.step_id,p.track_key FROM step_picks p "
                                    "JOIN steps s ON s.id=p.step_id ORDER BY s.dig_id,s.number,p.rank")
        steps_by_dig = defaultdict(list)
        keys_by_dig = defaultdict(set)
        step_dig = {}
        for step in steps:
            steps_by_dig[step["dig_id"]].append(step)
            step_dig[step["id"]] = step["dig_id"]
        for pick in picks:
            keys_by_dig[step_dig[pick["step_id"]]].add(pick["track_key"])
        legacy = storage.legacy_judgments(conn)
        effective = {}

        def verdict(key):
            if key not in effective:
                effective[key] = storage.effective_judgment(conn, key, legacy=legacy)
            return effective[key]

        result = []
        for dig in digs:
            dig_steps = steps_by_dig.get(dig["id"], [])
            step_ids = {step["id"] for step in dig_steps}
            seen, kept_here = set(), set()
            for key in keys_by_dig.get(dig["id"], ()):
                judgment = verdict(key)
                if judgment["verdict"] == "keep":
                    seen.add(key)
                    if judgment["step_id"] in step_ids:
                        kept_here.add(key)
            last = dig_steps[-1] if dig_steps else None
            root = next((step for step in dig_steps if step["parent_id"] is None), None)
            result.append({
                "id": dig["id"], "name": dig["name"], "created_at": dig["created_at"],
                "step_count": len(dig_steps),
                "root_step_id": root["id"] if root else None,
                "last_step_id": last["id"] if last else None,
                "last_step_number": last["number"] if last else None,
                "kept_here_count": len(kept_here),
                "keeps_seen_count": len(seen),
            })
        return {"digs": result}


def keeps_library(conn) -> dict:
    """Every effective keep, newest first, with its source and recurrence signals.

    A keep is a current GUI keep or an unsuppressed legacy save that no GUI
    judgment overrides. Steps are counted separately from digs: several
    occurrences inside one dig are one seen dig and a multi-step recurrence.
    """
    with storage._slice_read(conn):
        picks = storage._rows(conn, """SELECT p.step_id,p.rank,p.track_key,p.artist,p.title,p.cosine_id,
                p.video_id,p.facts,p.facts_state,s.number AS step_number,s.dig_id,
                d.name AS dig_name,d.created_at AS dig_created_at
            FROM step_picks p JOIN steps s ON s.id=p.step_id JOIN digs d ON d.id=s.dig_id
            ORDER BY COALESCE(s.picks_done_at,s.finished_at,s.started_at,d.created_at),
                     d.created_at,d.id,s.number,p.rank""")
        steps = {row["id"]: row for row in storage._rows(
            conn, "SELECT s.id,s.dig_id,s.number,d.name AS dig_name FROM steps s JOIN digs d ON d.id=s.dig_id")}
        by_key = defaultdict(list)
        for pick in picks:
            by_key[pick["track_key"]].append(pick)
        meta_by_key = {}
        for key, rows in by_key.items():
            latest = rows[-1]
            ready = next((row for row in reversed(rows) if row["facts_state"] == "ready"), None)
            meta = _pick_meta(ready or latest)
            meta["artist"], meta["title"] = latest["artist"] or "", latest["title"] or ""
            meta["cosine_id"], meta["video_id"] = latest["cosine_id"], latest["video_id"]
            meta_by_key[key] = meta

        gui = {row["track_key"]: row for row in storage._rows(
            conn, "SELECT track_key,verdict,step_id,at FROM judgments")}
        legacy = storage.legacy_judgments(conn)
        effective = {}
        for key in set(gui) | set(legacy):
            effective[key] = storage.effective_judgment(conn, key, legacy=legacy)

        missing_legacy = {key for key, judgment in effective.items()
                          if judgment["verdict"] == "keep" and key not in meta_by_key}
        legacy_meta = {}
        if missing_legacy:
            rows = storage._rows(conn, """SELECT r.artist,r.track_name AS title,r.track_id,r.video_id,
                    e.created_at AS at
                FROM result_events e JOIN session_results r ON r.id=e.result_id
                WHERE e.event_type='save'
                ORDER BY e.created_at,e.id""")
            for row in rows:
                key = api._key(row["artist"] or "", row["title"] or "")
                if key in missing_legacy:
                    legacy_meta[key] = {
                        "artist": row["artist"] or "", "title": row["title"] or "",
                        "cosine_id": None, "video_id": row["video_id"], "year": None, "styles": [],
                    }

        result = []
        for key, judgment in effective.items():
            if judgment["verdict"] != "keep":
                continue
            from_pick = key in meta_by_key
            meta = meta_by_key.get(key) or legacy_meta.get(key) or {
                "artist": "", "title": "", "cosine_id": None, "video_id": None, "year": None, "styles": []}
            rows = by_key.get(key, [])
            digs = {}
            for row in rows:
                information = digs.setdefault(row["dig_id"], {
                    "dig_id": row["dig_id"], "dig_name": row["dig_name"], "steps": set(),
                })
                information["steps"].add(row["step_id"])
            recurrence = [
                {"dig_id": item["dig_id"], "dig_name": item["dig_name"], "steps": len(item["steps"])}
                for item in digs.values() if len(item["steps"]) > 1
            ]
            recurrence.sort(key=lambda item: (-item["steps"], item["dig_name"].lower(), item["dig_id"]))
            if judgment["source"] == "legacy":
                kept_in = {"source": "legacy", "at": judgment["at"]}
            else:
                step = steps.get(judgment["step_id"])
                kept_in = ({"source": "gui", "dig_id": step["dig_id"], "dig_name": step["dig_name"],
                            "step_id": step["id"], "step_number": step["number"], "at": judgment["at"]}
                           if step else {"source": "gui", "at": judgment["at"]})
            result.append({
                "track_key": key, "artist": meta["artist"], "title": meta["title"],
                "cosine_id": meta["cosine_id"], "video_id": meta["video_id"],
                "year": meta["year"], "styles": meta["styles"],
                "kept_at": judgment["at"], "kept_in": kept_in,
                "seen_dig_count": len(digs), "step_recurrence": recurrence,
                "point": _point(key, meta, indexed=from_pick),
            })
        result.sort(key=lambda item: (item["kept_at"] or "", item["track_key"]), reverse=True)
        return {"keeps": result}


def label_overview(conn) -> dict:
    """Read the library and latest label job without starting provider work."""
    total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    missing = conn.execute(f"SELECT COUNT(*) FROM tracks WHERE {taste._MISSING_LABEL}").fetchone()[0]
    pairs, _ = taste._label_candidates(conn)
    active = conn.execute(
        "SELECT id FROM slice_jobs WHERE kind='label_enrichment' AND state='running'"
    ).fetchone()
    last = conn.execute(
        "SELECT id FROM slice_jobs WHERE kind='label_enrichment' ORDER BY started_at DESC,id DESC LIMIT 1"
    ).fetchone()
    return {"total_tracks": total, "missing_tracks": missing, "eligible_pairs": len(pairs),
            "active_job_id": active[0] if active else None,
            "last_job": storage.get_slice_job(conn, last[0]) if last else None, "budget_default": 100,
            "sources": storage.library_sources(conn)}


def run_label_enrichment(*, job_id, get_config, client_factory, cancelled, on_progress) -> dict:
    """Run S8's committed album work; S7 owns journaling and terminal state.

    client_factory follows chain.make_rate_limited_client(budget, http_cache,
    token) -> (client, tracker). It is lazy, worker-owned and closed here.
    The current config's token wins over environment or captured settings.
    """
    config = get_config()
    with closing(storage.connect(config.db_path)) as conn:
        job = storage.get_slice_job(conn, job_id)
    if job["kind"] != "label_enrichment" or job["state"] != "running":
        raise ValueError("label enrichment requires its own running job")
    work = dict(job["progress"].get("work", {}))
    budget = work.get("budget", job["progress"].get("budget", 100))
    return taste.enrich_from_discogs(
        config.db_path, token=config.discogs_token, client=client_factory, budget=budget,
        cancelled=cancelled, on_progress=on_progress, resume=work | {"job_id": job_id}, quiet=True,
    )
