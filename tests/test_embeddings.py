"""Offline unit and integration tests for Approach A (Acoustic Rosetta Stone).

Uses a deterministic FakeAudioEncoder (no ML model downloads, no network, no skips).
Works both with and without the optional ``[audio]`` extra installed.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import struct

import pytest
from typer.testing import CliRunner

from cosine_digger import embeddings, storage
from cosine_digger.cli import app as cli_app
from cosine_digger.fusion import RankedTrack
from cosine_digger.models import Track
from cosine_digger.slice_types import MoveCandidate


class FakeAudioEncoder:
    """Deterministic multi-window fake encoder for offline tests."""

    def __init__(
        self,
        *,
        model_id: str = embeddings.DEFAULT_MODEL_ID,
        dim: int = 8,
        duration_s: float = 240.0,
        mutate_mtime: bool = False,
        fail_paths: set[str] | None = None,
    ) -> None:
        self.model_id = model_id
        self.dim = dim
        self.duration_s = duration_s
        self.mutate_mtime = mutate_mtime
        self.fail_paths = fail_paths or set()
        self.embedded_paths: list[Path] = []
        self.sampled_windows: dict[str, list[tuple[float, float]]] = {}

    def _vec_from_seed(self, seed_bytes: bytes) -> list[float]:
        digest = hashlib.sha256(seed_bytes).digest()
        raw = [((digest[i % len(digest)] / 255.0) * 2.0 - 1.0) for i in range(self.dim)]
        if all(abs(x) < 1e-6 for x in raw):
            raw[0] = 1.0
        return embeddings._as_float_list(embeddings.l2_normalize(raw))

    def embed_file(self, path: Path) -> list[float]:
        if str(path) in self.fail_paths or path.name in self.fail_paths:
            raise embeddings.AudioDecodeError(f"Simulated unreadable audio: {path}")
        if self.mutate_mtime:
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        content = path.read_bytes()
        windows = embeddings.compute_window_offsets(self.duration_s)
        self.sampled_windows[str(path)] = windows
        window_vecs = [
            self._vec_from_seed(content + f":{start}:{end}".encode("utf-8"))
            for start, end in windows
        ]
        self.embedded_paths.append(path)
        return embeddings._as_float_list(embeddings.pool_window_embeddings(window_vecs))

    def embed_bytes(self, data: bytes, ext: str) -> list[float]:
        return self._vec_from_seed(data + ext.encode("utf-8"))


# ---------------------------------------------------------------------------
# 1. SQLite Migration _migration_v6
# ---------------------------------------------------------------------------


def test_migration_v6_upgrades_v5_db_atomically_and_preserves_data(tmp_path):
    db_path = tmp_path / "v5.db"
    with closing(storage.connect(db_path)) as conn:
        # Build a v5 database manually by applying migrations 1..5
        conn.execute("BEGIN IMMEDIATE")
        for idx, mig in enumerate(storage._MIGRATIONS[:5], start=1):
            mig(conn)
            conn.execute(f"PRAGMA user_version={idx}")
        conn.commit()

        conn.execute(
            "INSERT INTO tracks(id, path, artist, title, cosine_verified, cosine_track_id) "
            "VALUES (1, '/music/a.flac', 'Artist A', 'Track A', 1, 'cos-1')"
        )
        conn.commit()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5

        # Denied DDL during v6 must roll back atomically leaving version at 5
        def deny_landmarks(action, name, *args):
            if action == sqlite3.SQLITE_CREATE_TABLE and name == "ambient_landmarks":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny_landmarks)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            storage.migrate(conn)
        conn.set_authorizer(None)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='track_embeddings'"
        ).fetchone() is None

        # Retry succeeds and upgrades to v6 preserving existing data
        storage.migrate(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION == 6
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"track_embeddings", "ambient_landmarks"} <= tables
        assert conn.execute("SELECT artist, title, cosine_track_id FROM tracks WHERE id=1").fetchone() == (
            "Artist A",
            "Track A",
            "cos-1",
        )

        # CHECK constraint rejects invalid entity_kind
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO track_embeddings(entity_kind, entity_id, model_id, dim, vector, embedded_at) "
                "VALUES ('bogus', '1', 'discogs-effnet', 4, ?, '2026-01-01T00:00:00Z')",
                (struct.pack("<4f", 1.0, 0.0, 0.0, 0.0),),
            )

        # Repeat migrate() is a no-op
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        storage.migrate(conn)
        conn.set_trace_callback(None)
        assert statements == ["PRAGMA user_version"]


# ---------------------------------------------------------------------------
# 2. Vector serialization & multi-window whole-track pooling
# ---------------------------------------------------------------------------


def test_vector_pack_unpack_little_endian_float32_and_zero_norm_rejection():
    blob, dim = embeddings.pack_vector([3.0, 4.0, 0.0, 0.0])
    assert dim == 4
    assert len(blob) == 16
    raw = struct.unpack("<4f", blob)
    assert math.isclose(raw[0], 0.6, rel_tol=1e-6)
    assert math.isclose(raw[1], 0.8, rel_tol=1e-6)

    unpacked = embeddings._as_float_list(embeddings.unpack_vector(blob, dim))
    assert math.isclose(math.sqrt(sum(v * v for v in unpacked)), 1.0, rel_tol=1e-5)

    with pytest.raises(ValueError):
        embeddings.pack_vector([0.0, 0.0, 0.0])


def test_multi_window_offsets_span_15_to_85_percent_not_intro_only():
    offsets = embeddings.compute_window_offsets(240.0, window_s=20.0, num_windows=5)
    assert 3 <= len(offsets) <= 5
    # First window starts well past 0s (centered around 15% = 36s)
    assert offsets[0][0] >= 20.0
    # Last window reaches past 75% of track duration (centered around 85% = 204s)
    assert offsets[-1][1] >= 180.0
    # All windows are strictly ordered and non-intro-only
    assert all(offsets[i][0] < offsets[i + 1][0] for i in range(len(offsets) - 1))

    # Pool and window_max_similarity
    w1 = [1.0, 0.0, 0.0, 0.0]
    w2 = [0.0, 1.0, 0.0, 0.0]
    pooled = embeddings._as_float_list(embeddings.pool_window_embeddings([w1, w2]))
    assert math.isclose(pooled[0], math.sqrt(0.5), rel_tol=1e-5)
    assert math.isclose(pooled[1], math.sqrt(0.5), rel_tol=1e-5)
    assert math.isclose(embeddings.window_max_similarity([w1, w2], [0.0, 1.0, 0.0, 0.0]), 1.0, rel_tol=1e-6)


# ---------------------------------------------------------------------------
# 3. Incremental embed scan: idempotent, multi-window, mtime_ns read-only guard
# ---------------------------------------------------------------------------


def test_scan_library_embeddings_incremental_multi_window_and_mtime_guard(tmp_path):
    db_path = tmp_path / "taste.db"
    music = tmp_path / "music"
    music.mkdir()
    f1 = music / "track1.flac"
    f2 = music / "track2.flac"
    f3 = music / "bad.flac"
    f1.write_bytes(b"audio-one")
    f2.write_bytes(b"audio-two")
    f3.write_bytes(b"corrupt-audio")

    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        conn.executemany(
            "INSERT INTO tracks(id, path, artist, title) VALUES (?, ?, ?, ?)",
            [
                (1, str(f1), "Artist 1", "Title 1"),
                (2, str(f2), "Artist 2", "Title 2"),
                (3, str(f3), "Artist 3", "Bad Track"),
                (4, str(music / "missing.flac"), "Artist 4", "Missing"),
                (5, "plex:999", "Plex Artist", "Plex Track"),
            ],
        )
        conn.commit()

        encoder = FakeAudioEncoder(dim=8, duration_s=300.0, fail_paths={"bad.flac"})
        stats1 = embeddings.scan_library_embeddings(conn, encoder, batch_size=1)
        assert stats1["embedded"] == 2
        assert stats1["already_embedded"] == 0
        assert stats1["skipped"] == 2  # missing file + plex:999
        assert stats1["errors"] == 1
        assert len(encoder.sampled_windows[str(f1)]) == 5
        assert encoder.sampled_windows[str(f1)][0][0] > 24.0  # not intro-only!

        # SHA-256 recorded and embedding retrievable
        sha_row = conn.execute(
            "SELECT audio_sha256, dim, length(vector) FROM track_embeddings "
            "WHERE entity_kind='library' AND entity_id='1' AND model_id=?",
            (encoder.model_id,),
        ).fetchone()
        assert sha_row == (hashlib.sha256(b"audio-one").hexdigest(), 8, 32)

        # Idempotent re-run does not re-embed tracks 1 & 2
        encoder.embedded_paths.clear()
        stats2 = embeddings.scan_library_embeddings(conn, encoder, batch_size=1)
        assert stats2["embedded"] == 0
        assert stats2["already_embedded"] == 2
        assert encoder.embedded_paths == []

        # Read-only safety violation MUST raise RuntimeError immediately
        f4 = music / "mutated.flac"
        f4.write_bytes(b"audio-four")
        conn.execute("INSERT INTO tracks(id, path, artist, title) VALUES (6, ?, 'A6', 'T6')", (str(f4),))
        conn.commit()
        mutating_encoder = FakeAudioEncoder(dim=8, mutate_mtime=True)
        with pytest.raises(RuntimeError, match="SAFETY VIOLATION: mtime changed"):
            embeddings.scan_library_embeddings(conn, mutating_encoder)


# ---------------------------------------------------------------------------
# 4. Minimum pool guard (1,000 tracks / 500 artists)
# ---------------------------------------------------------------------------


def test_minimum_pool_guard_refuses_small_pool_and_passes_at_threshold(tmp_path):
    db_path = tmp_path / "pool.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        # Insert 5 landmarks -> far below 1,000 tracks / 500 artists
        for i in range(5):
            cid = f"lm-{i}"
            embeddings.save_landmark(
                conn, cosine_id=cid, artist=f"Artist {i}", title=f"Track {i}",
                style_bucket="ambient", commit=False,
            )
            embeddings.save_embedding(
                conn, "landmark", cid, embeddings.DEFAULT_MODEL_ID,
                [1.0, 0.05 * i, 0.0, 0.0], commit=False,
            )
        conn.commit()

        query = [1.0, 0.0, 0.0, 0.0]
        blocked = embeddings.nearest_indexed_proxies(conn, query)
        assert blocked.pool_too_small is True
        assert blocked.proxies == []
        assert blocked.pool_tracks == 5
        assert blocked.pool_artists == 5
        assert any("pool_too_small" in w for w in blocked.warnings)

        # allow_small_pool=True overrides the guard explicitly
        allowed = embeddings.nearest_indexed_proxies(conn, query, allow_small_pool=True, top_k=3)
        assert allowed.pool_too_small is False
        assert len(allowed.proxies) == 3

        # Populate up to 1,000 tracks across 500 distinct artists -> default gate passes!
        for i in range(5, 1000):
            cid = f"lm-{i}"
            artist_idx = i % 500
            angle = (i * 0.017) % (2.0 * math.pi)
            vec = [math.cos(angle), math.sin(angle), 0.1 * ((i % 7) - 3), 0.05]
            embeddings.save_landmark(
                conn, cosine_id=cid, artist=f"Artist {artist_idx}", title=f"Track {i}",
                style_bucket="dub" if i % 2 else "ambient", commit=False,
            )
            embeddings.save_embedding(
                conn, "landmark", cid, embeddings.DEFAULT_MODEL_ID, vec, commit=False,
            )
        conn.commit()

        passed = embeddings.nearest_indexed_proxies(conn, query, top_k=5)
        assert passed.pool_too_small is False
        assert passed.pool_tracks == 1000
        assert passed.pool_artists == 500
        assert len(passed.proxies) == 5
        # max_per_artist=1 enforced
        artists = [p.artist for p in passed.proxies]
        assert len(artists) == len(set(artists))


# ---------------------------------------------------------------------------
# 5. CSLS hub suppression
# ---------------------------------------------------------------------------


def test_csls_demotes_synthetic_hub_relative_to_true_local_neighbor(tmp_path):
    """A hub sitting at the centroid of a dense cluster has higher raw cosine to
    the query than a true local neighbor, but CSLS penalizes its high r_k(x)
    and promotes the true local neighbor to rank #1."""
    db_path = tmp_path / "csls.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)

        # Dense cluster of 12 landmarks around [1, 0, 0, 0]
        for i in range(12):
            cid = f"cluster-{i}"
            vec = [0.995, 0.05 + 0.005 * i, 0.0, 0.0]
            embeddings.save_landmark(conn, cosine_id=cid, artist=f"Cluster Artist {i}", title=f"C{i}", commit=False)
            embeddings.save_embedding(conn, "landmark", cid, embeddings.DEFAULT_MODEL_ID, vec, commit=False)

        # Synthetic HUB at [0.92, 0.39, 0, 0] — sits close to the entire cluster (high r_k)
        # AND slightly closer to query [0.60, 0.80, 0, 0] in raw cosine than the true neighbor!
        # Let's check:
        #   q = [0.60, 0.80, 0, 0]
        #   hub = normalize([0.86, 0.51, 0, 0]) -> cos(q, hub) = 0.60*0.86 + 0.80*0.51 = 0.924
        #   hub to cluster [~0.998, ~0.07, 0, 0] -> cos ~= 0.894 -> r_k(hub) ~= 0.894!
        #   local_neighbor = normalize([0.45, 0.85, 0.27, 0]) -> cos(q, local) ~= 0.950? Let's tune so
        #   cos(q, hub) > cos(q, local_neighbor), while csls(q, local_neighbor) > csls(q, hub)!
        #   q = [0.60, 0.80, 0.0, 0.0]
        #   hub = normalize([0.88, 0.475, 0.0, 0.0]) -> cos(q, hub) = 0.528 + 0.380 = 0.908, r_k(hub) ~= 0.90
        #   local = normalize([0.40, 0.82, 0.41, 0.0]) -> cos(q, local) = 0.24 + 0.656 = 0.896 < 0.908!
        #   local to cluster [~0.998, ~0.07, 0, 0] -> cos ~= 0.457 -> r_k(local) ~= 0.48!
        #   csls(hub)   = 2*0.908 - r_k(q) - 0.90 = 0.916 - r_k(q)
        #   csls(local) = 2*0.896 - r_k(q) - 0.48 = 1.312 - r_k(q) >> csls(hub)!
        hub_vec = [0.88, 0.475, 0.0, 0.0]
        local_vec = [0.40, 0.82, 0.41, 0.0]
        query_vec = [0.60, 0.80, 0.0, 0.0]

        assert embeddings.cosine_sim(query_vec, hub_vec) > embeddings.cosine_sim(query_vec, local_vec)

        embeddings.save_landmark(conn, cosine_id="hub-track", artist="Hub Artist", title="Average Hub", commit=False)
        embeddings.save_embedding(conn, "landmark", "hub-track", embeddings.DEFAULT_MODEL_ID, hub_vec, commit=False)
        embeddings.save_landmark(conn, cosine_id="local-track", artist="Local Artist", title="True Neighbor", commit=False)
        embeddings.save_embedding(conn, "landmark", "local-track", embeddings.DEFAULT_MODEL_ID, local_vec, commit=False)
        conn.commit()

        result = embeddings.nearest_indexed_proxies(
            conn, query_vec, allow_small_pool=True, top_k=5, min_sim=0.72, csls_k=10
        )
        assert len(result.proxies) >= 2
        assert result.proxies[0].cosine_id == "local-track"
        hub_match = next(p for p in result.proxies if p.cosine_id == "hub-track")
        assert hub_match.raw_sim > result.proxies[0].raw_sim
        assert result.proxies[0].csls_score > hub_match.csls_score


