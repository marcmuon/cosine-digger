"""Focused tests for the 3 coordinated discovery upgrades:
1. Keeps List|Map view (backend + API contracts)
2. Near your keeps sonic-bridge cache, ranking, auto-fetch, and crate API
3. Daily/Weekly 5-phase upgrade (persistence, YT feedback sync, stratified
   anchors, anchor-weighted RRF, similarity floor, dedupe_artists=False,
   chain seeding, Exa rotation, and served_cooldown_days).
"""

from __future__ import annotations

from contextlib import closing
import dataclasses
from datetime import datetime, timedelta, timezone
import random
import sqlite3

from fastapi.testclient import TestClient
import pytest

from cosine_digger import api, fresh, fusion, keep_bridges, playlists, profile, storage
from cosine_digger.client import CosineHTTPError
from cosine_digger.config import load_config
from cosine_digger.models import SimilarTracksData, Track
from cosine_digger.web.app import create_app


def _track(tid: str, artist: str, title: str, *, score: float | None = 0.88, video_id: str | None = None) -> Track:
    return Track(
        id=tid,
        name=title,
        artist=artist,
        track=title,
        video_id=video_id if video_id is not None else f"v-{tid}",
        score=score,
    )


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    storage.migrate(conn)
    return conn


def _add_keep(conn: sqlite3.Connection, tid: str, artist: str, title: str, *, at: str = "2026-10-01T12:00:00Z"):
    tkey = api._key(artist, title)
    with conn:
        conn.execute(
            """INSERT OR IGNORE INTO feed_runs
               (id, kind, job_run_id, ran_at, playlist_name, playlist_url,
                anchors_json, sources_json, dropped_json, warnings_json)
               VALUES (900, 'daily', NULL, ?, 'Digger Daily', NULL, '[]', '{}', '{}', '[]')""",
            (at,),
        )
        rank = conn.execute("SELECT COALESCE(MAX(rank), 0) + 1 FROM feed_run_tracks WHERE run_id = 900").fetchone()[0]
        conn.execute(
            """INSERT INTO feed_run_tracks
               (run_id, rank, track_key, track_id, video_id, artist, title, source, score, why, via, hop, matched_seeds_json)
               VALUES (900, ?, ?, ?, ?, ?, ?, 'similar', 0.9, 'why', '', 0, '[]')""",
            (rank, tkey, tid, f"v-{tid}", artist, title),
        )
        conn.execute(
            "INSERT OR REPLACE INTO judgments (track_key, verdict, step_id, at) VALUES (?, 'keep', 'feed:900', ?)",
            (tkey, at),
        )
    return tkey


# ---------------------------------------------------------------------------
# Workstream 2: keep_neighbor_fetches, keep_neighbors, bridge ranking & sync
# ---------------------------------------------------------------------------


