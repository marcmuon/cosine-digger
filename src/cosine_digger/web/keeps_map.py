"""Read-only Keeps map model: effective keeps and the bridges that connect them.

Every effective keep sits beside the real things that connect it: digs it shares
with another keep, steps a keep seeded, Discogs labels and credited people
(with playable other picks and 1-click dig points), and labels already in the
owned library. Strictly read-only over existing tables.
"""
from __future__ import annotations

from collections import defaultdict
import hashlib
from itertools import combinations
import json
import math
import re

from .. import storage
from ..slice_types import fact_key
from .slice_library import _point, _ready_facts, keeps_library

LAYERS = (
    ("shared_digs", "Shared digs"),
    ("seed_lineage", "Seed lineage"),
    ("labels_credits", "Labels & credits"),
    ("owned_library", "Owned library"),
)
_DISCOGS_ID = re.compile(r"[1-9][0-9]*")


def _norm(name) -> str:
    from ..profile import normalize_artist

    return normalize_artist(name or "")


def _json(value, fallback):
    try:
        parsed = json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback
    return parsed if isinstance(parsed, type(fallback)) else fallback


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _entities(facts, field, kind):
    items = facts.get(field) if isinstance(facts, dict) else None
    for item in items if isinstance(items, list) else ():
        name = item if isinstance(item, str) else item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip():
            continue
        raw_id = item.get("id") if isinstance(item, dict) else None
        discogs_id = (
            str(raw_id).strip()
            if raw_id is not None and not isinstance(raw_id, bool) and str(raw_id).strip()
            else None
        )
        roles = item.get("roles") if isinstance(item, dict) else None
        yield (
            fact_key(kind, discogs_id, name.strip()),
            name.strip(),
            discogs_id,
            [role for role in roles if isinstance(role, str)] if isinstance(roles, list) else [],
        )


def _steps(conn) -> list[dict]:
    rows = storage._rows(
        conn,
        """SELECT s.id,s.dig_id,s.number,s.parent_id,s.move,s.further,s.status,
                  s.origins,s.context,s.island_x,s.island_y,s.started_at,
                  d.name AS dig_name,d.created_at AS dig_created_at
           FROM steps s JOIN digs d ON d.id=s.dig_id ORDER BY d.created_at,d.id,s.number""",
    )
    for row in rows:
        origins = [point for point in _json(row["origins"], []) if isinstance(point, dict)]
        row["origins"] = origins
        row["context"] = _json(row["context"], {})
        row["seed_keys"] = {
            point["point_id"]: point["track_key"]
            for point in origins
            if point.get("kind") == "track"
            and isinstance(point.get("track_key"), str)
            and isinstance(point.get("point_id"), str)
        }
    return rows


def _picks(conn) -> list[dict]:
    return storage._rows(
        conn,
        """SELECT p.step_id,p.rank,p.track_key,p.artist,p.title,p.cosine_id,p.video_id,
                  p.route,p.facts,p.facts_state,s.number AS step_number,s.dig_id
           FROM step_picks p JOIN steps s ON s.id=p.step_id JOIN digs d ON d.id=s.dig_id
           ORDER BY d.created_at,d.id,s.number,p.rank""",
    )


def _seed_sims(step, pick):
    route = _json(pick["route"], {})
    if route.get("hop") == 1 or route.get("attribution") == "via_parent":
        return
    scores = route.get("seed_scores")
    for point_id, score in scores.items() if isinstance(scores, dict) else ():
        seed, sim = step["seed_keys"].get(point_id), _number(score)
        if seed is not None and sim is not None and seed != pick["track_key"]:
            yield seed, sim


def _header(conn, step) -> str:
    try:
        return storage._step_header(conn, {**step, "further": bool(step["further"])})
    except (KeyError, IndexError, TypeError, ValueError):
        return f"Step {step['number']}"


def _keep_view(keep, play=None) -> dict:
    return {
        "track_key": keep["track_key"],
        "artist": keep["artist"],
        "title": keep["title"],
        "year": keep["year"],
        "styles": keep["styles"],
        "labels": keep["labels"],
        "labels_known": keep["labels_known"],
        "cosine_id": keep["cosine_id"],
        "video_id": keep["video_id"],
        "kept_at": keep["kept_at"],
        "kept_in": keep["kept_in"],
        "seen_dig_count": keep["seen_dig_count"],
        "point": keep["point"],
        "play": play,
    }