# ---------------------------------------------------------------------------
# 6. Flat-margin & batch collapse detection + pool audit
# ---------------------------------------------------------------------------


def test_flat_margin_and_batch_collapse_detection_and_audit(tmp_path):
    db_path = tmp_path / "diag.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        # 55 nearly identical landmarks around [1, 0, 0, 0] -> flat #1 vs #50 margin (< 0.03)
        for i in range(55):
            cid = f"flat-{i}"
            vec = [1.0, 0.001 * i, 0.0, 0.0]
            embeddings.save_landmark(
                conn, cosine_id=cid, artist=f"Flat Artist {i}", title=f"Cut {i}",
                style_bucket="ambient", commit=False,
            )
            embeddings.save_embedding(conn, "landmark", cid, embeddings.DEFAULT_MODEL_ID, vec, commit=False)
        conn.commit()

        res = embeddings.nearest_indexed_proxies(
            conn, [1.0, 0.0, 0.0, 0.0], allow_small_pool=True, top_k=3
        )
        assert res.flat_margin is True
        assert res.margin_1_50 is not None and res.margin_1_50 < 0.03
        assert any("flat_margin" in w for w in res.warnings)

        # Batch collapse: 3 of 4 seeds map to same top proxy (75% > 30%)
        p_same = embeddings.ProxyMatch("hub-1", "Hub", "One", None, "landmark", "hub-1", 0.88, 0.40)
        p_diff = embeddings.ProxyMatch("other-1", "Other", "Two", None, "landmark", "other-1", 0.85, 0.50)
        r_same = embeddings.ProxySearchResult(proxies=[p_same], pool_tracks=1000, pool_artists=500)
        r_diff = embeddings.ProxySearchResult(proxies=[p_diff], pool_tracks=1000, pool_artists=500)

        collapsed = embeddings.check_batch_collapse({"s1": r_same, "s2": r_same, "s3": r_same, "s4": r_diff})
        assert collapsed.collapsed is True
        assert collapsed.collapse_rate == 0.75
        assert collapsed.top_proxy_id == "hub-1"
        assert collapsed.warning and "Hub collapse detected" in collapsed.warning

        # No collapse when all 4 seeds map to distinct proxies (25% <= 30%)
        distinct = {
            f"s{i}": embeddings.ProxySearchResult(
                proxies=[embeddings.ProxyMatch(f"p-{i}", f"A{i}", f"T{i}", None, "landmark", f"p-{i}", 0.85, 0.5)],
                pool_tracks=1000, pool_artists=500,
            )
            for i in range(4)
        }
        ok_report = embeddings.check_batch_collapse(distinct)
        assert ok_report.collapsed is False
        assert ok_report.warning is None

        # Pool audit reports counts, gate status, style buckets, and top hubs
        audit = embeddings.audit_embedding_pool(conn)
        assert audit.landmarks == 55
        assert audit.pool_tracks == 55
        assert audit.passes_gate is False
        assert audit.style_buckets == {"ambient": 55}
        assert len(audit.top_hubs) == 10