def test_keep_bridges_sync_handles_404_ranks_and_excludes(tmp_path):
    db_path = tmp_path / "bridges.db"
    conn = storage.connect(db_path)
    storage.migrate(conn)
    _add_keep(conn, "k1", "Keep One", "Track 1")
    _add_keep(conn, "k2", "Keep Two", "Track 2")
    _add_keep(conn, "k3", "Keep Three", "Track 3")
    _add_keep(conn, "k404", "Missing Keep", "Gone")

    # Owned, muted, passed, and served tracks to verify filtering vs flagging.
    with conn:
        conn.execute("INSERT INTO tracks (path, artist, title, cosine_track_id) VALUES ('/m/o.flac', 'Owned', 'Song', 'owned-1')")
        conn.execute("INSERT INTO muted_leads (lead_type, lead_value, muted_at) VALUES ('artist', 'Muted Act', '2026-10-01T00:00:00Z')")
        conn.execute("INSERT INTO judgments (track_key, verdict, step_id, at) VALUES (?, 'pass', 'bridge', '2026-10-01T00:00:00Z')",
                     (api._key("Passed Act", "Skip Me"),))
    storage.record_served(conn, "Digger Daily", [
        {"track_id": "served-b", "video_id": "v-served-b", "artist": "Served Bridge", "title": "Already Heard"},
    ])

    neighbors = {
        "k1": [
            _track("b-top", "Bridge Top", "Triple Match", score=0.90),
            _track("b-pair", "Bridge Pair", "Double Match", score=0.88),
            _track("owned-1", "Owned", "Song", score=0.95),
            _track("muted-1", "Muted Act", "Loud", score=0.94),
            _track("passed-1", "Passed Act", "Skip Me", score=0.93),
            _track("served-b", "Served Bridge", "Already Heard", score=0.91),
        ],
        "k2": [
            _track("b-top", "Bridge Top", "Triple Match", score=0.87),
            _track("b-pair", "Bridge Pair", "Double Match", score=0.84),
            _track("owned-1", "Owned", "Song", score=0.92),
            _track("muted-1", "Muted Act", "Loud", score=0.91),
            _track("passed-1", "Passed Act", "Skip Me", score=0.90),
            _track("served-b", "Served Bridge", "Already Heard", score=0.89),
        ],
        "k3": [
            _track("b-top", "Bridge Top", "Triple Match", score=0.85),
        ],
    }

    class FakeClient:
        def similar(self, track_id, limit=50):
            if track_id == "k404":
                raise CosineHTTPError(404, "Not found", {})
            return SimilarTracksData(source_track=_track(track_id, "Src", "Src"), similar_tracks=neighbors.get(track_id, []))

    report, failure = keep_bridges.sync_keep_neighbors(db_path, FakeClient())
    assert failure is None
    assert report["fetched"] == 3 and report["unknown"] == 1 and report["remaining"] == 0

    # With include_served=True: b-top (3 keeps) > served-b (2 keeps, min 0.89) > b-pair (2 keeps, min 0.84)
    res = keep_bridges.compute_keep_bridges(conn, include_served=True)
    ids = [item["cosine_id"] for item in res["tracks"]]
    assert ids == ["b-top", "served-b", "b-pair"]
    assert res["tracks"][0]["keeps_matched"] == 3
    assert res["tracks"][1]["already_served"] is True
    assert res["tracks"][0]["already_served"] is False
    # Owned, muted, passed never leak even when include_served=True.
    assert not {"owned-1", "muted-1", "passed-1"} & set(ids)

    # With include_served=False: served-b is filtered out.
    filtered = keep_bridges.compute_keep_bridges(conn, include_served=False)
    assert [item["cosine_id"] for item in filtered["tracks"]] == ["b-top", "b-pair"]
    conn.close()


def test_auto_background_cache_on_keep_and_non_step_keeps_library(tmp_path, monkeypatch):
    monkeypatch.setenv("COSINE_DIGGER_HOME", str(tmp_path))
    cfg = dataclasses.replace(load_config(), db_path=tmp_path / "taste.db", cosine_token="tok-test")
    fetched_ids: list[str] = []

    class FakeClient:
        def similar(self, track_id, limit=50):
            fetched_ids.append(track_id)
            return SimilarTracksData(
                source_track=_track(track_id, "Feed Artist", "Feed Track"),
                similar_tracks=[_track("nb1", "Neighbor", "One", score=0.89)],
            )

        def close(self):
            pass

    with closing(api.open_db(cfg.db_path)) as conn:
        run_id = storage.save_feed_run(
            conn,
            kind="daily",
            job_run_id=None,
            ran_at="2026-10-01T06:00:00Z",
            playlist_name="Digger Daily",
            playlist_url="https://youtube.com/playlist?list=PL1",
            anchors=[],
            sources={"picked_similar": 1},
            dropped={},
            warnings=[],
            tracks=[{
                "track_key": api._key("Feed Artist", "Feed Track"),
                "track_id": "cos-feed-1",
                "video_id": "v-feed-1",
                "artist": "Feed Artist",
                "title": "Feed Track",
                "source": "similar",
                "score": 0.9,
                "max_sim": 0.91,
                "why": "Near anchor",
                "via": "",
                "hop": 0,
                "label": "Warp",
                "source_url": None,
                "matched_seeds": [],
            }],
        )

    app = create_app(cfg, client_factory=FakeClient)
    with TestClient(app, base_url="http://localhost") as client:
        tkey = api._key("Feed Artist", "Feed Track")
        resp = client.put(f"/api/judgments/{tkey}", json={
            "verdict": "keep",
            "step_id": f"feed:{run_id}",
            "expected_revision": 0,
        })
        assert resp.status_code == 200
        # Wait for tracked background neighbor fetch to complete.
        app.state.slice_runtime.drain()
        assert "cos-feed-1" in fetched_ids

        # keeps_library and _feed_judgments both resolve metadata outside step_picks.
        keeps = client.get("/api/library/keeps").json()["keeps"]
        assert len(keeps) == 1
        assert keeps[0]["artist"] == "Feed Artist" and keeps[0]["cosine_id"] == "cos-feed-1"
        assert keeps[0]["kept_in"]["source"] == "feed"

        # Mute artist endpoint works cleanly.
        m = client.post("/api/library/mutes", json={"lead_type": "artist", "lead_value": "Bad Artist"})
        assert m.status_code == 200 and m.json()["lead_value"] == "Bad Artist"

        # Keep-bridges sync endpoint accepts empty body (matching UI Sync button).
        sync_resp = client.post("/api/library/keep-bridges/sync", json={})
        assert sync_resp.status_code == 200

    with closing(api.open_db(cfg.db_path)) as conn:
        j = profile._feed_judgments(conn)
        assert len(j) == 1 and j[0]["artist"] == "Feed Artist" and j[0]["track_id"] == "cos-feed-1"


