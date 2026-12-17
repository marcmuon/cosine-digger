"""Library label adapters, independent of routes and either job runtime."""

from collections import defaultdict
from contextlib import closing
from itertools import combinations
import json

from .. import api, storage, taste
from ..slice_types import fact_key


def _ready_facts(pick):
    """Parsed facts from a ready occurrence, or None when none are usable."""
    if pick["facts_state"] != "ready" or not pick["facts"]:
        return None
    try:
        candidate = json.loads(pick["facts"])
    except (TypeError, ValueError):
        return None
    return candidate if isinstance(candidate, dict) else None


def _label_evidence(facts):
    """Label identity -> display name from usable facts, else None.

    An absent or empty labels list is not evidence that a record has no
    label: it also covers Discogs records that simply omit the field. Only a
    non-empty list of labelled entities is usable evidence.
    """
    if not isinstance(facts, dict):
        return None
    labels = facts.get("labels")
    if not isinstance(labels, list):
        return None
    evidence = {}
    for label in labels:
        name = label if isinstance(label, str) else label.get("name") if isinstance(label, dict) else None
        if not isinstance(name, str) or not name.strip():
            continue
        raw_id = label.get("id") if isinstance(label, dict) else None
        discogs_id = (str(raw_id).strip()
                      if raw_id is not None and not isinstance(raw_id, bool) and str(raw_id).strip()
                      else None)
        evidence.setdefault(fact_key("label", discogs_id, name.strip()), name.strip())
    return evidence or None


def _pick_label_evidence(pick):
    facts = _ready_facts(pick)
    return _label_evidence(facts) if facts is not None else None


def _pick_meta(pick):
    """A pick's display fields, preferring facts from any ready occurrence."""
    facts = _ready_facts(pick)
    ready = facts is not None
    if facts is None:
        facts = {}
    year = facts.get("year")
    styles = facts.get("styles")
    if not isinstance(styles, list):
        styles = []
    labels = _label_evidence(facts) if ready else None
    return {
        "artist": pick["artist"] or "",
        "title": pick["title"] or "",
        "cosine_id": pick["cosine_id"],
        "video_id": pick["video_id"],
        "year": year if isinstance(year, int) and not isinstance(year, bool) else None,
        "styles": list(dict.fromkeys(style.strip() for style in styles or []
                                     if isinstance(style, str) and style.strip())),
        "labels": list(labels.values()) if labels else [],
        "label_keys": list(labels) if labels else [],
        "labels_known": labels is not None,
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
            # A newer Discogs record may omit labels entirely. Keep the latest
            # usable label evidence from any ready occurrence instead of
            # treating an absent list as "this keep has no labels".
            labels = None
            for row in reversed(rows):
                labels = _pick_label_evidence(row)
                if labels is not None:
                    break
            meta["labels"] = list(labels.values()) if labels else []
            meta["label_keys"] = list(labels) if labels else []
            meta["labels_known"] = labels is not None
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
                        "labels": [], "label_keys": [], "labels_known": False,
                    }

        result = []
        for key, judgment in effective.items():
            if judgment["verdict"] != "keep":
                continue
            from_pick = key in meta_by_key
            meta = meta_by_key.get(key) or legacy_meta.get(key) or {
                "artist": "", "title": "", "cosine_id": None, "video_id": None, "year": None, "styles": [],
                "labels": [], "label_keys": [], "labels_known": False}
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
                "labels": meta["labels"], "label_keys": meta["label_keys"],
                "labels_known": meta["labels_known"],
                "kept_at": judgment["at"], "kept_in": kept_in,
                "seen_dig_count": len(digs), "step_recurrence": recurrence,
                "point": _point(key, meta, indexed=from_pick),
            })
        result.sort(key=lambda item: (item["kept_at"] or "", item["track_key"]), reverse=True)
        return {"keeps": result}


def _dig_order(created_at, dig_id):
    return ((created_at or ""), dig_id)