# ---------------------------------------------------------------------------
# 7. Closed-loop hop-2 direct audio re-ranking & drift warning
# ---------------------------------------------------------------------------


def test_hop2_direct_audio_rerank_promotes_true_match_and_flags_drift():
    seed_vec = [1.0, 0.0, 0.0, 0.0]

    def make_cand(cid: str, score: float) -> MoveCandidate:
        track = Track(id=cid, name=f"Title {cid}", artist=f"Artist {cid}", track=f"Title {cid}")
        ranked = RankedTrack(
            track=track, final_score=score, match_count=1, avg_score=score, seed_scores={"p1": score}
        )
        return MoveCandidate(
            ranked=ranked,
            route={"nearest_seed": "library:1", "layout_seed": "library:1"},
        )

    # Candidate A has highest RRF score (1.0) but drifted acoustically (orthogonal to seed)
    # Candidate B has lower RRF score (0.55) but matches the original seed audio closely!
    candidates = [make_cand("drift-a", 1.0), make_cand("match-b", 0.55)]
    cand_vecs = {
        "drift-a": [0.1, 0.995, 0.0, 0.0],  # direct_audio_sim ~= 0.10
        "match-b": [0.96, 0.28, 0.0, 0.0],  # direct_audio_sim ~= 0.96
    }

    reranked, notes = embeddings.rerank_candidates_by_seed_audio(
        candidates,
        {"library:1": seed_vec},
        cand_vecs,
        proxy_sims_by_origin={"library:1": 0.88},
        model_id="mert",
    )
    assert reranked[0].ranked.track.id == "match-b"
    assert reranked[0].route["proxy_sim"] == 0.88
    assert reranked[0].route["direct_audio_sim"] > 0.95
    assert reranked[0].route["hop2_model_id"] == "mert"
    assert reranked[1].ranked.track.id == "drift-a"
    assert reranked[1].route["direct_audio_sim"] < 0.15
    assert all(0.0 <= c.ranked.final_score <= 1.0 for c in reranked)

    # Weak direct audio match across all candidates triggers S-N-ACOUSTIC-DRIFT
    weak_vecs = {
        "drift-a": [0.55, 0.835, 0.0, 0.0],
        "match-b": [0.58, 0.815, 0.0, 0.0],
    }
    _, drift_notes = embeddings.rerank_candidates_by_seed_audio(
        candidates,
        {"library:1": seed_vec},
        weak_vecs,
        proxy_sims_by_origin={"library:1": 0.88},
    )
    assert len(drift_notes) == 1
    assert drift_notes[0]["code"] == "S-N-ACOUSTIC-DRIFT"
    assert "Proxy sim 0.88" in drift_notes[0]["message"]
    assert "catalog may be thin" in drift_notes[0]["message"]


# ---------------------------------------------------------------------------
# 8. CLI embed commands & graceful degradation without [audio]
# ---------------------------------------------------------------------------


def test_embed_cli_audit_status_nearest_and_anti_bias_guard(tmp_path, monkeypatch):
    db_path = tmp_path / "cli_taste.db"
    monkeypatch.setenv("COSINE_DIGGER_HOME", str(tmp_path))
    monkeypatch.setenv("COSINE_DIGGER_DB", str(db_path))

    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        conn.execute(
            "INSERT INTO tracks(id, path, artist, title, cosine_verified) VALUES (1, '/a.flac', 'Seed Artist', 'Seed Song', 0)"
        )
        embeddings.save_embedding(conn, "library", "1", embeddings.DEFAULT_MODEL_ID, [1.0, 0.0, 0.0, 0.0])
        embeddings.save_landmark(conn, cosine_id="lm-1", artist="Proxy Artist", title="Proxy Song", style_bucket="ambient")
        embeddings.save_embedding(conn, "landmark", "lm-1", embeddings.DEFAULT_MODEL_ID, [0.98, 0.2, 0.0, 0.0])
        conn.commit()

    runner = CliRunner()

    # embed audit --json
    res_audit = runner.invoke(cli_app, ["embed", "audit", "--json"])
    assert res_audit.exit_code == 0, res_audit.output
    data = json.loads(res_audit.output)
    assert data["embedded_library"] == 1
    assert data["landmarks"] == 1
    assert data["passes_gate"] is False

    # embed status
    res_status = runner.invoke(cli_app, ["embed", "status"])
    assert res_status.exit_code == 0, res_status.output
    assert "Audio Embedding Pool Audit" in res_status.output

    # embed nearest with --allow-small-pool --json
    res_nearest = runner.invoke(cli_app, ["embed", "nearest", "Seed Artist - Seed Song", "--allow-small-pool", "--json"])
    assert res_nearest.exit_code == 0, res_nearest.output
    near_data = json.loads(res_nearest.output)
    assert near_data["library_id"] == 1
    assert near_data["proxies"][0]["cosine_id"] == "lm-1"

    # embed landmarks --no-stratified is refused (anti-bias guard)
    res_refused = runner.invoke(cli_app, ["embed", "landmarks", "--no-stratified"])
    assert res_refused.exit_code == 2
    assert "Refused" in res_refused.output


def test_graceful_degradation_when_audio_extra_absent(monkeypatch):
    monkeypatch.setattr(embeddings.importlib.util, "find_spec", lambda name: None)
    assert embeddings.has_audio_extra() is False
    with pytest.raises(embeddings.AudioExtraMissingError, match="\\[audio\\]"):
        embeddings.get_encoder("discogs-effnet")


# ---------------------------------------------------------------------------
# 9. Astra review regression tests
# ---------------------------------------------------------------------------


def test_rk_cache_full_vector_fingerprint_invalidates_on_late_coordinate_change(tmp_path):
    db_path = tmp_path / "cache_hash.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        # Two landmarks sharing identical first 4 coordinates but differing in coordinate 5!
        embeddings.save_landmark(conn, cosine_id="lm-a", artist="Artist A", title="A")
        embeddings.save_landmark(conn, cosine_id="lm-b", artist="Artist B", title="B")
        embeddings.save_embedding(
            conn, "landmark", "lm-a", embeddings.DEFAULT_MODEL_ID,
            [0.5, 0.5, 0.5, 0.5, 0.0, 0.0],
        )
        embeddings.save_embedding(
            conn, "landmark", "lm-b", embeddings.DEFAULT_MODEL_ID,
            [0.5, 0.5, 0.5, 0.5, 0.0, 0.0],
        )
        pool1 = embeddings.load_indexed_pool(conn)
        fp1 = embeddings._pool_fingerprint(pool1)

        # Mutate coordinate 5 only -> fingerprint MUST change!
        embeddings.save_embedding(
            conn, "landmark", "lm-b", embeddings.DEFAULT_MODEL_ID,
            [0.5, 0.5, 0.5, 0.5, 1.0, 0.0],
        )
        pool2 = embeddings.load_indexed_pool(conn)
        fp2 = embeddings._pool_fingerprint(pool2)
        assert fp1 != fp2


def test_hard_pool_guard_cannot_be_bypassed_by_small_min_pool_override(tmp_path):
    db_path = tmp_path / "hard_guard.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        embeddings.save_landmark(conn, cosine_id="lm-1", artist="Artist 1", title="T1")
        embeddings.save_embedding(conn, "landmark", "lm-1", embeddings.DEFAULT_MODEL_ID, [1.0, 0.0, 0.0, 0.0])

        res = embeddings.nearest_indexed_proxies(
            conn, [1.0, 0.0, 0.0, 0.0],
            min_pool_tracks=1, min_pool_artists=1, allow_small_pool=False,
        )
        assert res.pool_too_small is True
        assert res.proxies == []