# ---------------------------------------------------------------------------
# Workstream 3 Phase 1: feed_runs pruning, served_ledger idempotency, YT sync
# ---------------------------------------------------------------------------


def test_feed_runs_pruned_to_30_and_served_ledger_idempotent():
    conn = _db()
    for i in range(35):
        storage.save_feed_run(
            conn,
            kind="daily",
            job_run_id=None,
            ran_at=f"2026-09-{i + 1:02d}T06:00:00Z" if i < 30 else f"2026-10-{i - 29:02d}T06:00:00Z",
            playlist_name="Digger Daily",
            playlist_url=None,
            anchors=[{"artist": f"A{i}", "title": f"T{i}", "source": "keep", "weight": 4.0}],
            sources={"picked_similar": 1},
            dropped={},
            warnings=[],
            tracks=[{
                "track_key": api._key(f"A{i}", f"T{i}"),
                "track_id": f"tid-{i}",
                "video_id": f"v-{i}",
                "artist": f"A{i}",
                "title": f"T{i}",
                "source": "similar",
                "score": 0.9,
                "why": "why",
                "via": "",
                "hop": 0,
            }],
        )
    assert conn.execute("SELECT COUNT(*) FROM feed_runs WHERE kind = 'daily'").fetchone()[0] == 30
    assert conn.execute("SELECT COUNT(*) FROM feed_run_tracks").fetchone()[0] == 30

    # served_ledger recording is idempotent for identical (playlist, track_id, video_id, served_at).
    rows = [{"track_id": "t1", "video_id": "v1", "artist": "Art", "title": "Song"}]
    storage.record_served(conn, "Digger Daily", rows, served_at="2026-10-01T06:00:00Z")
    storage.record_served(conn, "Digger Daily", rows, served_at="2026-10-01T06:00:00Z")
    assert conn.execute("SELECT COUNT(*) FROM served_ledger").fetchone()[0] == 1