def _play_refs(keeps, picks) -> dict:
    """One step occurrence per keep to open or play: where it was kept, else its latest."""
    refs = {}
    wanted = {keep["track_key"]: (keep["kept_in"] or {}).get("step_id") for keep in keeps}
    for pick in picks:
        key = pick["track_key"]
        if key not in wanted or (key in refs and refs[key]["step_id"] == wanted[key]):
            continue
        refs[key] = {"dig_id": pick["dig_id"], "step_id": pick["step_id"], "rank": pick["rank"]}
    return refs


def _owned_labels(conn) -> dict:
    owned = {}
    for label, count in conn.execute(
        "SELECT label,COUNT(*) FROM tracks WHERE label IS NOT NULL AND trim(label)<>'' GROUP BY label"
    ):
        entry = owned.setdefault(_norm(label), {"count": 0, "spellings": []})
        entry["count"] += count
        entry["spellings"].append(label)
    return owned


def _owned_view(conn, match) -> dict:
    marks = ",".join("?" for _ in match["spellings"])
    spellings = tuple(sorted(match["spellings"]))
    tracks = storage._rows(
        conn,
        f"""SELECT artist,title,album,year FROM tracks WHERE label IN ({marks})
            ORDER BY artist COLLATE NOCASE,album COLLATE NOCASE,track_no,id LIMIT 12""",
        spellings,
    )
    artists = storage._rows(
        conn,
        f"""SELECT COALESCE(artist,'') AS name,COUNT(*) AS count FROM tracks
            WHERE label IN ({marks}) GROUP BY COALESCE(artist,'')
            ORDER BY COUNT(*) DESC,name COLLATE NOCASE LIMIT 6""",
        spellings,
    )
    return {"count": match["count"], "tracks": tracks, "artists": artists}


def _bridge_point(key: str, kind: str, name: str, discogs_id: str | None) -> dict | None:
    if kind not in ("label", "person") or not discogs_id or not _DISCOGS_ID.fullmatch(str(discogs_id)):
        return None
    return {
        "point_id": key,
        "kind": kind,
        "name": name,
        "discogs_id": str(discogs_id),
    }