def test_flat_margin_rounding_no_contradictory_0_030_warning(tmp_path):
    db_path = tmp_path / "margin_round.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        # Cosine similarities 1.00 and ~0.970 -> rounded margin is 0.030 (NOT < 0.03)
        embeddings.save_landmark(conn, cosine_id="lm-1", artist="Artist 1", title="T1")
        embeddings.save_landmark(conn, cosine_id="lm-2", artist="Artist 2", title="T2")
        embeddings.save_embedding(conn, "landmark", "lm-1", embeddings.DEFAULT_MODEL_ID, [1.0, 0.0, 0.0, 0.0])
        embeddings.save_embedding(
            conn, "landmark", "lm-2", embeddings.DEFAULT_MODEL_ID,
            [0.97, math.sqrt(1.0 - 0.97 * 0.97), 0.0, 0.0],
        )
        res = embeddings.nearest_indexed_proxies(conn, [1.0, 0.0, 0.0, 0.0], allow_small_pool=True)
        assert res.margin_1_50 == 0.03
        assert res.flat_margin is False
        assert not any("flat_margin" in w for w in res.warnings)


def test_readonly_file_guard_runs_in_finally_even_on_decoder_exception(tmp_path):
    f = tmp_path / "track.flac"
    f.write_bytes(b"original")
    with pytest.raises(RuntimeError, match="SAFETY VIOLATION: mtime changed"):
        with embeddings.readonly_file_guard(f):
            st = os.stat(f)
            os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
            raise ValueError("decoder failed after mutating mtime")


def test_short_track_21s_produces_three_windows():
    offsets = embeddings.compute_window_offsets(21.0, window_s=20.0, num_windows=5)
    assert len(offsets) == 3
    assert offsets[0][0] == 0.0
    assert offsets[-1][1] == 21.0


def test_select_embedding_output_rejects_400_class_classifier_over_1280_embedding():
    class FakeOut:
        def __init__(self, name, shape):
            self.name = name
            self.shape = shape

    outputs = [
        FakeOut("classifier:1", [None, 400]),
        FakeOut("other:2", [None, 2048]),
        FakeOut("PartitionedCall:0", [None, 1280]),
    ]
    chosen = embeddings._select_embedding_output(outputs, expected_dim=1280)
    assert chosen.name == "PartitionedCall:0"

    # Rejects lone 400-class classifier when 1280-d embedding is expected
    with pytest.raises(RuntimeError, match="no 1280-d embedding output"):
        embeddings._select_embedding_output([FakeOut("classifier:1", [None, 400])], expected_dim=1280)


def test_mert_rejects_unpinned_revision():
    with pytest.raises(ValueError, match="pinned 40-character git commit SHA"):
        embeddings.MERTEncoder(revision="main", download=False)


def test_itunes_preview_rejects_remix_and_solo_prefix_mismatch():
    import httpx

    payload = {
        "results": [
            {
                "artistName": "Ulla Straus",
                "trackName": "Tears (Remix)",
                "previewUrl": "https://example.com/wrong-remix.m4a",
            },
            {
                "artistName": "Ulla",
                "trackName": "Tears",
                "previewUrl": "https://example.com/exact-tears.m4a",
            },
        ]
    }
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)))
    try:
        assert embeddings.fetch_itunes_preview_url("Ulla", "Tears", client=client) == "https://example.com/exact-tears.m4a"
        # When only remix exists, must return None (never cache a remix under original ID)
        only_remix = {"results": [payload["results"][0]]}
        client2 = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=only_remix)))
        try:
            assert embeddings.fetch_itunes_preview_url("Ulla", "Tears", client=client2) is None
        finally:
            client2.close()
    finally:
        client.close()


def test_deezer_preview_first_and_remix_rejection():
    import httpx

    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.host)
        if req.url.host == "api.deezer.com":
            q = req.url.params.get("q", "")
            if "Tears" in q:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "artist": {"name": "Ulla"},
                                "title": "Tears (Remix)",
                                "preview": "https://cdn.example/remix.mp3",
                            },
                            {
                                "artist": {"name": "Ulla"},
                                "title": "Tears",
                                "preview": "https://cdn.example/tears.mp3",
                            },
                        ]
                    },
                )
            return httpx.Response(200, json={"data": []})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "artistName": "Perila",
                        "trackName": "Over Me",
                        "previewUrl": "https://itunes.example/over-me.m4a",
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        # Hit on Deezer: never touches iTunes and skips the remix
        assert embeddings.fetch_preview_url("Ulla", "Tears", client=client) == "https://cdn.example/tears.mp3"
        assert calls == ["api.deezer.com"]
        # Miss on Deezer: falls back to iTunes
        assert embeddings.fetch_preview_url("Perila", "Over Me", client=client) == "https://itunes.example/over-me.m4a"
        assert calls == ["api.deezer.com", "api.deezer.com", "itunes.apple.com"]
    finally:
        client.close()


def test_itunes_429_sets_cooldown():
    import httpx

    itunes_hits = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal itunes_hits
        if req.url.host == "api.deezer.com":
            return httpx.Response(200, json={"data": []})
        itunes_hits += 1
        return httpx.Response(429, text="rate limited")

    state: dict[str, float] = {}
    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        assert embeddings.fetch_preview_url("Artist A", "Track 1", client=client, itunes_state=state) is None
        assert itunes_hits == 1
        assert state.get("cooldown_until", 0.0) > 0.0
        # Subsequent miss during cooldown must skip iTunes completely
        assert embeddings.fetch_preview_url("Artist B", "Track 2", client=client, itunes_state=state) is None
        assert itunes_hits == 1
    finally:
        client.close()


def test_build_stratified_landmarks_concurrent(tmp_path):
    import httpx
    from cosine_digger.models import SimilarTracksResponse, Track

    db_path = tmp_path / "concurrent_landmarks.db"

    class FakeCosine:
        def search(self, query: str, limit: int = 100):
            return [
                Track(id=f"{query}-{i}", artist=f"Artist {i % 8}", track=f"Track {i}", name=f"Track {i}")
                for i in range(12)
            ]

        def similar(self, track_id: str, limit: int = 50):
            return SimilarTracksResponse(
                source_track=Track(id=track_id, artist="Src", track="Src", name="Src"),
                similar_tracks=[],
            )

    def preview_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f"audio-{req.url.path}".encode("utf-8"))

    http = httpx.Client(transport=httpx.MockTransport(preview_handler))
    try:
        with closing(storage.connect(db_path)) as conn:
            storage.migrate(conn)
            stats = embeddings.build_stratified_landmarks(
                conn,
                FakeCosine(),
                FakeAudioEncoder(dim=4),
                target=6,
                max_per_artist=1,
                concurrency=4,
                buckets=(("ambient", ("amb",)), ("dub", ("dub",))),
                http_client=http,
                preview_resolver=lambda artist, title: f"https://cdn.example/{artist}-{title}.mp3",
            )
            assert stats["total_landmarks"] == 6
            rows = conn.execute("SELECT artist FROM ambient_landmarks").fetchall()
            artists = [r[0] for r in rows]
            assert len(artists) == 6
            assert len(set(artists)) == 6
    finally:
        http.close()


def test_scan_reembeds_modified_file_applies_limit_to_eligible_and_propagates_model_errors(tmp_path):
    db_path = tmp_path / "scan_edge.db"
    music = tmp_path / "music"
    music.mkdir()
    f1 = music / "one.flac"
    f2 = music / "two.flac"
    f1.write_bytes(b"v1-audio")
    f2.write_bytes(b"two-audio")

    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        conn.executemany(
            "INSERT INTO tracks(id, path, artist, title, size_bytes) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "plex:100", "Plex", "Skip Me", 10),
                (2, str(f1), "A1", "T1", len(b"v1-audio")),
                (3, str(f2), "A2", "T2", len(b"two-audio")),
            ],
        )
        conn.commit()

        enc = FakeAudioEncoder(dim=4)
        # limit=1 skips plex:100 and embeds track 2 (does NOT stall on plex:100!)
        st1 = embeddings.scan_library_embeddings(conn, enc, limit=1, batch_size=2)
        assert st1["embedded"] == 1
        assert st1["skipped"] == 1
        vec_v1 = embeddings.load_embedding(conn, "library", "2", enc.model_id)

        # Modify f1 contents with SAME size & backdated mtime -> SHA check MUST still re-embed track 2!
        f1.write_bytes(b"v2-audio")
        old_ts = os.stat(f1).st_mtime_ns - 60_000_000_000
        os.utime(f1, ns=(old_ts, old_ts))
        st2 = embeddings.scan_library_embeddings(conn, enc, limit=1, batch_size=2)
        assert st2["embedded"] == 1
        vec_v2 = embeddings.load_embedding(conn, "library", "2", enc.model_id)
        assert embeddings._as_float_list(vec_v2) != embeddings._as_float_list(vec_v1)

        # Model-wide ValueError/RuntimeError (not AudioDecodeError) must propagate immediately
        class BrokenModelEncoder(FakeAudioEncoder):
            def embed_file(self, path: Path) -> list[float]:
                raise ValueError("ONNX model shape error")

        with pytest.raises(ValueError, match="ONNX model shape error"):
            embeddings.scan_library_embeddings(conn, BrokenModelEncoder(dim=4))