def connections_library(conn) -> dict:
    """Current keeps related by real dig appearances, not tags or repeated steps.

    A cluster is a maximal set of two or more effective keeps that all appeared
    in the same two or more distinct digs. Each (keep, dig) pair counts once
    however many steps of that dig contained the keep. Pairwise counts that
    run deeper than the whole cluster are kept separately as stronger pairs.
    Recurrence inside a single dig is listed apart and never adds a dig.
    Discogs labels are reported honestly from ready facts; styles never form
    a relationship here.
    """
    with storage._slice_read(conn):
        keeps = keeps_library(conn)["keeps"]
        by_key = {keep["track_key"]: keep for keep in keeps}
        digs_by_key = defaultdict(dict)
        digs_meta = {}
        placements = storage._rows(conn, """SELECT p.track_key,s.id AS step_id,s.dig_id,
                d.name AS dig_name,d.created_at AS dig_created_at
            FROM step_picks p JOIN steps s ON s.id=p.step_id JOIN digs d ON d.id=s.dig_id
            ORDER BY d.created_at,d.id,s.number,p.rank""")
        for row in placements:
            digs_meta.setdefault(row["dig_id"], {
                "dig_id": row["dig_id"], "dig_name": row["dig_name"],
                "created_at": row["dig_created_at"],
            })
            if row["track_key"] not in by_key:
                continue
            information = digs_by_key[row["track_key"]].setdefault(row["dig_id"], {
                "dig_id": row["dig_id"], "dig_name": row["dig_name"],
                "created_at": row["dig_created_at"], "steps": set(),
            })
            information["steps"].add(row["step_id"])

        first_step, root_step = {}, {}
        for row in storage._rows(conn, "SELECT id,dig_id,parent_id FROM steps ORDER BY dig_id,number,id"):
            first_step.setdefault(row["dig_id"], row["id"])
            if row["parent_id"] is None:
                root_step.setdefault(row["dig_id"], row["id"])
        dig_roots = {dig_id: root_step.get(dig_id, step_id) for dig_id, step_id in first_step.items()}

        def keep_order(keep):
            return ((keep["artist"] or "").casefold(), (keep["title"] or "").casefold(), keep["track_key"])

        def dig_view(dig_id):
            info = digs_meta[dig_id]
            return {"dig_id": dig_id, "dig_name": info["dig_name"],
                    "created_at": info["created_at"], "step_id": dig_roots.get(dig_id)}

        def digs_sorted(dig_ids):
            return sorted(dig_ids, key=lambda dig_id: _dig_order(digs_meta[dig_id]["created_at"], dig_id),
                          reverse=True)

        # Candidate groups: the keeps that appear in both digs of any dig pair.
        pair_groups = defaultdict(set)
        for track_key, digs in digs_by_key.items():
            ordered = sorted(digs)
            for first, second in combinations(ordered, 2):
                pair_groups[(first, second)].add(track_key)
        candidates = {frozenset(keys) for keys in pair_groups.values() if len(keys) >= 2}
        # Keep only inclusion-maximal groups: if adding another keep still leaves
        # two shared digs, the smaller group is already part of that larger one.
        maximal = []
        for group in sorted(candidates, key=lambda keys: (-len(keys), sorted(keys))):
            if not any(group < larger for larger in maximal):
                maximal.append(group)

        clusters = []
        for group in maximal:
            group_keeps = sorted((by_key[key] for key in group), key=keep_order)
            keys = [keep["track_key"] for keep in group_keeps]
            common = set.intersection(*(set(digs_by_key[key]) for key in keys))
            shared_digs = digs_sorted(common)
            stronger = []
            for first, second in combinations(keys, 2):
                pair_shared = set(digs_by_key[first]) & set(digs_by_key[second])
                if len(pair_shared) > len(common):
                    stronger.append({
                        "track_keys": [first, second],
                        "dig_count": len(pair_shared),
                        "digs": [dig_view(dig_id) for dig_id in digs_sorted(pair_shared)],
                    })
            if not all(keep["labels_known"] for keep in group_keeps):
                label_status, shared_labels = "unknown", []
            else:
                label_maps = [{key: name for key, name in zip(keep["label_keys"], keep["labels"])}
                              for keep in group_keeps]
                common_labels = set.intersection(*(set(label_map) for label_map in label_maps))
                shared_labels = sorted({label_maps[0][key] for key in common_labels}, key=str.casefold)
                label_status = "shared" if shared_labels else "none"
            clusters.append({
                "track_keys": keys,
                "keeps": [{
                    "track_key": keep["track_key"], "artist": keep["artist"], "title": keep["title"],
                    "year": keep["year"], "labels": keep["labels"], "labels_known": keep["labels_known"],
                    "point": keep["point"],
                } for keep in group_keeps],
                "dig_count": len(common),
                "digs": [dig_view(dig_id) for dig_id in shared_digs],
                "stronger_pairs": stronger,
                "label_status": label_status,
                "shared_labels": shared_labels,
            })
        clusters.sort(key=lambda cluster: (
            -cluster["dig_count"], -len(cluster["track_keys"]),
            (cluster["keeps"][0]["artist"] or "").casefold(),
            (cluster["keeps"][0]["title"] or "").casefold(), cluster["track_keys"][0]))

        recurrences = []
        for keep in keeps:
            for recurrence in keep["step_recurrence"]:
                if recurrence["steps"] <= 1:
                    continue
                recurrences.append({
                    "track_key": keep["track_key"], "artist": keep["artist"], "title": keep["title"],
                    "year": keep["year"], "labels": keep["labels"], "labels_known": keep["labels_known"],
                    "point": keep["point"], "dig_id": recurrence["dig_id"],
                    "dig_name": recurrence["dig_name"], "steps": recurrence["steps"],
                    "step_id": dig_roots.get(recurrence["dig_id"]),
                    "label_keys": keep["label_keys"],
                })
        recurrences.sort(key=lambda item: (
            -item["steps"], (item["artist"] or "").casefold(), (item["title"] or "").casefold(),
            item["dig_id"], item["track_key"]))
        return {"connections": {"clusters": clusters, "recurrences": recurrences}}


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