def keeps_map(conn) -> dict:
    """Read-only map of effective keeps and the real bridges that connect them."""
    with storage._slice_read(conn):
        keeps = keeps_library(conn)["keeps"]
        keep_by_key = {keep["track_key"]: keep for keep in keeps}
        steps, picks = _steps(conn), _picks(conn)
        dig_meta, steps_by_dig = {}, defaultdict(list)
        for step in steps:
            dig_meta.setdefault(
                step["dig_id"],
                {"dig_id": step["dig_id"], "name": step["dig_name"], "created_at": step["dig_created_at"]},
            )
            steps_by_dig[step["dig_id"]].append(step)
        picks_by_step = defaultdict(list)
        for pick in picks:
            picks_by_step[pick["step_id"]].append(pick)
        bridges, edges = [], []

        # Shared digs: each (keep, dig) counts once however many steps held the keep.
        keep_steps = defaultdict(lambda: defaultdict(set))
        for pick in picks:
            if pick["track_key"] in keep_by_key:
                keep_steps[pick["dig_id"]][pick["track_key"]].add(pick["step_number"])
        pair_digs = defaultdict(set)
        for dig_id, members in keep_steps.items():
            for pair in combinations(sorted(members), 2):
                pair_digs[pair].add(dig_id)

        def shared(first, second):
            return pair_digs.get((first, second) if first < second else (second, first), ())

        for dig_id, members in keep_steps.items():
            if len(members) < 2:
                continue
            strong = {
                key
                for key in members
                if any(len(shared(key, other)) >= 2 for other in members if other != key)
            }
            dig_steps = steps_by_dig[dig_id]
            root = next((step for step in dig_steps if step["parent_id"] is None), dig_steps[0])
            bridge_id = f"dig:{dig_id}"
            bridges.append({
                "id": bridge_id,
                "kind": "dig",
                "layers": ["shared_digs"],
                "name": dig_meta[dig_id]["name"],
                "keep_count": len(members),
                "strength": "strong" if strong else "weak",
                "dig_id": dig_id,
                "created_at": dig_meta[dig_id]["created_at"],
                "step_count": len(dig_steps),
                "open_step_id": root["id"],
            })
            for key in sorted(members):
                edges.append({
                    "keep": key,
                    "bridge": bridge_id,
                    "layers": ["shared_digs"],
                    "role": "seen",
                    "strength": "strong" if key in strong else "weak",
                    "steps": sorted(members[key]),
                    "kept_here": (keep_by_key[key]["kept_in"] or {}).get("dig_id") == dig_id,
                })

        # Seed lineage: steps a keep seeded, grouped by dig and seed set.
        lineage = {}
        for step in steps:
            seeds = sorted({key for key in step["seed_keys"].values() if key in keep_by_key})
            if not seeds:
                continue
            group = lineage.setdefault((step["dig_id"], tuple(seeds)), {"steps": [], "surfaced": {}})
            surfaced = []
            for pick in picks_by_step.get(step["id"], ()):
                key = pick["track_key"]
                if key not in keep_by_key or key in seeds:
                    continue
                sim, sim_seed = max(
                    ((sim, seed) for seed, sim in _seed_sims(step, pick) if seed in seeds),
                    default=(None, None),
                )
                found = {"rank": pick["rank"], "sim": None if sim is None else round(sim, 4), "sim_seed": sim_seed}
                surfaced.append({"track_key": key, **found})
                best = group["surfaced"].get(key)
                if best is None or pick["rank"] < best["rank"]:
                    group["surfaced"][key] = {**found, "step_number": step["number"]}
            group["steps"].append({
                "step_id": step["id"],
                "number": step["number"],
                "move": step["move"],
                "header": _header(conn, step),
                "surfaced": surfaced,
            })
        for (dig_id, seeds), group in lineage.items():
            if len(set(seeds) | set(group["surfaced"])) < 2:
                continue
            digest = hashlib.sha1("\u0001".join(seeds).encode()).hexdigest()[:10]
            bridge_id = f"lineage:{dig_id}:{digest}"
            first = keep_by_key[seeds[0]]
            seed_name = (f"{first['artist']} - {first['title']}" if first["artist"] else first["title"]) or seeds[0]
            bridges.append({
                "id": bridge_id,
                "kind": "lineage",
                "layers": ["seed_lineage"],
                "name": f"Seeded by {seed_name}" if len(seeds) == 1 else f"Seeded by {len(seeds)} keeps",
                "keep_count": len(set(seeds) | set(group["surfaced"])),
                "dig_id": dig_id,
                "dig_name": dig_meta[dig_id]["name"],
                "created_at": dig_meta[dig_id]["created_at"],
                "open_step_id": group["steps"][0]["step_id"],
                "seed_keys": list(seeds),
                "surfaced_keys": sorted(group["surfaced"]),
                "steps": group["steps"],
            })
            for key in seeds:
                edges.append({
                    "keep": key,
                    "bridge": bridge_id,
                    "layers": ["seed_lineage"],
                    "role": "seed",
                    "steps": [item["number"] for item in group["steps"]],
                })
            for key in sorted(group["surfaced"]):
                edges.append({
                    "keep": key,
                    "bridge": bridge_id,
                    "layers": ["seed_lineage"],
                    "role": "surfaced",
                    **group["surfaced"][key],
                })

        # Labels and credited people, from ready Discogs facts on any occurrence of a pick.
        entities = {}
        for pick in picks:
            facts = _ready_facts(pick)
            if facts is None:
                continue
            for field, kind in (("labels", "label"), ("credits", "person")):
                for key, name, discogs_id, roles in _entities(facts, field, kind):
                    entity = entities.setdefault(
                        key,
                        {"kind": kind, "name": name, "discogs_id": discogs_id, "tracks": {}, "digs": set()},
                    )
                    if discogs_id and not entity["discogs_id"]:
                        entity["discogs_id"] = discogs_id
                    track = entity["tracks"].setdefault(
                        pick["track_key"],
                        {
                            "track_key": pick["track_key"],
                            "artist": pick["artist"] or "",
                            "title": pick["title"] or "",
                            "cosine_id": pick["cosine_id"],
                            "video_id": pick["video_id"],
                            "play": None,
                            "digs": set(),
                            "roles": set(),
                        },
                    )
                    track["digs"].add(pick["dig_id"])
                    track["roles"].update(roles)
                    if pick["cosine_id"]:
                        track["cosine_id"] = pick["cosine_id"]
                    if pick["video_id"]:
                        track["video_id"] = pick["video_id"]
                    # Picks are ordered oldest-to-newest, so overwriting retains the latest occurrence.
                    track["play"] = {
                        "dig_id": pick["dig_id"],
                        "step_id": pick["step_id"],
                        "rank": pick["rank"],
                    }
                    entity["digs"].add(pick["dig_id"])

        hub_digs, hub_steps = defaultdict(set), defaultdict(int)
        for hub in storage._rows(
            conn,
            """SELECT h.hub_key,h.kind,h.name,h.discogs_id,s.dig_id
               FROM step_hubs h JOIN steps s ON s.id=h.step_id ORDER BY h.hub_key,s.dig_id,s.number""",
        ):
            hub_digs[hub["hub_key"]].add(hub["dig_id"])
            hub_steps[hub["hub_key"]] += 1
            entry = entities.setdefault(
                hub["hub_key"],
                {
                    "kind": hub["kind"],
                    "name": hub["name"],
                    "discogs_id": hub["discogs_id"],
                    "tracks": {},
                    "digs": set(),
                },
            )
            if hub["discogs_id"] and not entry["discogs_id"]:
                entry["discogs_id"] = hub["discogs_id"]

        owned_labels = _owned_labels(conn)
        for key, entity in entities.items():
            label = entity["kind"] == "label"
            if label and _norm(entity["name"]).startswith("not on label"):
                continue
            attached = sorted(track for track in entity["tracks"] if track in keep_by_key)
            others = [track for track_key, track in entity["tracks"].items() if track_key not in keep_by_key]
            recurring = len(hub_digs.get(key, ())) >= 2
            match = owned_labels.get(_norm(entity["name"])) if label else None
            layers = []
            if recurring or (attached and (others or len(attached) >= 2)):
                layers.append("labels_credits")
            if attached and match:
                layers.append("owned_library")
            if not layers:
                continue
            others.sort(
                key=lambda track: (
                    -len(track["digs"]),
                    track["artist"].casefold(),
                    track["title"].casefold(),
                    track["track_key"],
                )
            )
            bridges.append({
                "id": key,
                "kind": entity["kind"],
                "layers": layers,
                "name": entity["name"],
                "discogs_id": entity["discogs_id"],
                "point": _bridge_point(key, entity["kind"], entity["name"], entity["discogs_id"]),
                "keep_count": len(attached),
                "pick_count": len(entity["tracks"]),
                "dig_count": len(entity["digs"]),
                "hub_dig_count": len(hub_digs.get(key, ())),
                "hub_step_count": hub_steps.get(key, 0),
                "recurring": recurring,
                "other_picks": [
                    {
                        "track_key": track["track_key"],
                        "artist": track["artist"],
                        "title": track["title"],
                        "cosine_id": track["cosine_id"],
                        "video_id": track["video_id"],
                        "dig_count": len(track["digs"]),
                        "play": track["play"],
                        "point": _point(
                            track["track_key"],
                            track,
                            indexed=bool(track["cosine_id"] and not str(track["cosine_id"]).startswith("yt:")),
                        ),
                    }
                    for track in others[:8]
                ],
                "other_pick_count": len(others),
                "owned": _owned_view(conn, match) if match else None,
            })
            for track_key in attached:
                edges.append({
                    "keep": track_key,
                    "bridge": key,
                    "layers": list(layers),
                    "role": "label" if label else "credit",
                    "roles": sorted(entity["tracks"][track_key]["roles"]),
                })

        order = {layer: index for index, (layer, _) in enumerate(LAYERS)}
        bridges.sort(
            key=lambda bridge: (
                order[bridge["layers"][0]],
                -bridge["keep_count"],
                bridge["name"].casefold(),
                bridge["id"],
            )
        )
        edges.sort(key=lambda edge: (edge["bridge"], edge["keep"]))
        pairs = [
            {
                "track_keys": list(pair),
                "dig_count": len(digs),
                "dig_ids": sorted(digs),
                "strength": "strong" if len(digs) >= 2 else "weak",
            }
            for pair, digs in sorted(pair_digs.items(), key=lambda item: (-len(item[1]), item[0]))
        ]
        linked = {edge["keep"] for edge in edges}
        plays = _play_refs(keeps, picks)
        return {
            "keeps": [_keep_view(keep, plays.get(keep["track_key"])) for keep in keeps],
            "bridges": bridges,
            "edges": edges,
            "pairs": pairs,
            "layers": [
                {
                    "id": layer,
                    "label": label,
                    "bridge_count": sum(layer in bridge["layers"] for bridge in bridges),
                    "edge_count": sum(layer in edge["layers"] for edge in edges),
                }
                for layer, label in LAYERS
            ],
            "summary": {
                "keeps": len(keeps),
                "bridges": len(bridges),
                "unlinked": sorted(key for key in keep_by_key if key not in linked),
                "owned_tracks": conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0],
            },
        }