def test_sync_youtube_feedback_records_likes_dislikes_and_respects_newer_gui():
    conn = _db()
    storage.save_feed_run(
        conn,
        kind="daily",
        job_run_id=None,
        ran_at="2026-10-01T06:00:00Z",
        playlist_name="Digger Daily",
        playlist_url=None,
        anchors=[],
        sources={},
        dropped={},
        warnings=[],
        tracks=[
            {"track_key": api._key("Art1", "Liked"), "track_id": "t1", "video_id": "v-like",
             "artist": "Art1", "title": "Liked", "source": "similar", "score": 0.9, "why": "w", "via": "", "hop": 0},
            {"track_key": api._key("Art2", "Disliked"), "track_id": "t2", "video_id": "v-dislike",
             "artist": "Art2", "title": "Disliked", "source": "similar", "score": 0.8, "why": "w", "via": "", "hop": 0},
            {"track_key": api._key("Art3", "GuiWins"), "track_id": "t3", "video_id": "v-gui",
             "artist": "Art3", "title": "GuiWins", "source": "similar", "score": 0.8, "why": "w", "via": "", "hop": 0},
        ],
    )
    # Newer GUI judgment on Art3 must not be overridden by YouTube DISLIKE.
    with conn:
        conn.execute(
            "INSERT INTO judgments (track_key, verdict, step_id, at) VALUES (?, 'keep', 'feed:1', '2026-10-02T10:00:00Z')",
            (api._key("Art3", "GuiWins"),),
        )

    class FakeYTM:
        def get_playlist(self, pid, limit=None):
            assert pid == "PL-DAILY"
            return {
                "tracks": [
                    {"videoId": "v-like", "likeStatus": "LIKE"},
                    {"videoId": "v-dislike", "likeStatus": "DISLIKE"},
                    {"videoId": "v-gui", "likeStatus": "DISLIKE"},
                    {"videoId": "v-indiff", "likeStatus": "INDIFFERENT"},
                ]
            }

    class FakeSink:
        ytm = FakeYTM()
        id_store = {"Digger Daily": "PL-DAILY"}

    fb = playlists.sync_youtube_feedback(conn, FakeSink(), "Digger Daily", "daily")
    assert fb["likes"] == 1 and fb["dislikes"] == 1
    assert fb["summary"] == "Synced 1 like, 1 dislike from YouTube Music"
    assert storage.effective_judgment(conn, api._key("Art1", "Liked"))["verdict"] == "keep"
    assert storage.effective_judgment(conn, api._key("Art2", "Disliked"))["verdict"] == "pass"
    assert storage.effective_judgment(conn, api._key("Art3", "GuiWins"))["verdict"] == "keep"


# ---------------------------------------------------------------------------
# Workstream 3 Phases 2–5: stratified anchors, RRF, floor, dedupe, chain, Exa, cooldown
# ---------------------------------------------------------------------------


def test_stratified_anchors_keep_quota_and_3_run_rotation_cooldown():
    conn = _db()
    # 8 Keeps + 20 Library tracks
    for i in range(8):
        _add_keep(conn, f"k{i}", f"Keep Artist {i}", f"Keep Track {i}")
    api.import_library(conn, [
        {"id": f"l{i}", "artist": f"Lib Artist {i}", "title": f"Lib Track {i}",
         "album": f"Album {i % 3}", "added_at": "2026-10-01T00:00:00Z"}
        for i in range(20)
    ], source="folder")
    with conn:
        conn.executemany("UPDATE tracks SET cosine_track_id=?, cosine_verified=1 WHERE path=?",
                         [(f"l{i}", f"folder:l{i}") for i in range(20)])

    prof = profile.build_feed_profile(conn, now=datetime(2026, 10, 1, tzinfo=timezone.utc))

    class FakeClient:
        def search(self, q, limit=20):
            return []

    anchors, seed_labels, tiers, _ = playlists.choose_anchors_stratified(
        prof, 10, random.Random("daily:2026-10-01"), FakeClient(), conn,
        keep_quota=5, explore_share=0.10,
    )
    assert len(anchors) == 10
    assert sum(1 for a in anchors if tiers[id(a)] == "keep") == 5
    assert sum(1 for a in anchors if tiers[id(a)] == "explore") == 1
    assert sum(1 for a in anchors if tiers[id(a)] == "main") == 4


def test_dedupe_artists_false_rescues_second_track_when_first_is_owned_by_key():
    conn = _db()
    _add_keep(conn, "k1", "Seed Artist", "Seed Song")
    # Owned track has cosine_track_id=NULL so only artist|title exclusion catches it in select().
    with conn:
        conn.execute("INSERT INTO tracks (path, artist, title) VALUES ('/m/1.flac', 'Rescued Artist', 'Owned Hit')")

    class FakeClient:
        def similar(self, track_id, limit=50):
            return SimilarTracksData(
                source_track=_track(track_id, "Seed Artist", "Seed Song"),
                similar_tracks=[
                    _track("hit-1", "Rescued Artist", "Owned Hit", score=0.95),
                    _track("hit-2", "Rescued Artist", "Unheard B-Side", score=0.90),
                    _track("other-1", "Other Artist", "Cut", score=0.85),
                ],
            )

    cfg = dataclasses.replace(load_config(), daily_size=2, exa_api_key=None, discogs_token=None)
    plan = playlists.plan_playlist("daily", conn, FakeClient(), cfg=cfg, now=datetime(2026, 10, 1, tzinfo=timezone.utc))
    titles = [t["title"] for t in plan["tracks"]]
    assert "Unheard B-Side" in titles
    assert "Owned Hit" not in titles
    assert all(v == 0 for v in plan["checks"].values())