def test_build_stratified_landmarks_propagates_auth_error_immediately(tmp_path):
    from cosine_digger.client import CosineAuthError

    db_path = tmp_path / "auth.db"
    calls = 0

    class AuthFailCosine:
        def search(self, q, limit=100):
            nonlocal calls
            calls += 1
            raise CosineAuthError("401 Unauthorized")

    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        with pytest.raises(CosineAuthError):
            embeddings.build_stratified_landmarks(conn, AuthFailCosine(), FakeAudioEncoder(dim=4), target=10, itunes_delay_s=0)
    assert calls == 1


def test_hop2_rerank_isolates_exact_candidates_and_mixed_model_dimensions(tmp_path):
    from cosine_digger.slice_types import Point, Resolution

    db_path = tmp_path / "mixed_hop2.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        # Origin 1 has a 4-d MERT embedding; Origin 2 only has a 6-d discogs-effnet embedding!
        embeddings.save_embedding(conn, "library", "1", "mert", [1.0, 0.0, 0.0, 0.0])
        embeddings.save_embedding(conn, "library", "2", "discogs-effnet", [1.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        embeddings.save_embedding(conn, "catalog", "ac-1", "mert", [0.95, 0.31, 0.0, 0.0])
        embeddings.save_embedding(conn, "catalog", "ac-2", "discogs-effnet", [0.92, 0.39, 0.0, 0.0, 0.0, 0.0])
        embeddings.save_embedding(conn, "catalog", "ex-1", "mert", [0.0, 1.0, 0.0, 0.0])
        conn.commit()

    def make_cand(cid: str, score: float, seed_scores: dict[str, float | None], nearest: str) -> MoveCandidate:
        t = Track(id=cid, name=cid, artist=f"Art {cid}", track=cid)
        rt = RankedTrack(track=t, final_score=score, match_count=1, avg_score=score, seed_scores={"s": score})
        return MoveCandidate(ranked=rt, route={"seed_scores": seed_scores, "nearest_seed": nearest, "layout_seed": nearest})

    resolution = Resolution(
        origins=[
            Point(point_id="track:exact", kind="track", name="Exact - Seed", cosine_id="ex-seed"),
            Point(point_id="library:1", kind="track", name="Lib 1", library_id=1),
            Point(point_id="library:2", kind="track", name="Lib 2", library_id=2),
        ],
        resolved_tracks=[],
        seed_to_origin={},
        acoustic_origins={
            "library:1": {"library_id": 1, "proxy_sim": 0.90},
            "library:2": {"library_id": 2, "proxy_sim": 0.88},
        },
    )
    candidates = [
        make_cand("ex-1", 1.0, {"track:exact": 0.95, "library:1": None, "library:2": None}, "track:exact"),
        make_cand("ac-1", 0.8, {"track:exact": None, "library:1": 0.90, "library:2": None}, "library:1"),
        make_cand("ac-2", 0.7, {"track:exact": None, "library:1": None, "library:2": 0.85}, "library:2"),
    ]
    reranker = embeddings.make_hop2_reranker(db_path, model_id="discogs-effnet", hop2_model_id="mert")
    reranked, notes = reranker(resolution, candidates)
    by_id = {c.ranked.track.id: c for c in reranked}
    # Exact-seed candidate is completely untouched (score=1.0, no proxy_sim, no direct_audio_sim, no false drift!)
    assert by_id["ex-1"].ranked.final_score == 1.0
    assert "proxy_sim" not in by_id["ex-1"].route
    assert "direct_audio_sim" not in by_id["ex-1"].route
    assert by_id["ac-1"].route["direct_audio_sim"] > 0.90
    assert by_id["ac-2"].route["direct_audio_sim"] > 0.90
    assert notes == []


def test_make_hop2_reranker_honors_cancellation_and_live_budget(tmp_path):
    from cosine_digger.slice_types import Point, Resolution

    db_path = tmp_path / "cancel_hop2.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        embeddings.save_embedding(conn, "library", "1", embeddings.DEFAULT_MODEL_ID, [1.0, 0.0, 0.0, 0.0])
        conn.commit()

    cancelled = False
    lookups = 0

    def resolver(artist: str, title: str) -> str | None:
        nonlocal cancelled, lookups
        lookups += 1
        cancelled = True  # cancel during the very first lookup!
        return None

    resolution = Resolution(
        origins=[Point(point_id="library:1", kind="track", name="Lib 1", library_id=1)],
        resolved_tracks=[],
        seed_to_origin={},
        acoustic_origins={"library:1": {"library_id": 1, "proxy_sim": 0.88}},
    )
    cands = [
        MoveCandidate(
            ranked=RankedTrack(
                track=Track(id=f"c-{i}", name=f"T{i}", artist=f"A{i}", track=f"T{i}"),
                final_score=0.9, match_count=1, avg_score=0.9, seed_scores={"p": 0.9},
            ),
            route={"seed_scores": {"library:1": 0.9}, "nearest_seed": "library:1", "layout_seed": "library:1"},
        )
        for i in range(20)
    ]
    reranker = embeddings.make_hop2_reranker(
        db_path,
        encoder=FakeAudioEncoder(dim=4),
        preview_resolver=resolver,
        allow_live_previews=True,
        cancelled=lambda: cancelled,
    )
    reranker(resolution, cands)
    assert lookups == 1


def test_eval_rosetta_single_origin_alias_exclusion_and_cohort_separation():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "eval_rosetta", Path(__file__).resolve().parents[1] / "scripts" / "eval_rosetta.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # _filter_excluded_candidates strips Original Mix recording key alias and proxy video_id alias
    c_orig_alias = MoveCandidate(
        ranked=RankedTrack(
            track=Track(id="other-id", name="Song (Original Mix)", artist="Artist", track="Song (Original Mix)"),
            final_score=1.0, match_count=1, avg_score=1.0, seed_scores={"p": 1.0},
        ),
        route={"aliases": [{"cosine_id": "other-id", "video_id": None}]},
    )
    c_vid_alias = MoveCandidate(
        ranked=RankedTrack(
            track=Track(id="vid-dup", name="Other", artist="Proxy Art", track="Other", video_id="v-proxy"),
            final_score=0.9, match_count=1, avg_score=0.9, seed_scores={"p": 0.9},
        ),
        route={"aliases": [{"cosine_id": "vid-dup", "video_id": "v-proxy"}]},
    )
    c_valid = MoveCandidate(
        ranked=RankedTrack(
            track=Track(id="good-1", name="Fresh", artist="New Artist", track="Fresh", video_id="v-good"),
            final_score=0.8, match_count=1, avg_score=0.8, seed_scores={"p": 0.8},
        ),
        route={"aliases": [{"cosine_id": "good-1", "video_id": "v-good"}]},
    )
    kept = mod._filter_excluded_candidates(
        [c_orig_alias, c_vid_alias, c_valid],
        exclude_ids={"seed-id"},
        exclude_keys={"artist|song"},
        exclude_videos={"v-proxy"},
    )
    assert [c.ranked.track.id for c in kept] == ["good-1"]


def test_rerank_preserves_exact_only_tail_scores_and_exclude_recording_keys(tmp_path):
    # M13: exact-only candidate in tail past top_n=1 keeps its exact score untouched!
    def make_c(cid: str, score: float, seed_scores: dict[str, float | None], nearest: str) -> MoveCandidate:
        t = Track(id=cid, name=cid, artist=f"Art {cid}", track=cid)
        rt = RankedTrack(track=t, final_score=score, match_count=1, avg_score=score, seed_scores={"s": score})
        return MoveCandidate(ranked=rt, route={"seed_scores": seed_scores, "nearest_seed": nearest, "layout_seed": nearest})

    c_ac = make_c("ac-1", 0.9, {"track:exact": None, "lib:1": 0.9}, "lib:1")
    c_tail_ex = make_c("ex-tail", 0.6, {"track:exact": 0.6, "lib:1": None}, "track:exact")
    reranked, _ = embeddings.rerank_candidates_by_seed_audio(
        [c_ac, c_tail_ex],
        {"lib:1": [1.0, 0.0, 0.0, 0.0]},
        {"ac-1": [0.2, 0.98, 0.0, 0.0]},
        proxy_sims_by_origin={"lib:1": 0.9},
        top_n=1,
    )
    by_id = {c.ranked.track.id: c for c in reranked}
    assert by_id["ex-tail"].ranked.final_score == 0.6

    # M19: exclude_recording_keys prevents Original Mix alias from becoming its own proxy
    db_path = tmp_path / "rec_key.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        embeddings.save_landmark(conn, cosine_id="alt-orig", artist="Artist", title="Song (Original Mix)")
        embeddings.save_embedding(conn, "landmark", "alt-orig", embeddings.DEFAULT_MODEL_ID, [1.0, 0.0, 0.0, 0.0])
        embeddings.save_landmark(conn, cosine_id="other-lm", artist="Other", title="Track")
        embeddings.save_embedding(conn, "landmark", "other-lm", embeddings.DEFAULT_MODEL_ID, [0.9, 0.43, 0.0, 0.0])
        res = embeddings.nearest_indexed_proxies(
            conn, [1.0, 0.0, 0.0, 0.0], exclude_recording_keys={"artist|song"}, allow_small_pool=True,
        )
        assert [p.cosine_id for p in res.proxies] == ["other-lm"]


def test_make_hop2_reranker_prefers_mert_and_falls_back_to_effnet(tmp_path):
    from cosine_digger.slice_types import Resolution

    db_path = tmp_path / "mert_pref.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        # Library track 1 has BOTH mert (dim=3) and discogs-effnet (dim=4)
        embeddings.save_embedding(conn, "library", "1", "mert", [1.0, 0.0, 0.0])
        embeddings.save_embedding(conn, "library", "1", "discogs-effnet", [1.0, 0.0, 0.0, 0.0])
        # Library track 2 has ONLY discogs-effnet (dim=4)
        embeddings.save_embedding(conn, "library", "2", "discogs-effnet", [0.0, 1.0, 0.0, 0.0])
        # Catalog candidates cached for both models
        embeddings.save_embedding(conn, "catalog", "c-a", "mert", [0.1, 0.99, 0.0])
        embeddings.save_embedding(conn, "catalog", "c-b", "mert", [0.99, 0.1, 0.0])
        embeddings.save_embedding(conn, "catalog", "c-c", "discogs-effnet", [0.0, 0.99, 0.1, 0.0])

    rerank = embeddings.make_hop2_reranker(db_path, allow_live_previews=False)

    def _cand(cid: str, origin: str, score: float) -> MoveCandidate:
        t = Track(id=cid, name=cid, artist=f"Art {cid}", track=cid)
        rt = RankedTrack(track=t, final_score=score, match_count=1, avg_score=score, seed_scores={origin: score})
        return MoveCandidate(ranked=rt, route={"seed_scores": {origin: score}, "nearest_seed": origin})

    res_mert = Resolution(
        origins=[], resolved_tracks=[], seed_to_origin={}, notes=[],
        acoustic_origins={"lib:1": {"library_id": 1, "proxy_sim": None}},
    )
    out_mert, _ = rerank(res_mert, [_cand("c-a", "lib:1", 0.95), _cand("c-b", "lib:1", 0.70)])
    assert out_mert[0].ranked.track.id == "c-b"
    assert out_mert[0].route["hop2_model_id"] == "mert"

    res_eff = Resolution(
        origins=[], resolved_tracks=[], seed_to_origin={}, notes=[],
        acoustic_origins={"lib:2": {"library_id": 2, "proxy_sim": None}},
    )
    out_eff, _ = rerank(res_eff, [_cand("c-c", "lib:2", 0.80)])
    assert out_eff[0].route["hop2_model_id"] == "discogs-effnet"
    assert out_eff[0].route["direct_audio_sim"] > 0.95


def test_fetch_plex_audio_bytes_security_and_limits():
    import httpx

    seen_headers: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(req.headers))
        assert "X-Plex-Token" not in str(req.url)
        if req.url.path == "/library/metadata/22725":
            return httpx.Response(
                200,
                json={"MediaContainer": {"Metadata": [{"Media": [{"Part": [{"key": "/library/parts/99/1/file.aiff"}]}]}]}},
            )
        if req.url.path == "/library/metadata/99999":
            return httpx.Response(
                200,
                json={"MediaContainer": {"Metadata": [{"Media": [{"Part": [{"key": "/library/parts/../secret.aiff"}]}]}]}},
            )
        if req.url.path == "/library/parts/99/1/file.aiff":
            return httpx.Response(200, content=b"A" * 1024)
        if req.url.path == "/library/metadata/88888":
            return httpx.Response(302, headers={"Location": "https://evil.example/steal"})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        # Valid fetch sends token in header only and returns (bytes, ext)
        got = embeddings.fetch_plex_audio_bytes(
            "22725", plex_url="http://plex.local:32400", plex_token="tok-123", client=client
        )
        assert got == (b"A" * 1024, ".aiff")
        assert all(h.get("x-plex-token") == "tok-123" for h in seen_headers)
        # Rejects non-digit rating_key, traversal part_key, redirect, and oversized payload
        assert embeddings.fetch_plex_audio_bytes("../etc", plex_url="http://plex.local:32400", plex_token="tok-123", client=client) is None
        assert embeddings.fetch_plex_audio_bytes("99999", plex_url="http://plex.local:32400", plex_token="tok-123", client=client) is None
        assert embeddings.fetch_plex_audio_bytes("88888", plex_url="http://plex.local:32400", plex_token="tok-123", client=client) is None
        assert embeddings.fetch_plex_audio_bytes(
            "22725", plex_url="http://plex.local:32400", plex_token="tok-123", client=client, max_bytes=512
        ) is None
        assert embeddings.fetch_plex_audio_bytes(
            "22725", plex_url="ftp://plex.local:32400", plex_token="tok-123", client=client
        ) is None
    finally:
        client.close()


def test_on_demand_seed_embedding_local_plex_and_live_hop2_reranker(tmp_path):
    import httpx
    from cosine_digger.slice_types import Resolution

    db_path = tmp_path / "ondemand.db"
    audio_file = tmp_path / "seed.flac"
    audio_file.write_bytes(b"seed-local-audio")

    def plex_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/library/metadata/42":
            return httpx.Response(
                200,
                json={"MediaContainer": {"Metadata": [{"Media": [{"Part": [{"key": "/library/parts/42/1/cut.mp3"}]}]}]}},
            )
        if req.url.path == "/library/parts/42/1/cut.mp3":
            return httpx.Response(200, content=b"plex-audio-bytes")
        return httpx.Response(404)

    enc = FakeAudioEncoder(dim=4)
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        conn.execute(
            "INSERT INTO tracks (id, path, artist, title, source) VALUES (1, ?, 'Art', 'Local', 'file')",
            (str(audio_file),),
        )
        conn.execute(
            "INSERT INTO tracks (id, path, artist, title, source) VALUES (2, 'plex:42', 'Art', 'PlexTrack', 'plex')",
        )
        conn.commit()

        # Local file embedded on demand and cached
        v1 = embeddings.embed_library_track_on_demand(conn, 1, enc)
        assert v1 is not None
        assert embeddings.load_embedding(conn, "library", "1", enc.model_id) is not None

        # Plex track embedded on demand in memory and cached
        plex_http = httpx.Client(transport=httpx.MockTransport(plex_handler))
        try:
            v2 = embeddings.embed_library_track_on_demand(
                conn, 2, enc, plex_url="http://plex.local:32400", plex_token="secret-tok", http_client=plex_http
            )
            assert v2 is not None
            assert embeddings.load_embedding(conn, "library", "2", enc.model_id) is not None
        finally:
            plex_http.close()

    # Doctor & audio_rerank_status report cached counts cleanly without network
    status = embeddings.audio_rerank_status(db_path)
    assert status["embedded_library"] == 2
    from cosine_digger.commands.doctor import run_checks
    from cosine_digger.config import AppConfig

    cfg = AppConfig(home=tmp_path, db_path=db_path)
    checks = run_checks(cfg, offline=True)["checks"]
    assert "audio_rerank" in checks
    assert checks["audio_rerank"]["status"] in ("ok", "off")

    # On-demand hop-2 reranker embeds missing seed + respects cancelled flag
    with closing(storage.connect(db_path)) as conn:
        conn.execute("DELETE FROM track_embeddings")
        conn.commit()
    progress_msgs: list[str] = []
    rerank = embeddings.make_hop2_reranker(
        db_path,
        encoder=enc,
        allow_live_previews=True,
        preview_resolver=lambda a, t: None,
        on_progress=progress_msgs.append,
    )
    t = Track(id="cand-1", name="Cand", artist="A", track="Cand")
    rt = RankedTrack(track=t, final_score=0.9, match_count=1, avg_score=0.9, seed_scores={"lib:1": 0.9})
    cand = MoveCandidate(ranked=rt, route={"seed_scores": {"lib:1": 0.9}, "nearest_seed": "lib:1"})
    res = Resolution(
        origins=[], resolved_tracks=[], seed_to_origin={}, notes=[],
        acoustic_origins={"lib:1": {"library_id": 1, "seed_name": "Art - Local", "proxy_sim": None}},
    )
    rerank(res, [cand])
    assert any("Art - Local" in m for m in progress_msgs)
    with closing(storage.connect(db_path)) as conn:
        assert embeddings.load_embedding(conn, "library", "1", enc.model_id) is not None


def test_astra_remediation_regressions(tmp_path, monkeypatch):
    from unittest.mock import patch
    from cosine_digger import api, config, seeds, taste
    from cosine_digger.commands import doctor, schedule
    from cosine_digger.slice_types import Point
    from cosine_digger.web.slice_jobs import SliceRuntime, _Worker

    # BLOCKER 1: live audio progress callback emits valid phase='near' and code='S-P-AUDIO'
    db_path = tmp_path / "b1.db"
    with closing(storage.connect(db_path)) as conn:
        storage.migrate(conn)
        pts = [Point(kind="track", point_id="s", name="A - B")]
        conn.execute("BEGIN")
        identity = storage.create_step(
            conn, dig_id=storage.create_dig(conn, pts), parent_id=None, origins=pts, move="seed", further=False
        )
        conn.commit()
    rt = SliceRuntime(get_config=None, client_factory=None, redact=lambda x: x, allow_live_audio=lambda: True)
    rt._db_path = db_path
    with (
        patch.object(embeddings, "has_mert_extra", return_value=True),
        patch.object(embeddings, "get_cached_encoder", return_value=FakeAudioEncoder(dim=4)),
    ):
        rerank = rt._acoustic_reranker(worker=_Worker(job_id=identity.job_id))
        # Must not raise ValueError("invalid note phase")
        from cosine_digger.slice_types import Resolution

        cand = MoveCandidate(
            ranked=RankedTrack(
                track=Track(id="c1", name="T", artist="A", track="T"),
                final_score=0.9, match_count=1, avg_score=0.9, seed_scores={"s": 0.9},
            ),
            route={"seed_scores": {"s": 0.9}, "nearest_seed": "s"},
        )
        rerank(Resolution(origins=[], resolved_tracks=[], seed_to_origin={}, notes=[], acoustic_origins={"s": {"library_id": 1}}), [cand])

    # MAJOR 2: permanent recording keys keep exact original folding while initials still match
    assert api._key("Florian T M Zeisig", "85805") == "florian t m zeisig|85805"
    assert api._key("R.E.M.", "Drive") == "r.e.m.|drive"
    assert seeds._artist_matches_strict("Florian TM Zeisig", "Florian T M Zeisig")
    assert not seeds._artist_matches_strict("A x B", "AXB")
    assert not seeds._artist_matches_strict("A x B", "A XB")

    # MAJOR 7: LAIONCLAPEncoder initializes _infer_lock for thread-safe inference
    import inspect
    assert "_infer_lock" in inspect.getsource(embeddings.LAIONCLAPEncoder.__init__)

    # MAJOR 3 & 4: PLEX_URL rejects credentials/query/fragment without echoing; omitted from doctor/helper_env/schedule
    with pytest.raises(ValueError) as exc_info:
        config.load_config({"HOME": str(tmp_path), "PLEX_URL": "http://user:supersecret@plex.local:32400?X-Plex-Token=leak"})
    assert "supersecret" not in str(exc_info.value) and "leak" not in str(exc_info.value)
    cfg = config.load_config({"HOME": str(tmp_path), "PLEX_URL": "http://plex.local:32400", "PLEX_TOKEN": "tok-xyz"})
    assert "plex_url" not in doctor.run_checks(cfg, offline=True)["config"]
    assert "PLEX_URL" not in schedule._service_env(cfg)
    monkeypatch.setenv("PLEX_URL", "http://plex.local:32400")
    assert "PLEX_URL" not in config.helper_env()

    # MAJOR 5 & 6: overlapping incremental_scan preserves existing IDs/verified data + track_ids restricts embedding
    music = tmp_path / "music"
    music.mkdir()
    old_f = music / "Artist - Old.flac"
    new_f = music / "Artist - New.flac"
    old_f.write_bytes(b"old-audio")
    scan_db = tmp_path / "scan.db"
    assert taste.incremental_scan(music, scan_db, read_tags=False) == (1, 1)
    with closing(storage.connect(scan_db)) as conn:
        conn.execute("UPDATE tracks SET cosine_verified = 1, cosine_track_id = 'keep-me' WHERE path = ?", (str(old_f.resolve()),))
        conn.commit()
    new_f.write_bytes(b"new-audio")
    added_ids: list[int] = []
    assert taste.incremental_scan(music, scan_db, read_tags=False, added_ids_out=added_ids) == (1, 2)
    assert len(added_ids) == 1
    with closing(storage.connect(scan_db)) as conn:
        row = conn.execute("SELECT cosine_track_id FROM tracks WHERE path = ?", (str(old_f.resolve()),)).fetchone()
        assert row == ("keep-me",)
        fake_enc = FakeAudioEncoder(dim=4)
        stats = embeddings.scan_library_embeddings(conn, fake_enc, track_ids=added_ids)
        assert stats["embedded"] == 1
        assert embeddings.load_embedding(conn, "library", str(added_ids[0]), fake_enc.model_id) is not None
        old_id = conn.execute("SELECT id FROM tracks WHERE path = ?", (str(old_f.resolve()),)).fetchone()[0]
        assert embeddings.load_embedding(conn, "library", str(old_id), fake_enc.model_id) is None
        # MAJOR 8: retry self-heals empty taste_signals + OSError during tag enrichment doesn't abort scan
        conn.execute("UPDATE tracks SET artist = 'Boards of Canada' WHERE id = ?", (old_id,))
        conn.execute("DELETE FROM taste_signals")
        conn.commit()
    with patch.object(taste, "_enrich_from_id3", side_effect=FileNotFoundError("vanished")):
        vanished = music / "Artist - Vanished.flac"
        vanished.write_bytes(b"gone")
        assert taste.incremental_scan(music, scan_db, read_tags=True) == (0, 2)
    with closing(storage.connect(scan_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM taste_signals").fetchone()[0] > 0


def test_incremental_plex_sync_and_multitoken_library_search(tmp_path):
    import httpx
    from fastapi.testclient import TestClient
    from cosine_digger import config, taste
    from cosine_digger.web.app import create_app

    sections_xml = '<MediaContainer><Directory key="4" type="artist" title="Music"/></MediaContainer>'
    albums_xml = (
        '<MediaContainer totalSize="2">'
        '<Directory ratingKey="100" studio="Quiet Label" year="2026"><Genre tag="Ambient"/></Directory>'
        '<Directory ratingKey="200" studio="Dog Label" year="2026"><Genre tag="Indie"/></Directory>'
        '</MediaContainer>'
    )
    tracks_xml = (
        '<MediaContainer totalSize="2">'
        '<Track ratingKey="32828" parentRatingKey="100" grandparentTitle="Ultrafog" parentTitle="Faces, Forgotten" '
        'title="Iris" index="1" duration="240000" addedAt="1797371968"><Media bitrate="1411"/></Track>'
        '<Track ratingKey="32839" parentRatingKey="200" grandparentTitle="Jemima" parentTitle="Even the Dog Knows" '
        'title="Drag" index="6" duration="185000" addedAt="1797373990"><Media bitrate="320"/></Track>'
        '</MediaContainer>'
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("X-Plex-Token") == "secret-tok"
        if req.url.path == "/library/sections":
            return httpx.Response(200, text=sections_xml)
        if req.url.path == "/library/sections/4/all" and req.url.params.get("type") == "9":
            return httpx.Response(200, text=albums_xml)
        if req.url.path == "/library/sections/4/all" and req.url.params.get("type") == "10":
            return httpx.Response(200, text=tracks_xml)
        return httpx.Response(404)

    db_path = tmp_path / "plex.db"
    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    added_ids: list[int] = []
    added, total = taste.incremental_plex_sync(
        "http://plex.local:32400", "secret-tok", db_path, added_ids_out=added_ids, client=mock_client
    )
    assert (added, total) == (2, 2)
    assert len(added_ids) == 2

    # Idempotent on repeat sync and preserves existing cosine_verified
    with closing(storage.connect(db_path)) as conn:
        conn.execute("UPDATE tracks SET cosine_verified = 1, cosine_track_id = 'cid-1' WHERE path = 'plex:32828'")
        conn.commit()
    assert taste.incremental_plex_sync("http://plex.local:32400", "secret-tok", db_path, client=mock_client) == (0, 2)
    with closing(storage.connect(db_path)) as conn:
        row = conn.execute("SELECT artist, title, album, label, genre, cosine_track_id FROM tracks WHERE path = 'plex:32828'").fetchone()
        assert row == ("Ultrafog", "Iris", "Faces, Forgotten", "Quiet Label", "Ambient", "cid-1")
        assert conn.execute("SELECT COUNT(*) FROM taste_signals").fetchone()[0] > 0

    # Multi-token library search matches both "ultrafog iris" and artist+album "jemima even the dog knows"
    cfg = config.load_config({"HOME": str(tmp_path), "COSINE_DIGGER_DB": str(db_path)})
    app = create_app(cfg, scheduler=False)
    with TestClient(app, base_url="http://127.0.0.1") as web:
        r1 = web.get("/api/search", params={"q": "ultrafog iris", "source": "library"}).json()["items"]
        assert [i["name"] for i in r1] == ["Ultrafog - Iris"]
        assert r1[0]["library_source"] == "plex"

        r2 = web.get("/api/search", params={"q": "jemima even the dog knows", "source": "library"}).json()["items"]
        assert [i["name"] for i in r2] == ["Jemima - Drag"]
        assert r2[0]["library_source"] == "plex"

        r3 = web.get("/api/search", params={"q": "Ultrafog - Iris", "source": "library"}).json()["items"]
        assert [i["name"] for i in r3] == ["Ultrafog - Iris"]


def test_collab_artist_splitting_and_label_pressing_dedup():
    import httpx
    from cosine_digger import seeds
    from cosine_digger.slice_types import Point

    class _FakeCosine:
        def lookup(self, url: str):
            return []

        def search(self, query: str, limit: int = 100):
            q = query.lower()
            if "multicast dynamics" in q:
                return [
                    Track(id="md-1", name="Scape", artist="Multicast Dynamics", track="Scape"),
                    Track(id="md-2", name="Muodossa", artist="Multicast Dynamics", track="Muodossa"),
                ]
            if "above & beyond" in q:
                return [
                    Track(id="ab-1", name="Sun & Moon", artist="Above & Beyond", track="Sun & Moon"),
                ]
            if "older artist" in q or "older track" in q:
                return [
                    Track(id="old-1", name="Older Track", artist="Older Artist", track="Older Track"),
                ]
            return []

    cc = _FakeCosine()
    # 1. Collab falls back to indexed co-artist ("Multicast Dynamics") and emits S-N-SWAP-FILE
    collab_pt = Point(
        point_id="library:4962", kind="track", name="Multicast Dynamics & Sid Hille - Side A",
        artist="Multicast Dynamics & Sid Hille", title="Side A", library_id=4962,
    )
    res = seeds.resolve_move_origins([collab_pt], "seed", client=cc, discogs_client=None)
    assert res.origins[0].resolution == "substituted"
    assert [t.id for t in res.resolved_tracks] == ["md-1", "md-2"]
    assert any(n["code"] == "S-N-SWAP-FILE" and "Multicast Dynamics" in n["message"] for n in res.notes)

    # 2. Exact duo ("Above & Beyond") uses duo directly without splitting
    duo_pt = Point(
        point_id="library:10", kind="track", name="Above & Beyond - Missing Cut",
        artist="Above & Beyond", title="Missing Cut", library_id=10,
    )
    res_duo = seeds.resolve_move_origins([duo_pt], "seed", client=cc, discogs_client=None)
    assert [t.id for t in res_duo.resolved_tracks] == ["ab-1"]

    # 3. Label discography deduplicates multiple pressings of the same (artist, title)
    release_fetches: list[str] = []

    def discogs_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/labels/694039/releases":
            return httpx.Response(200, json={
                "pagination": {"pages": 1},
                "releases": [
                    {"id": 1001, "artist": "New Artist", "title": "2026 Album", "year": 2026},
                    {"id": 1002, "artist": "New Artist", "title": "2026 Album", "year": 2026},
                    {"id": 1003, "artist": "New Artist", "title": "2026 Album", "year": 2026},
                    {"id": 1004, "artist": "New Artist", "title": "2026 Album", "year": 2026},
                    {"id": 1005, "artist": "New Artist", "title": "2026 Album", "year": 2026},
                    {"id": 2001, "artist": "Older Artist", "title": "2022 Album", "year": 2022},
                ],
            })
        if req.url.path.startswith("/releases/"):
            rid = req.url.path.rsplit("/", 1)[-1]
            release_fetches.append(rid)
            if rid == "2001":
                return httpx.Response(200, json={
                    "id": 2001,
                    "artists": [{"name": "Older Artist"}],
                    "tracklist": [{"position": "A1", "title": "Older Track", "type_": "track"}],
                })
            return httpx.Response(200, json={
                "id": int(rid),
                "artists": [{"name": "New Artist"}],
                "tracklist": [{"position": "A1", "title": "Unindexed Cut", "type_": "track"}],
            })
        return httpx.Response(404)

    dg = httpx.Client(transport=httpx.MockTransport(discogs_handler))
    try:
        lbl_pt = Point(point_id="label:694039", kind="label", name="Astral Industries", discogs_id="694039")
        budget = seeds._MoveCosineBudget(limit=25)
        lbl_tracks = seeds._move_discography(lbl_pt, "label", cc, dg, [], budget, max_tracks=3, emit_notes=False)
        assert [t.id for t in lbl_tracks] == ["old-1"]
        # Only 1 pressing of "New Artist - 2026 Album" fetched instead of all 5!
        assert len(release_fetches) == 2
    finally:
        dg.close()


def test_preview_endpoint_and_large_plex_cap(tmp_path, monkeypatch):
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from cosine_digger import config
    from cosine_digger.web.app import create_app

    assert embeddings.MAX_PLEX_AUDIO_BYTES >= 512 * 1024 * 1024

    cfg = config.load_config({"HOME": str(tmp_path), "COSINE_DIGGER_DB": str(tmp_path / "p.db")})
    app = create_app(cfg, scheduler=False)
    with TestClient(app, base_url="http://127.0.0.1") as web:
        assert web.get("/api/settings").json()["audio"]["preview_fallback"] is True
        with patch.object(embeddings, "fetch_preview_url", return_value="https://cdns-preview-a.dzcdn.net/stream/c-123.mp3"):
            r = web.get("/api/preview", params={"artist": "Passengers", "title": "Ito Okashi"})
            assert r.status_code == 200
            assert r.json() == {"preview_url": "https://cdns-preview-a.dzcdn.net/stream/c-123.mp3"}
        # Rejects non-https and untrusted hosts
        with patch.object(embeddings, "fetch_preview_url", return_value="https://evil.example/a.mp3"):
            assert web.get("/api/preview", params={"artist": "Bad", "title": "Host"}).json() == {"preview_url": None}
        with patch.object(embeddings, "fetch_preview_url", return_value="http://cdns-preview-a.dzcdn.net/a.mp3"):
            assert web.get("/api/preview", params={"artist": "Bad", "title": "Scheme"}).json() == {"preview_url": None}

    # In fixture/test mode, preview_fallback is False and /api/preview never calls external resolver
    monkeypatch.setenv("COSINE_DIGGER_TEST_MODE", "1")
    monkeypatch.setenv("COSINE_DIGGER_FIXTURE", "slice-v1")
    app_fix = create_app(cfg, scheduler=False)
    with TestClient(app_fix, base_url="http://127.0.0.1") as web:
        assert web.get("/api/settings").json()["audio"]["preview_fallback"] is False
        with patch.object(embeddings, "fetch_preview_url", side_effect=AssertionError("must not call")):
            assert web.get("/api/preview", params={"artist": "Passengers", "title": "Ito Okashi"}).json() == {"preview_url": None}


def test_cached_similar_client_skips_404_anchors_but_raises_auth_errors():
    from cosine_digger import playlists
    from cosine_digger.client import CosineHTTPError

    class _StubClient:
        def similar(self, track_id: str, limit: int = 100, **filters):
            if track_id == "dead-404":
                raise CosineHTTPError(404, "Not Found", {"error": "TRACK_NOT_FOUND"})
            if track_id == "bad-401":
                raise CosineHTTPError(401, "Unauthorized", {"error": "BAD_KEY"})
            raise AssertionError("unexpected")

    cached = playlists._CachedSimilarClient(_StubClient())
    res = cached.similar("dead-404", limit=50)
    assert res.similar_tracks == []
    assert "dead-404" in cached.missing_ids
    # Cached on repeat call
    assert cached.similar("dead-404", limit=50).similar_tracks == []
    with pytest.raises(CosineHTTPError) as exc:
        cached.similar("bad-401", limit=50)
    assert exc.value.status_code == 401