def test_anchor_weighted_rrf_similarity_floor_and_fallback_warning():
    conn = _db()
    _add_keep(conn, "k1", "Keep Artist", "Keep Song")
    api.import_library(conn, [
        {"id": "l1", "artist": "Lib1", "title": "Song1", "added_at": "2026-10-01T00:00:00Z"},
        {"id": "l2", "artist": "Lib2", "title": "Song2", "added_at": "2026-10-01T00:00:00Z"},
    ], source="folder")
    with conn:
        conn.execute("UPDATE tracks SET cosine_track_id='l1', cosine_verified=1 WHERE path='folder:l1'")
        conn.execute("UPDATE tracks SET cosine_track_id='l2', cosine_verified=1 WHERE path='folder:l2'")

    class FakeClient:
        def similar(self, track_id, limit=50):
            if track_id == "k1":
                return SimilarTracksData(
                    source_track=_track("k1", "Keep Artist", "Keep Song"),
                    similar_tracks=[
                        _track("keep-top", "Keep Match", "Close Cut", score=0.94),
                        _track("low-1", "Low One", "Below Floor", score=0.60),
                    ],
                )
            return SimilarTracksData(
                source_track=_track(track_id, "Lib", "Song"),
                similar_tracks=[
                    _track("weak-hub", "Weak Hub", "Far Cut", score=0.62),
                ],
            )

    # Size 1: Keep's 0.94 match beats weak-hub (which is below the 0.72 floor).
    cfg1 = dataclasses.replace(load_config(), daily_size=1, exa_api_key=None, discogs_token=None)
    p1 = playlists.plan_playlist("daily", conn, FakeClient(), cfg=cfg1, now=datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert [t["id"] for t in p1["tracks"]] == ["keep-top"]
    assert p1["tracks"][0]["max_sim"] == pytest.approx(0.94)
    assert "Relaxed similarity floor to fill playlist" not in p1["warnings"]

    # Size 3: floor leaves only 1 track -> fallback relaxes floor and emits warning.
    cfg3 = dataclasses.replace(load_config(), daily_size=3, exa_api_key=None, discogs_token=None)
    p3 = playlists.plan_playlist("daily", conn, FakeClient(), cfg=cfg3, now=datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert len(p3["tracks"]) == 3
    assert "Relaxed similarity floor to fill playlist" in p3["warnings"]
    assert all(v == 0 for v in p3["checks"].values())


def test_exa_rotation_cooldown_60d_staleness_and_cosine_preference():
    conn = _db()
    api.import_library(conn, [
        {"id": f"l{i}", "artist": f"Artist {i}", "title": f"Track {i}", "label": f"Label {i}",
         "added_at": "2026-10-01T00:00:00Z"}
        for i in range(10)
    ], source="folder")
    prof = profile.build_feed_profile(conn, now=datetime(2026, 10, 1, tzinfo=timezone.utc))
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)

    first_batch = fresh.select_fresh_queries(prof, conn, random.Random("seed-1"), max_queries=2, now=now)
    assert len(first_batch) == 2
    for _, kind, name in first_batch:
        fresh.record_fresh_query(conn, kind, name, cooldown_days=7)
    second_batch = fresh.select_fresh_queries(prof, conn, random.Random("seed-1"), max_queries=2, now=now)
    assert {q for q, _, _ in first_batch}.isdisjoint({q for q, _, _ in second_batch})

    # 60-day staleness filter + cosine-over-ytmusic ordering + entity attribution in _fresh_why.
    old_ts = (now - timedelta(days=90)).isoformat()
    recent_ts = (now - timedelta(days=5)).isoformat()
    with conn:
        conn.executemany(
            """INSERT INTO fresh_finds (query, source_url, artist, title, track_id, video_id, found_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [
                ("label:Warp", "https://boomkat.com/1", "Stale Art", "Stale Track", "cos-stale", "v-stale", old_ts),
                ("label:Warp", "https://boomkat.com/2", "YT Art", "YT Track", None, "v-yt", recent_ts),
                ("label:Warp", "https://boomkat.com/3", "Cos Art", "Cos Track", "cos-ok", "v-cos", recent_ts),
            ],
        )
    cands, _ = playlists.fresh_candidates(conn, prof, None, api_key=None, max_queries=0, max_finds=4, kind="daily", now=now)
    assert [c.track.artist for c in cands] == ["Cos Art", "YT Art"]
    assert "via Warp" in cands[0].why and "boomkat.com" in cands[0].why


def test_served_cooldown_days_allows_old_unjudged_tracks_while_keeping_permanent_exclusions():
    conn = _db()
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    old_served = (now - timedelta(days=200)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    recent_served = (now - timedelta(days=10)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    storage.record_served(conn, "Digger Daily", [
        {"track_id": "old-t", "video_id": "v-old", "artist": "Old Art", "title": "Old Song"},
    ], served_at=old_served)
    storage.record_served(conn, "Digger Daily", [
        {"track_id": "new-t", "video_id": "v-new", "artist": "New Art", "title": "New Song"},
    ], served_at=recent_served)

    prof = profile.build_feed_profile(conn, now=now)
    ex_forever = playlists.load_exclusions(conn, prof, scope="feed", served_cooldown_days=None, now=now)
    assert ex_forever.reason(_track("old-t", "Old Art", "Old Song")) == "served"
    assert ex_forever.reason(_track("new-t", "New Art", "New Song")) == "served"

    ex_180 = playlists.load_exclusions(conn, prof, scope="feed", served_cooldown_days=180, now=now)
    assert ex_180.reason(_track("old-t", "Old Art", "Old Song")) is None
    assert ex_180.reason(_track("new-t", "New Art", "New Song")) == "served"


def test_plan_playlist_includes_bridge_slots_and_distinct_keep_first_chain_seeds(monkeypatch):
    conn = _db()
    tkey1 = _add_keep(conn, "k1", "Keep Alpha", "Keep Song 1")
    tkey2 = _add_keep(conn, "k2", "Keep Beta", "Keep Song 2")
    # Seed cached neighbors for k1 and k2 so bridge-1 bridges 2 keeps.
    bkey = api._key("Bridge Act", "Shared Vibe")
    with conn:
        conn.executemany(
            """INSERT INTO keep_neighbor_fetches (track_key, cosine_id, requested, returned, fetched_at, error)
               VALUES (?, ?, 50, 1, '2026-10-01T00:00:00Z', NULL)""",
            [(tkey1, "k1"), (tkey2, "k2")],
        )
        conn.executemany(
            """INSERT INTO keep_neighbors
               (track_key, rank, neighbor_id, neighbor_key, artist, title, video_id, score)
               VALUES (?, 1, 'bridge-1', ?, 'Bridge Act', 'Shared Vibe', 'v-bridge', ?)""",
            [
                (tkey1, bkey, 0.91),
                (tkey2, bkey, 0.87),
            ],
        )

    captured_chain: dict = {}

    def fake_chain_dig(seeds, cosine_client, **kwargs):
        captured_chain["seeds"] = list(seeds)
        captured_chain["exclude_track_ids"] = kwargs.get("exclude_track_ids")
        return [
            fusion.RankedTrack(
                track=_track("ch1", "Chain Artist", "Label Cut", score=0.82),
                final_score=0.9,
                match_count=1,
                avg_score=0.82,
                seed_scores={"k1": 0.82},
                hop=1,
                via="label:Test Label",
            )
        ]

    monkeypatch.setattr("cosine_digger.chain.chain_dig", fake_chain_dig)

    class FakeClient:
        def similar(self, track_id, limit=50):
            return SimilarTracksData(
                source_track=_track(track_id, "Src", "Src"),
                similar_tracks=[
                    _track(f"s-{track_id}-1", f"Sim {track_id} 1", "Cut 1", score=0.92),
                    _track(f"s-{track_id}-2", f"Sim {track_id} 2", "Cut 2", score=0.89),
                    _track(f"s-{track_id}-3", f"Sim {track_id} 3", "Cut 3", score=0.86),
                ],
            )

    cfg = dataclasses.replace(load_config(), daily_size=6, exa_api_key=None, discogs_token="disc-tok")
    plan = playlists.plan_playlist("daily", conn, FakeClient(), cfg=cfg, now=datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert set(captured_chain["seeds"]) == {"k1", "k2"}
    assert plan["sources"]["picked_bridge"] >= 1
    assert plan["sources"]["picked_chain"] >= 1
    assert all(v == 0 for v in plan["checks"].values())
