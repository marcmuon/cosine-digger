"""The All digs and Keeps read models, plus their served pages.

The fixture is deliberately small and hand-checked: it includes GUI wins over
legacy saves, suppressed legacy saves, a legacy-only save, a legacy pass, and
the same kept track in several steps of one dig. See the names below beside the
expected counts; every is asserted.
"""

import json
from contextlib import closing, contextmanager

import httpx
import pytest
from playwright.sync_api import sync_playwright

from cosine_digger import api, storage
from cosine_digger.web.slice_library import connections_library, digs_library, keeps_library
from tests.slice_browser import launch, route_youtube_stub, served_app


EMPTY = "dig-empty"
ALPHA = "dig-alpha"
BETA = "dig-beta"
GAMMA = "dig-gamma"
QUIET = "dig-quiet"

SEED_POINT = {
    "point_id": "track:seed", "kind": "track", "name": "Seed Artist - Seed Track",
    "track_key": "seed", "artist": "Seed Artist", "title": "Seed Track",
    "cosine_id": "seed-cosine", "video_id": "seed-video", "indexed": True,
}


def key(artist, title):
    return api._key(artist, title)


def _dig(conn, dig_id, name, at):
    conn.execute("INSERT INTO digs(id,name,created_at) VALUES (?,?,?)", (dig_id, name, at))


def _step(conn, step_id, dig_id, number, at, parent_id=None):
    conn.execute(
        """INSERT INTO steps(id,dig_id,number,parent_id,origins,context,move,further,status,note,
               error,started_at,finished_at,picks_done_at,current_job_id,fingerprint,layout_version,island_x,island_y)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (step_id, dig_id, number, parent_id, json.dumps([SEED_POINT]), "{}", "seed", 0, "done", "[]",
         None, at, at, at, f"job-{step_id}", f"fp-{step_id}", 1, 0, 0))
    conn.execute(
        """INSERT INTO slice_jobs(id,kind,step_id,attempt,state,started_at,finished_at,last_seq,progress,result,error)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (f"job-{step_id}", "step", step_id, 1, "done", at, at, 0, "{}", None, None))


def _pick(conn, step_id, rank, artist, title, at, *, state="no_token", year=None, styles=None, video=None,
          labels=None):
    """One pick. Same artist/title has the same canonical key across steps."""
    facts = {"year": year, "styles": styles}
    if labels is not None:
        facts["labels"] = labels
    conn.execute(
        """INSERT INTO step_picks(step_id,rank,track_key,cosine_id,artist,title,video_id,score,batch,
               route,facts,facts_state,radius,angle) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (step_id, rank, key(artist, title), f"cos-{key(artist, title)[:12]}-{step_id}", artist, title,
         video or f"video-{step_id}-{rank}", 0.8, 0, "{}",
         json.dumps(facts) if state == "ready" else None,
         state, 0.3, 0.0))


def _gui(conn, track_key, verdict, step_id, at):
    conn.execute("INSERT INTO judgments(track_key,verdict,step_id,at) VALUES (?,?,?,?)",
                 (track_key, verdict, step_id, at))


def _suppress(conn, track_key, at):
    conn.execute("INSERT INTO judgment_controls(track_key,revision,suppress_legacy,history,at) VALUES (?,?,?,?,?)",
                 (track_key, 1, 1, "[]", at))


def _legacy_session(conn, at):
    conn.execute("INSERT INTO sessions(id,name,seeds,created_at,updated_at) VALUES (?,?,?,?,?)",
                 ("legacy", "Legacy saves", "[]", at, at))


def _legacy(conn, track_id, artist, title, verdict, at, *, video=None, event=None):
    cursor = conn.execute(
        """INSERT INTO session_results(session_id,track_id,artist,track_name,video_id,hop,discovered_at)
           VALUES (?,?,?,?,?,?,?)""",
        ("legacy", track_id, artist, title, video, 0, at))
    conn.execute("INSERT INTO result_events(result_id,event_type,created_at) VALUES (?,?,?)",
                 (cursor.lastrowid, event or ("save" if verdict == "keep" else "pass"), at))


def seed_library(conn, *, hostile=False):
    """Write the fixture the docstring describes and return the track keys."""
    tracks = {
        "shared": key("Shared Artist", "Shared Song"),
        "legacy": key("Legacy Artist", "Legacy Song"),
        "overridden": key("Overridden Artist", "Overridden Song"),
        "suppressed": key("Suppressed Artist", "Suppressed Song"),
        "beta_only": key("BetaOnly Artist", "BetaOnly Song"),
        "quiet": key("Quiet Artist", "Quiet Song"),
        "legacy_pass": key("Legacy Pass Artist", "Legacy Pass Song"),
        "unjudged": key("Unjudged Artist", "Unjudged Song"),
        "deep": key("Deep Artist", "Deep Cut"),
    }
    with conn:
        _dig(conn, EMPTY, "Empty", "2026-01-01T09:00:00+00:00")
        _dig(conn, ALPHA, "Alpha", "2026-01-02T09:00:00+00:00")
        _dig(conn, BETA, "Beta", "2026-01-03T09:00:00+00:00")
        _dig(conn, GAMMA, "Gamma", "2026-01-04T09:00:00+00:00")
        _dig(conn, QUIET, "Quiet", "2026-01-05T09:00:00+00:00")

        _step(conn, "a1", ALPHA, 1, "2026-01-02T09:00:00+00:00")
        _step(conn, "a2", ALPHA, 2, "2026-01-02T09:00:00+00:00", "a1")
        _step(conn, "b1", BETA, 1, "2026-01-03T09:00:00+00:00")
        _step(conn, "b2", BETA, 2, "2026-01-03T09:00:00+00:00", "b1")
        _step(conn, "g1", GAMMA, 1, "2026-01-04T09:00:00+00:00")
        _step(conn, "q1", QUIET, 1, "2026-01-05T09:00:00+00:00")

        _pick(conn, "a1", 1, "Shared Artist", "Shared Song", "2026-01-02T09:00:00+00:00",
              state="ready", year=1999, styles=["Dub", "Ambient"], video="v-shared-a1")
        _pick(conn, "a1", 2, "Legacy Artist", "Legacy Song", "2026-01-02T09:00:00+00:00")
        _pick(conn, "a1", 3, "Overridden Artist", "Overridden Song", "2026-01-02T09:00:00+00:00")
        _pick(conn, "a2", 1, "Shared Artist", "Shared Song", "2026-01-02T09:00:00+00:00", video="v-shared-a2")
        _pick(conn, "a2", 2, "Legacy Pass Artist", "Legacy Pass Song", "2026-01-02T09:00:00+00:00")
        _pick(conn, "a2", 3, "Unjudged Artist", "Unjudged Song", "2026-01-02T09:00:00+00:00")

        _pick(conn, "b1", 1, "Shared Artist", "Shared Song", "2026-01-03T09:00:00+00:00", video="v-shared-b1")
        _pick(conn, "b1", 2, "Suppressed Artist", "Suppressed Song", "2026-01-03T09:00:00+00:00")
        _pick(conn, "b2", 1, "Shared Artist", "Shared Song", "2026-01-03T09:00:00+00:00", video="v-shared-b2")
        _pick(conn, "b2", 2, "BetaOnly Artist", "BetaOnly Song", "2026-01-03T09:00:00+00:00")

        _pick(conn, "g1", 1, "Shared Artist", "Shared Song", "2026-01-04T09:00:00+00:00", video="v-shared-g1")
        _pick(conn, "g1", 2, "BetaOnly Artist", "BetaOnly Song", "2026-01-04T09:00:00+00:00")
        _pick(conn, "g1", 3, "Legacy Artist", "Legacy Song", "2026-01-04T09:00:00+00:00")
        _pick(conn, "q1", 1, "Quiet Artist", "Quiet Song", "2026-01-05T09:00:00+00:00", state="ready",
              year=2010, styles=["Folk"])

        _gui(conn, tracks["shared"], "keep", "a1", "2026-02-01T12:00:00+00:00")
        _gui(conn, tracks["beta_only"], "keep", "b2", "2026-02-02T12:00:00+00:00")
        _gui(conn, tracks["quiet"], "keep", "q1", "2026-02-03T12:00:00+00:00")
        _gui(conn, tracks["overridden"], "pass", "a1", "2026-02-05T12:00:00+00:00")

        _legacy_session(conn, "2026-01-01T08:00:00+00:00")
        _legacy(conn, "legacy-overridden", "Overridden Artist", "Overridden Song", "keep",
                "2026-01-08T09:00:00+00:00", video="v-overridden")
        _legacy(conn, "legacy-suppressed", "Suppressed Artist", "Suppressed Song", "keep",
                "2026-01-09T09:00:00+00:00")
        _legacy(conn, "legacy-deep", "Deep Artist", "Deep Cut", "keep", "2026-01-10T09:00:00+00:00", video="v-deep")
        # A later non-judgment event must not replace the saved row's metadata.
        _legacy(conn, "legacy-deep-followup", "deep artist", "Deep Cut", "keep",
                "2026-01-25T09:00:00+00:00", event="dig_from")
        _legacy(conn, "legacy-save", "Legacy Artist", "Legacy Song", "keep", "2026-01-20T09:00:00+00:00")
        _legacy(conn, "legacy-pass", "Legacy Pass Artist", "Legacy Pass Song", "pass",
                "2026-01-21T09:00:00+00:00")
        _suppress(conn, tracks["suppressed"], "2026-02-06T12:00:00+00:00")

        if hostile:
            # Hostile SQLite text used by the browser tests: no element may be
            # created from any of it. Keep this out of the storage test fixture.
            payload = '<img src=x onerror="window.__pwned=1">'
            _dig(conn, "dig-hostile", f"Hostile {payload}", "2026-01-03T12:00:00+00:00")
            _step(conn, "h1", "dig-hostile", 1, "2026-01-03T12:00:00+00:00")
            _pick(conn, "h1", 1, f"Evil {payload} Artist", f"Title <script>window.__pwned=2</script>",
                  "2026-01-03T12:00:00+00:00", state="ready", year=2024, styles=[payload])
            _gui(conn, key(f"Evil {payload} Artist", "Title <script>window.__pwned=2</script>"),
                 "keep", "h1", "2026-02-04T12:00:00+00:00")
    return tracks


CONN_PAYLOAD = '<img src=x onerror="window.__pwned=7">'
CONN_D1 = "conn-d1"
CONN_D2 = "conn-d2"
CONN_D3 = "conn-d3"
CONN_D4 = "conn-d4"


def seed_connections(conn, *, hostile=False):
    """A connection fixture whose counts are hand-checkable against SQLite.

    A, B and C share D1 and D2. A and B also share D3, so that pair is the
    stronger sub-pair. A appears in two steps of D2, proving a repeat inside
    one dig is still one dig for every cross-dig count. R appears in three
    steps of D1 only: same-dig recurrence, never a second dig. D and E share
    D3 and D4 and a Discogs label. F shares the Techno style and one dig with
    A/B/C, but no style or one-dig overlap may create a relationship.
    """
    suffix = f" {CONN_PAYLOAD}" if hostile else ""
    names = {
        "a": ("Wild Geese", "What Am I?"),
        "b": ("Binary Digit", "Sneaking Out Of The Club"),
        "c": ("GGGG" + suffix, "4Get"),
        "r": ("dj Silver", "9 o'clock" + suffix),
        "d": ("Shared Label One", "Shared Label Song"),
        "e": ("Shared Label Two", "Shared Label Song II"),
        "f": ("Genre Neighbor", "Techno Only"),
    }
    tracks = {role: key(*name) for role, name in names.items()}
    labels = {
        "a": [{"id": "10", "name": "Label A"}],
        "b": [{"id": "11", "name": "Label B"}],
        # Same display name as A, different Discogs id: not the same label.
        "c": [{"id": "12", "name": "Label A"}],
        "r": [{"id": "13", "name": "Solo Label"}],
        # Same Discogs id, different display names: the same label.
        "d": [{"id": "20", "name": "Orbit Records"}],
        "e": [{"id": "20", "name": "Orbit"}],
        "f": [{"id": "21", "name": "Genre Label"}],
    }
    days = ["2026-03-01", "2026-03-02", "2026-03-03", "2026-03-04"]
    with conn:
        _dig(conn, CONN_D1, "First Light", days[0] + "T09:00:00+00:00")
        _dig(conn, CONN_D2, "Second Wind" + suffix, days[1] + "T09:00:00+00:00")
        _dig(conn, CONN_D3, "Third Rail", days[2] + "T09:00:00+00:00")
        _dig(conn, CONN_D4, "Quiet Ledger", days[3] + "T09:00:00+00:00")
        _step(conn, "c1a", CONN_D1, 1, days[0] + "T09:00:00+00:00")
        _step(conn, "c1b", CONN_D1, 2, days[0] + "T09:00:00+00:00", "c1a")
        _step(conn, "c1c", CONN_D1, 3, days[0] + "T09:00:00+00:00", "c1b")
        _step(conn, "c2a", CONN_D2, 1, days[1] + "T09:00:00+00:00")
        _step(conn, "c2b", CONN_D2, 2, days[1] + "T09:00:00+00:00", "c2a")
        _step(conn, "c3a", CONN_D3, 1, days[2] + "T09:00:00+00:00")
        _step(conn, "c4a", CONN_D4, 1, days[3] + "T09:00:00+00:00")

        def picks(step, at, *rows):
            for rank, role in enumerate(rows, 1):
                artist, title = names[role]
                _pick(conn, step, rank, artist, title, at, state="ready", year=2000 + rank,
                      styles=["Techno"], labels=labels[role])

        picks("c1a", days[0] + "T09:00:00+00:00", "r", "a")
        picks("c1b", days[0] + "T09:00:00+00:00", "r", "b")
        picks("c1c", days[0] + "T09:00:00+00:00", "r", "c")
        picks("c2a", days[1] + "T09:00:00+00:00", "a", "b", "c", "f")
        picks("c2b", days[1] + "T09:00:00+00:00", "a")
        picks("c3a", days[2] + "T09:00:00+00:00", "a", "b", "d", "e")
        picks("c4a", days[3] + "T09:00:00+00:00", "d", "e")

        kept = [("a", "c1a"), ("b", "c1b"), ("c", "c1c"), ("r", "c1a"),
                ("d", "c4a"), ("e", "c4a"), ("f", "c2a")]
        for index, (role, step) in enumerate(kept):
            _gui(conn, tracks[role], "keep", step, f"2026-04-01T12:{index:02d}:00+00:00")
    return tracks


def raw_shared_digs(conn, track_keys):
    marks = ",".join("?" for _ in track_keys)
    return {row[0] for row in conn.execute(
        f"""SELECT s.dig_id FROM step_picks p JOIN steps s ON s.id=p.step_id
            WHERE p.track_key IN ({marks}) GROUP BY s.dig_id
            HAVING COUNT(DISTINCT p.track_key)=?""", (*track_keys, len(track_keys)))}


def raw_recurrence(conn, track_key):
    return [(row[0], row[1]) for row in conn.execute(
        """SELECT s.dig_id,COUNT(DISTINCT s.id) FROM step_picks p JOIN steps s ON s.id=p.step_id
           WHERE p.track_key=? GROUP BY s.dig_id HAVING COUNT(DISTINCT s.id)>1
           ORDER BY s.dig_id""", (track_key,))]


@pytest.fixture
def db(tmp_path):
    with closing(storage.connect(tmp_path / "library.db")) as conn:
        storage.migrate(conn)
        yield conn


def test_digs_and_keeps_count_current_effective_state(db):
    seed_library(db)
    digs = digs_library(db)["digs"]
    assert [dig["id"] for dig in digs] == [QUIET, GAMMA, BETA, ALPHA, EMPTY]
    by_id = {dig["id"]: dig for dig in digs}
    expected = {
        ALPHA: (2, "a1", "a2", 2, 1, 2),
        BETA: (2, "b1", "b2", 2, 1, 2),
        GAMMA: (1, "g1", "g1", 1, 0, 3),
        QUIET: (1, "q1", "q1", 1, 1, 1),
        EMPTY: (0, None, None, None, 0, 0),
    }
    for dig_id, (steps, root_id, last_id, last_number, kept_here, seen) in expected.items():
        dig = by_id[dig_id]
        assert (dig["step_count"], dig["root_step_id"], dig["last_step_id"], dig["last_step_number"],
                dig["kept_here_count"], dig["keeps_seen_count"]) == (steps, root_id, last_id, last_number, kept_here, seen)

    # get_dig and list_digs keep the old kept_count name as "seen"; the two new
    # fields are visible there too, not only in /api/library/digs.
    alpha = storage.get_dig(db, ALPHA)
    assert (alpha["kept_count"], alpha["kept_here_count"], alpha["keeps_seen_count"]) == (2, 1, 2)
    listed = {dig["id"]: dig for dig in storage.list_digs(db, limit=20)}
    assert (listed[GAMMA]["kept_count"], listed[GAMMA]["kept_here_count"],
            listed[GAMMA]["keeps_seen_count"]) == (3, 0, 3)

    keeps = keeps_library(db)["keeps"]
    assert [keep["title"] for keep in keeps] == [
        "Quiet Song", "BetaOnly Song", "Shared Song", "Legacy Song", "Deep Cut"]
    by_title = {keep["title"]: keep for keep in keeps}
    assert not {"Overridden Song", "Suppressed Song", "Legacy Pass Song", "Unjudged Song"} & set(by_title)

    shared = by_title["Shared Song"]
    assert shared["artist"] == "Shared Artist"
    assert shared["seen_dig_count"] == 3, "three digs, not five step occurrences"
    assert shared["step_recurrence"] == [
        {"dig_id": ALPHA, "dig_name": "Alpha", "steps": 2},
        {"dig_id": BETA, "dig_name": "Beta", "steps": 2},
    ], "two steps in a dig is recurrence inside that dig, not a second dig"
    assert shared["kept_in"] == {"source": "gui", "dig_id": ALPHA, "dig_name": "Alpha",
                                 "step_id": "a1", "step_number": 1, "at": "2026-02-01T12:00:00+00:00"}
    # Facts prefer an earlier ready occurrence while ids use the latest occurrence.
    assert (shared["year"], shared["styles"], shared["video_id"]) == (1999, ["Dub", "Ambient"], "v-shared-g1")
    assert shared["point"]["point_id"] == f"track:{key('Shared Artist', 'Shared Song')}"
    assert shared["point"]["name"] == "Shared Artist - Shared Song"
    assert shared["point"]["indexed"] is True and shared["point"]["cosine_id"] == shared["cosine_id"]

    beta_only = by_title["BetaOnly Song"]
    assert beta_only["seen_dig_count"] == 2 and beta_only["step_recurrence"] == []
    assert beta_only["kept_in"]["dig_name"] == "Beta" and beta_only["kept_in"]["step_number"] == 2
    quiet = by_title["Quiet Song"]
    assert quiet["seen_dig_count"] == 1 and quiet["step_recurrence"] == []
    assert quiet["kept_in"]["dig_name"] == "Quiet" and quiet["kept_in"]["step_number"] == 1
    assert (quiet["year"], quiet["styles"]) == (2010, ["Folk"])

    legacy = by_title["Legacy Song"]
    assert legacy["kept_in"] == {"source": "legacy", "at": "2026-01-20T09:00:00+00:00"}
    assert legacy["seen_dig_count"] == 2 and legacy["step_recurrence"] == []
    assert legacy["point"]["indexed"] is True

    deep = by_title["Deep Cut"]
    assert deep["kept_in"] == {"source": "legacy", "at": "2026-01-10T09:00:00+00:00"}
    assert deep["seen_dig_count"] == 0 and deep["step_recurrence"] == []
    assert (deep["artist"], deep["title"], deep["cosine_id"], deep["video_id"]) == (
        "Deep Artist", "Deep Cut", None, "v-deep")
    assert deep["point"] == {"point_id": f"track:{key('Deep Artist', 'Deep Cut')}", "kind": "track",
                             "name": "Deep Artist - Deep Cut", "track_key": key("Deep Artist", "Deep Cut"),
                             "artist": "Deep Artist", "title": "Deep Cut", "cosine_id": None,
                             "video_id": "v-deep", "indexed": None}

    # Counts are projections of current state: flip the GUI keep to a pass and
    # both the dig counts and the shelf change without any historical tally.
    with db:
        db.execute("UPDATE judgments SET verdict='pass' WHERE track_key=?", (key("Shared Artist", "Shared Song"),))
    assert {dig["id"]: (dig["kept_here_count"], dig["keeps_seen_count"])
            for dig in digs_library(db)["digs"]} == {
        QUIET: (1, 1), GAMMA: (0, 2), BETA: (1, 1), ALPHA: (0, 1), EMPTY: (0, 0)}
    assert [keep["title"] for keep in keeps_library(db)["keeps"]] == [
        "Quiet Song", "BetaOnly Song", "Legacy Song", "Deep Cut"]


def test_connections_count_distinct_digs_stronger_pairs_recurrence_and_labels(db):
    tracks = seed_connections(db)
    connections = connections_library(db)["connections"]
    clusters = connections["clusters"]
    assert [set(cluster["track_keys"]) for cluster in clusters] == [
        {tracks["a"], tracks["b"], tracks["c"]}, {tracks["d"], tracks["e"]}]
    abc, de = clusters

    # Three keeps together in two distinct digs. A's extra step in D2 is still
    # the same dig for every cross-dig count.
    assert abc["dig_count"] == 2
    assert [dig["dig_id"] for dig in abc["digs"]] == [CONN_D2, CONN_D1]
    assert [dig["step_id"] for dig in abc["digs"]] == ["c2a", "c1a"]
    assert raw_shared_digs(db, abc["track_keys"]) == {CONN_D1, CONN_D2}
    assert db.execute(
        """SELECT COUNT(DISTINCT s.id),COUNT(DISTINCT s.dig_id) FROM step_picks p
           JOIN steps s ON s.id=p.step_id WHERE p.track_key=?""",
        (tracks["a"],)).fetchone() == (4, 3), "A: four steps across three digs, never four digs"
    # The stronger sub-pair is true: A and B share D1, D2 and D3.
    assert raw_shared_digs(db, [tracks["a"], tracks["b"]]) == {CONN_D1, CONN_D2, CONN_D3}
    assert len(abc["stronger_pairs"]) == 1
    stronger = abc["stronger_pairs"][0]
    assert set(stronger["track_keys"]) == {tracks["a"], tracks["b"]}
    assert stronger["dig_count"] == 3
    assert [dig["dig_id"] for dig in stronger["digs"]] == [CONN_D3, CONN_D2, CONN_D1]
    assert [dig["step_id"] for dig in stronger["digs"]] == ["c3a", "c2a", "c1a"]
    # Their Discogs labels differ; style data (Techno for every keep) is not used.
    assert abc["label_status"] == "none" and abc["shared_labels"] == []
    assert tracks["f"] not in abc["track_keys"]

    # D and E share two digs and a label; no other pair runs deeper than them.
    assert de["dig_count"] == 2
    assert [dig["dig_id"] for dig in de["digs"]] == [CONN_D4, CONN_D3]
    assert [dig["step_id"] for dig in de["digs"]] == ["c4a", "c3a"]
    assert raw_shared_digs(db, de["track_keys"]) == {CONN_D3, CONN_D4}
    assert de["stronger_pairs"] == []
    assert de["label_status"] == "shared" and de["shared_labels"] == ["Orbit Records"]

    # A newer Discogs record can omit labels (the parser stores that as []).
    # Connections keeps the latest usable label evidence instead of erasing it.
    with db:
        row = db.execute("SELECT facts FROM step_picks WHERE step_id='c4a' AND track_key=?",
                         (tracks["d"],)).fetchone()
        facts = json.loads(row[0])
        facts["labels"] = []
        db.execute("UPDATE step_picks SET facts=? WHERE step_id='c4a' AND track_key=?",
                   (json.dumps(facts), tracks["d"]))
    fallback = next(cluster for cluster in connections_library(db)["connections"]["clusters"]
                    if set(cluster["track_keys"]) == {tracks["d"], tracks["e"]})
    assert fallback["label_status"] == "shared"
    assert fallback["shared_labels"] == ["Orbit Records"]

    # No usable label evidence at all is unknown, never a false "none".
    with db:
        for step in ("c3a", "c4a"):
            for role in ("d", "e"):
                row = db.execute("SELECT facts FROM step_picks WHERE step_id=? AND track_key=?",
                                 (step, tracks[role])).fetchone()
                facts = json.loads(row[0])
                facts["labels"] = []
                db.execute("UPDATE step_picks SET facts=? WHERE step_id=? AND track_key=?",
                           (json.dumps(facts), step, tracks[role]))
    unknown = next(cluster for cluster in connections_library(db)["connections"]["clusters"]
                   if set(cluster["track_keys"]) == {tracks["d"], tracks["e"]})
    assert unknown["label_status"] == "unknown" and unknown["shared_labels"] == []

    # Genre tags never create a relationship; one shared dig never does either.
    assert tracks["f"] not in {key for cluster in clusters for key in cluster["track_keys"]}
    assert db.execute("SELECT facts FROM step_picks WHERE track_key=? LIMIT 1",
                      (tracks["f"],)).fetchone()[0].count("Techno") == 1

    # Same-dig recurrence is separate and adds no dig to any cross-dig count.
    assert raw_recurrence(db, tracks["r"]) == [(CONN_D1, 3)]
    assert raw_recurrence(db, tracks["a"]) == [(CONN_D2, 2)]
    recurrences = connections["recurrences"]
    assert [(item["track_key"], item["dig_id"], item["steps"], item["step_id"], item["dig_name"])
            for item in recurrences] == [
        (tracks["r"], CONN_D1, 3, "c1a", "First Light"),
        (tracks["a"], CONN_D2, 2, "c2a", "Second Wind"),
    ]
    assert recurrences[0]["labels"] == ["Solo Label"] and recurrences[0]["labels_known"] is True
    assert connections["clusters"][0]["keeps"][0]["point"]["point_id"].startswith("track:")

    # A current-state change refreshes the whole read model: without C, A and
    # B become their own three-dig cluster; without R, the recurrence is gone.
    with db:
        db.execute("UPDATE judgments SET verdict='pass' WHERE track_key=?", (tracks["c"],))
    changed = connections_library(db)["connections"]
    assert [set(cluster["track_keys"]) for cluster in changed["clusters"]] == [
        {tracks["a"], tracks["b"]}, {tracks["d"], tracks["e"]}]
    ab = changed["clusters"][0]
    assert ab["dig_count"] == 3 and ab["stronger_pairs"] == []
    assert [dig["dig_id"] for dig in ab["digs"]] == [CONN_D3, CONN_D2, CONN_D1]
    with db:
        db.execute("UPDATE judgments SET verdict='pass' WHERE track_key=?", (tracks["r"],))
    assert [item["track_key"] for item in
            connections_library(db)["connections"]["recurrences"]] == [tracks["a"]]


def test_connections_seed_fixture_unknown_labels_and_repeated_steps(db):
    tracks = seed_library(db)
    connections = connections_library(db)["connections"]
    by_group = {frozenset(cluster["track_keys"]): cluster for cluster in connections["clusters"]}
    assert set(by_group) == {
        frozenset((tracks["shared"], tracks["beta_only"])),
        frozenset((tracks["shared"], tracks["legacy"])),
    }
    for cluster in by_group.values():
        assert cluster["dig_count"] == 2
        assert cluster["stronger_pairs"] == []
        assert cluster["label_status"] == "unknown" and cluster["shared_labels"] == []
    assert [dig["dig_id"] for dig in by_group[frozenset((tracks["shared"], tracks["beta_only"]))]["digs"]] == [
        GAMMA, BETA]
    assert [dig["dig_id"] for dig in by_group[frozenset((tracks["shared"], tracks["legacy"]))]["digs"]] == [
        GAMMA, ALPHA]
    # Shared Song sits in four steps across three digs, but appears in just two
    # shared dig records with each of its partners.
    assert raw_shared_digs(db, [tracks["shared"], tracks["beta_only"]]) == {BETA, GAMMA}
    assert raw_shared_digs(db, [tracks["shared"], tracks["legacy"]]) == {ALPHA, GAMMA}
    assert [(item["track_key"], item["dig_id"], item["steps"]) for item in connections["recurrences"]] == [
        (tracks["shared"], ALPHA, 2), (tracks["shared"], BETA, 2)]


def test_keeps_metadata_latest_and_ready_fallback_follow_step_time(db):
    with db:
        _dig(db, ALPHA, "Alpha", "2026-01-01T09:00:00+00:00")
        _dig(db, BETA, "Beta", "2026-01-02T09:00:00+00:00")
        # A's later steps happened after B's step even though A is the older dig.
        _step(db, "a1", ALPHA, 1, "2026-01-03T09:00:00+00:00")
        _step(db, "a2", ALPHA, 2, "2026-01-04T09:00:00+00:00", "a1")
        _step(db, "b1", BETA, 1, "2026-01-02T10:00:00+00:00")
        _pick(db, "a1", 1, "Same Artist", "Same Song", "2026-01-03T09:00:00+00:00",
              state="ready", year=2025, styles=["New Sound"], video="video-a1")
        _pick(db, "a2", 1, "Same Artist", "Same Song", "2026-01-04T09:00:00+00:00",
              state="loading", video="video-a2")
        _pick(db, "b1", 1, "Same Artist", "Same Song", "2026-01-02T10:00:00+00:00",
              state="ready", year=1994, styles=["Old Sound"], video="video-b1")
        key_x = key("Same Artist", "Same Song")
        _gui(db, key_x, "keep", "a2", "2026-02-01T12:00:00+00:00")
        cos_a2 = db.execute("SELECT cosine_id FROM step_picks WHERE step_id='a2'").fetchone()[0]

    keep = keeps_library(db)["keeps"][0]
    assert keep["track_key"] == key_x and keep["kept_in"]["step_id"] == "a2"
    # Recording identity comes from the step-time-latest occurrence...
    assert (keep["video_id"], keep["cosine_id"]) == ("video-a2", cos_a2)
    assert (keep["point"]["video_id"], keep["point"]["cosine_id"]) == ("video-a2", cos_a2)
    # ...while year/styles fall back to the latest ready facts in that same order.
    assert (keep["year"], keep["styles"]) == (2025, ["New Sound"])


def test_keeps_ignores_malformed_styles_in_stored_facts(db):
    seed_library(db)
    with db:
        db.execute("UPDATE step_picks SET facts=? WHERE step_id='a1' AND rank=1",
                   (json.dumps({"year": 1999, "styles": 7}),))
    shared = next(keep for keep in keeps_library(db)["keeps"] if keep["title"] == "Shared Song")
    assert (shared["year"], shared["styles"]) == (1999, [])


def test_library_endpoints_empty_then_populated(tmp_path, monkeypatch):
    with served_app(tmp_path, monkeypatch) as server:
        with httpx.Client(base_url=server.url, trust_env=False) as client:
            empty_digs = client.get("/api/library/digs")
            empty_keeps = client.get("/api/library/keeps")
            empty_connections = client.get("/api/library/connections")
            assert (empty_digs.status_code, empty_digs.json()) == (200, {"digs": []})
            assert (empty_keeps.status_code, empty_keeps.json()) == (200, {"keeps": []})
            assert (empty_connections.status_code, empty_connections.json()) == (
                200, {"connections": {"clusters": [], "recurrences": []}})

            with closing(storage.connect(server.cfg.db_path)) as conn:
                seed_library(conn)
            digs = client.get("/api/library/digs").json()
            keeps = client.get("/api/library/keeps").json()
            connections = client.get("/api/library/connections").json()["connections"]
            assert [dig["id"] for dig in digs["digs"]] == [QUIET, GAMMA, BETA, ALPHA, EMPTY]
            assert len(keeps["keeps"]) == 5
            assert len(connections["clusters"]) == 2
            assert len(connections["recurrences"]) == 2
            assert {frozenset(cluster["track_keys"]) for cluster in connections["clusters"]} == {
                frozenset((key("Shared Artist", "Shared Song"), key("BetaOnly Artist", "BetaOnly Song"))),
                frozenset((key("Shared Artist", "Shared Song"), key("Legacy Artist", "Legacy Song"))),
            }
            gamma = next(dig for dig in digs["digs"] if dig["id"] == GAMMA)
            assert (gamma["kept_here_count"], gamma["keeps_seen_count"]) == (0, 3)


@contextmanager
def library_page(server, path, *, init_script=None):
    with sync_playwright() as playwright:
        browser = launch(playwright)
        context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
        if init_script:
            context.add_init_script(init_script)
        errors, external = [], []
        def local_only(route):
            if route.request.url.startswith(server.url + "/"):
                route.continue_()
            else:
                external.append(route.request.url)
                route.abort()
        context.route("**/*", local_only)
        page = context.new_page()
        route_youtube_stub(page)
        page.set_default_timeout(15000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(server.url + "/" + path)
        page.wait_for_selector('#device[data-shell-state="ready"]')
        try:
            yield page, errors, external
        finally:
            context.close()
            browser.close()


def saved_session_script(player):
    """Seed the sessionStorage player save a reload would have written."""
    return "sessionStorage.setItem('slice:v1:session', " + json.dumps(json.dumps({"player": player})) + ");"


def test_empty_library_pages_and_navigation(tmp_path, monkeypatch):
    with served_app(tmp_path, monkeypatch) as server, library_page(server, "#digs") as (page, errors, external):
        empty = page.locator("#digs-region .library-empty")
        empty.wait_for()
        assert empty.locator("h3").text_content() == "No digs yet."
        assert page.locator("#digs-count").text_content() == "0"
        assert page.locator("#mode-digs").get_attribute("aria-current") == "page"
        assert page.locator("#digs-region #digs-search").is_visible()

        # "/" is the search shortcut on a library page; it must not start a dig.
        page.keyboard.press("/")
        assert page.evaluate("document.activeElement.id") == "digs-search"

        page.locator("#mode-keeps").click()
        keeps_empty = page.locator("#keeps-region .library-empty")
        keeps_empty.wait_for()
        assert page.locator("#keeps-count").text_content() == "0"
        assert page.locator("#mode-keeps").get_attribute("aria-current") == "page"
        assert keeps_empty.locator("h3").text_content() == "Nothing kept yet."
        assert keeps_empty.locator("p").first.text_content() == (
            "Press K on a track you want to hear more like, then come back. "
            "You can also dig from any single track on a step.")
        assert page.locator("#keeps-region .keep-card").count() == 0
        assert page.locator("#keeps-region .keeps-grid").count() == 0
        assert page.locator("#keeps-region a[href$='#digs']").count() == 1
        assert page.locator("#keeps-region a[href$='#/dig/new']").count() == 1

        page.locator("#mode-digs").click()
        assert page.locator("#digs-region .library-empty h3").text_content() == "No digs yet."
        assert page.url.endswith("#digs")
        assert errors == [] and external == []


def test_all_digs_page_search_sort_escaping_and_continue(tmp_path, monkeypatch):
    with served_app(tmp_path, monkeypatch) as server, library_page(server, "#digs") as (page, errors, external):
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn, hostile=True)
        # A reload after seeding is a fresh hydration path, not a mocked state.
        page.reload()
        page.wait_for_selector('#device[data-shell-state="ready"]')
        page.locator("#digs-region .digs-list").wait_for()

        assert page.locator("#digs-heading").text_content() == "All digs"
        assert page.locator("#digs-count").text_content() == "6"
        assert page.locator("#digs-region .digs-list__head > span").all_text_contents()[:5] == [
            "Dig", "Started", "Steps", "Kept here", "Keeps seen"]
        assert page.locator("#digs-region .digs-row").count() == 6
        assert page.evaluate("window.__pwned") is None
        assert page.locator("#digs-list img").count() == 0
        hostile_name = page.locator("#digs-list .digs-name").filter(has_text="Hostile").text_content()
        assert '<img src=x onerror="window.__pwned=1">' in hostile_name

        # Distinct current-state counts from the same SQLite rows the API serves.
        gamma = page.locator('#digs-list .digs-row[data-dig-id="dig-gamma"]')
        assert gamma.locator(".digs-meta").all_text_contents()[1:] == ["1", "0", "3"]
        alpha = page.locator('#digs-list .digs-row[data-dig-id="dig-alpha"]')
        assert alpha.locator(".digs-meta").all_text_contents()[1:] == ["2", "1", "2"]
        legend = page.locator("#digs-legend").text_content()
        assert "Legacy saves count as seen, not kept here." in legend

        cont = page.locator("#digs-region .continue-card")
        assert cont.get_attribute("data-continue-id") == QUIET, "newest dig with a step, not the newest Empty"
        assert cont.get_attribute("href").endswith("/#/dig/dig-quiet/step/q1?view=list")
        assert cont.locator(".continue-card__name").text_content() == "Quiet"
        assert cont.locator(".continue-card__meta").text_content() == (
            "1 step · 1 kept here · 1 keep seen · step 1")

        search = page.locator("#digs-search")
        search.fill("alpha")
        assert page.locator("#digs-list .digs-row").count() == 1
        assert page.locator("#digs-list .digs-name").text_content() == "Alpha"
        assert page.locator("#digs-region .continue-card").count() == 0
        search.fill("zzzz")
        assert page.locator("#digs-region .library-empty h3").text_content() == "No digs match “zzzz”."
        page.get_by_role("button", name="Clear search").click()
        assert search.input_value() == "" and page.locator("#digs-list .digs-row").count() == 6
        search.fill('<img src=x onerror="window.__pwned=3">')
        assert page.locator("#digs-region .library-empty img").count() == 0
        assert page.evaluate("window.__pwned") is None
        page.get_by_role("button", name="Clear search").click()

        sort = page.locator("#digs-sort")
        sort.select_option("oldest")
        assert page.locator("#digs-list .digs-name").first.text_content() == "Empty"
        sort.select_option("steps")
        assert page.locator("#digs-list .digs-name").all_text_contents()[:2] == ["Beta", "Alpha"]
        sort.select_option("seen")
        assert page.locator("#digs-list .digs-name").all_text_contents()[:4] == ["Gamma", "Beta", "Alpha", "Quiet"]
        sort.select_option("newest")
        assert page.locator("#digs-list .digs-name").first.text_content() == "Quiet"

        cont.click()
        page.wait_for_function("location.hash.includes('/dig/dig-quiet/step/q1')")
        page.locator("#step-region .steplist-row").first.wait_for()
        assert page.locator("#trail-region .trail-name").text_content() == "Quiet"
        assert errors == [] and external == []


def test_keeps_page_cards_signals_origin_search_sort_and_seed_cta(tmp_path, monkeypatch):
    with served_app(tmp_path, monkeypatch) as server, library_page(server, "#keeps") as (page, errors, external):
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn, hostile=True)
        page.reload()
        page.wait_for_selector('#device[data-shell-state="ready"]')
        page.locator("#keeps-region .keeps-grid").wait_for()

        assert page.locator("#keeps-heading").text_content() == "Keeps"
        assert page.locator("#keeps-count").text_content() == "6"
        assert page.locator("#keeps-region .keeps-lede").text_content() == (
            "More like this, in later digs and both feeds.")
        meaning = page.locator("#keeps-region .keeps-meaning")
        assert " ".join(meaning.inner_text().split()) == (
            "★ Keeping means “look for more like this.” It steers future picks and feeds Digger Daily and "
            "Weekly. Passing asks Digger to leave that track out.")
        assert meaning.get_attribute("role") == "note"
        assert page.locator("#keeps-region .keep-card").count() == 6
        assert page.locator("#keeps-body").evaluate(
            "el => el.childNodes.length === 1 && el.firstElementChild.id === 'keeps-grid'") is True
        assert page.evaluate("window.__pwned") is None
        assert page.locator("#keeps-grid img").count() == 0
        assert page.locator("#keeps-grid").text_content().find('<img src=x onerror="window.__pwned=1">') >= 0

        def card(title):
            return page.locator("#keeps-grid .keep-card").filter(has=page.locator(".keep-card__title", has_text=title))

        shared = card("Shared Song")
        assert shared.count() == 1 and shared.locator(".keep-card__artist").text_content() == "Shared Artist"
        assert shared.locator(".keep-card__year").text_content() == "1999"
        assert shared.locator(".keep-card__tag").all_text_contents() == ["Dub", "Ambient"]
        assert shared.locator(".keep-card__origin--link").text_content() == "Kept in Alpha · step 1"
        assert shared.locator(".keep-card__origin--link").get_attribute("href").endswith(
            "/#/dig/dig-alpha/step/a1?view=list")
        assert shared.locator(".keep-card__signal").all_text_contents() == [
            "SEEN IN 3 DIGS", "2 STEPS IN Alpha", "2 STEPS IN Beta"]
        assert shared.locator(".keep-card__footer .keep-card__signal").count() == 3
        assert shared.locator(".keep-card__footer .keep-card__dig").count() == 1
        assert shared.locator(".keep-card__dig").text_content() == "Dig from this keep →"

        beta_only = card("BetaOnly Song")
        assert beta_only.locator(".keep-card__signal").all_text_contents() == ["SEEN IN 2 DIGS"]
        assert beta_only.locator(".keep-card__origin").text_content() == "Kept in Beta · step 2"
        quiet = card("Quiet Song")
        assert quiet.locator(".keep-card__signal").count() == 0
        assert quiet.locator(".keep-card__footer .keep-card__dig").count() == 1
        assert quiet.locator(".keep-card__origin").text_content() == "Kept in Quiet · step 1"
        action_gap = quiet.locator(".keep-card__footer").evaluate(
            "el => el.getBoundingClientRect().right - el.querySelector('.keep-card__dig').getBoundingClientRect().right")
        assert 0 <= action_gap < 1, "a card with no signals must still align its action to the footer's right edge"
        legacy = card("Legacy Song")
        assert legacy.locator(".keep-card__origin--legacy").text_content() == "Kept previously"
        assert legacy.locator(".keep-card__origin--link").count() == 0
        assert legacy.locator(".keep-card__signal").all_text_contents() == ["SEEN IN 2 DIGS"]
        deep = card("Deep Cut")
        assert deep.locator(".keep-card__origin--legacy").text_content() == "Kept previously"
        assert deep.locator(".keep-card__signal").count() == 0

        search = page.locator("#keeps-search")
        search.fill("ambient")
        assert page.locator("#keeps-grid .keep-card").count() == 1
        assert page.locator("#keeps-filter-count").count() == 1
        assert page.locator("#keeps-filter-count").text_content() == "1 of 6 keeps match “ambient”."
        search.fill("no such keep")
        assert page.locator("#keeps-region .library-empty h3").text_content() == "No keeps match “no such keep”."
        page.get_by_role("button", name="Clear search").click()
        assert search.input_value() == "" and page.locator("#keeps-grid .keep-card").count() == 6

        sort = page.locator("#keeps-sort")
        sort.select_option("oldest")
        assert page.locator("#keeps-grid .keep-card__title").first.text_content() == "Deep Cut"
        sort.select_option("seen")
        assert page.locator("#keeps-grid .keep-card__title").first.text_content() == "Shared Song"
        sort.select_option("artist")
        assert page.locator("#keeps-grid .keep-card__title").first.text_content() == "BetaOnly Song"
        sort.select_option("newest")
        assert page.locator("#keeps-grid .keep-card__title").first.text_content() == (
            'Title <script>window.__pwned=2</script>')

        shared.locator(".keep-card__dig").click()
        page.wait_for_function("location.hash.endsWith('#/dig/new')")
        page.locator("#new-dig-region .seedbox-chip").wait_for()
        assert page.locator("#new-dig-region .seedbox-chip").count() == 1
        assert page.locator("#new-dig-region .seedbox-chip-name").text_content() == "Shared Artist - Shared Song"
        assert errors == [] and external == []


def test_trail_all_digs_keep_toast_and_help_copy(tmp_path, monkeypatch):
    with served_app(tmp_path, monkeypatch) as server, library_page(
            server, "#/dig/dig-alpha/step/a2?view=list") as (page, errors, external):
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn)
        # The first boot saw the empty database, so its unknown-dig fallback
        # moved to Start a dig (and left a notice toast). Navigate after seeding
        # and reload once so the page is hydrated fresh against the seeded DB.
        page.goto(server.url + "/#/dig/dig-alpha/step/a2?view=list")
        page.reload()
        page.wait_for_selector('#device[data-shell-state="ready"]')
        page.locator("#step-region .steplist-row").first.wait_for()

        trail_link = page.locator("#trail-region .trail-all-digs")
        assert trail_link.count() == 1 and trail_link.text_content() == "All digs"
        assert trail_link.get_attribute("href").endswith("#digs")
        assert page.locator("#trail-region button[data-action='switch']").count() == 0
        assert page.locator("#trail-switcher").count() == 0
        assert page.locator("#trail-region .trail-meta").text_content() == (
            "2 steps · 1 kept here · 2 keeps seen")

        # The old switcher is gone; the ordinary hash link goes to All digs.
        trail_link.click()
        page.locator("#digs-region .digs-list").wait_for()
        assert page.url.endswith("#digs")
        page.go_back()
        page.locator("#step-region .steplist-row").first.wait_for()

        page.locator("#mode-keeps").click()
        page.locator("#keeps-region .keeps-grid").wait_for()
        page.locator("#keeps-search").fill("ambient")
        assert page.locator("#keeps-grid .keep-card").count() == 1
        page.go_back()
        page.locator("#step-region .steplist-row").first.wait_for()

        unjudged = page.locator("#step-region .steplist-row").filter(has_text="Unjudged Song")
        unjudged.click()
        assert page.locator("#inspector-title").text_content() == "Unjudged Artist - Unjudged Song"
        assert page.locator("#inspector-region .inspector-keep-help").text_content() == (
            "More like this, in later digs and both feeds.")
        keep_button = page.locator("#inspector-region [data-action='keep']")
        assert keep_button.get_attribute("title") == "More like this, in later digs and both feeds. Keep it (K)."

        page.locator("#keys-toggle").click()
        page.locator("#keys-sheet").wait_for()
        assert "More like this, in later digs and both feeds." in page.locator("#keys-sheet").text_content()
        page.locator("#keys-close").click()

        keep_button.click()
        toast = page.locator("#toast-region .toast")
        toast.wait_for()
        message = toast.locator(".toast__msg").text_content()
        assert "Digger will look for more like this in later digs and both feeds." in message
        link = toast.locator(".toast__link")
        assert link.text_content() == "See all keeps →"
        assert link.get_attribute("href").endswith("#keeps")
        link.click()

        page.locator("#keeps-region .keeps-grid").wait_for()
        assert page.locator("#keeps-count").text_content() == "6"
        assert page.locator("#keeps-search").input_value() == ""
        assert page.locator("#keeps-filter-count").count() == 0
        assert page.locator("#page-toasts .toast__link").is_hidden()
        new_card = page.locator("#keeps-grid .keep-card").filter(has_text="Unjudged Song")
        assert new_card.count() == 1
        assert new_card.locator(".keep-card__origin").text_content() == "Kept in Alpha · step 2"

        page.locator("#page-toasts .toast-undo").click()
        page.wait_for_function("document.querySelector('#keeps-count').textContent.trim() === '5'")
        assert page.locator("#keeps-grid .keep-card").filter(has_text="Unjudged Song").count() == 0
        assert errors == [] and external == []


def test_seedbox_recent_count_uses_server_count_while_a_dig_is_partially_loaded(tmp_path, monkeypatch):
    player = {"queue": {"stepId": "a2", "startRank": 1}, "current": {"pickId": "a2:1"},
              "position": 0, "refusedByVideo": {}}
    with served_app(tmp_path, monkeypatch) as server:
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn)
        with library_page(server, "#/dig/new", init_script=saved_session_script(player)) as (
                page, errors, external):
            # The saved queue loaded only Alpha's second step. The player shows
            # it, so this is the partial-load state, not a full Alpha snapshot.
            assert "Shared Artist - Shared Song" in page.locator("#lcd-title").text_content()
            alpha = page.locator("#new-dig-region .seedbox-recent-link").filter(has_text="Alpha")
            alpha.wait_for()
            assert alpha.locator(".seedbox-aside").text_content().endswith("2 steps · 1 kept here")
            assert errors == [] and external == []


def test_digs_page_refreshes_counts_after_keep_and_undo_while_playing(tmp_path, monkeypatch):
    player = {"queue": {"stepId": "a2", "startRank": 3}, "current": {"pickId": "a2:3"},
              "position": 0, "refusedByVideo": {}}
    with served_app(tmp_path, monkeypatch) as server:
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn)
        with library_page(server, "#digs", init_script=saved_session_script(player)) as (
                page, errors, external):
            assert page.locator("#player-region").get_attribute("data-player-state") == "paused"
            alpha = page.locator('#digs-list .digs-row[data-dig-id="dig-alpha"]')
            assert alpha.locator(".digs-meta").all_text_contents()[1:] == ["2", "1", "2"]

            page.keyboard.press("k")
            page.wait_for_function("""() => {
              const row = document.querySelector('#digs-list .digs-row[data-dig-id="dig-alpha"]');
              return row && [...row.querySelectorAll('.digs-meta')].slice(1).map(n => n.textContent).join()
                === '2,2,3';
            }""")
            assert page.locator("#page-toasts .toast__link").is_visible()

            page.locator("#mode-new").click()
            page.wait_for_function("location.hash.endsWith('#/dig/new')")
            recent = page.locator("#new-dig-region .seedbox-recent-link").filter(has_text="Alpha")
            recent.wait_for()
            assert recent.locator(".seedbox-aside").text_content().endswith("2 steps · 2 kept here")

            page.locator("#toast-region .toast-undo").click()
            page.wait_for_function("""() => {
              const row = [...document.querySelectorAll('#new-dig-region .seedbox-recent-link')]
                .find(link => link.textContent.includes('Alpha'));
              return row && row.querySelector('.seedbox-aside').textContent.endsWith('2 steps · 1 kept here');
            }""")
            page.locator("#mode-digs").click()
            page.locator("#digs-region .digs-list").wait_for()
            alpha = page.locator('#digs-list .digs-row[data-dig-id="dig-alpha"]')
            assert alpha.locator(".digs-meta").all_text_contents()[1:] == ["2", "1", "2"]
            assert errors == [] and external == []


def test_failed_dig_navigation_restores_hash_shows_error_and_can_retry(tmp_path, monkeypatch):
    with served_app(tmp_path, monkeypatch) as server, library_page(server, "#digs") as (page, errors, external):
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn)
        page.reload()
        page.wait_for_selector('#device[data-shell-state="ready"]')
        page.locator("#digs-region .digs-list").wait_for()
        row = page.locator('#digs-list .digs-row[data-dig-id="dig-alpha"]')
        attempts = []

        def fail_first_dig_request(route):
            attempts.append(route.request.url)
            if len(attempts) == 1:
                route.fulfill(status=500, content_type="application/json",
                              body=json.dumps({"detail": "dig read failed"}))
            else:
                route.continue_()

        page.route("**/api/digs/dig-alpha", fail_first_dig_request)
        row.click()
        toast = page.locator("#page-toasts .toast")
        toast.wait_for()
        assert "dig read failed" in toast.text_content()
        assert page.evaluate("location.hash") == "#digs"
        assert page.locator("#digs-region .digs-list").is_visible()
        assert len(attempts) == 1

        row.click()
        page.locator("#step-region .steplist-row").first.wait_for()
        assert page.evaluate("location.hash").startswith("#/dig/dig-alpha/step/")
        assert len(attempts) == 2
        assert errors == [] and external == []


def test_healthy_server_check_preserves_library_nodes_and_focus(tmp_path, monkeypatch):
    with served_app(tmp_path, monkeypatch) as server, library_page(server, "#digs") as (page, errors, external):
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn)
        page.reload()
        page.wait_for_selector('#device[data-shell-state="ready"]')
        page.locator("#digs-region .digs-list").wait_for()
        page.evaluate("""async () => {
          window.__libraryShell = await (await import('/static/slice.js')).boot();
          window.__libraryStore = window.__libraryShell.store;
        }""")
        row = page.locator('#digs-list .digs-row[data-dig-id="dig-alpha"]')
        row.focus()
        page.evaluate("""() => {
          window.__digRow = document.querySelector('#digs-list .digs-row[data-dig-id="dig-alpha"]');
          window.__continueCard = document.querySelector('#digs-region .continue-card');
        }""")
        page.evaluate("window.__libraryStore.actions.setServer('up')")
        assert page.evaluate("document.activeElement === window.__digRow")
        assert page.evaluate(
            "window.__digRow === document.querySelector('#digs-list .digs-row[data-dig-id=\"dig-alpha\"]')")
        assert page.evaluate(
            "window.__continueCard === document.querySelector('#digs-region .continue-card')")

        page.locator("#mode-keeps").click()
        page.locator("#keeps-region .keeps-grid").wait_for()
        page.locator("#keeps-grid .keep-card__dig").first.focus()
        page.evaluate("window.__keepAction = document.querySelector('#keeps-grid .keep-card__dig')")
        page.evaluate("window.__libraryStore.actions.setServer('up')")
        assert page.evaluate("document.activeElement === window.__keepAction")
        assert page.evaluate(
            "window.__keepAction === document.querySelector('#keeps-grid .keep-card__dig')")
        assert errors == [] and external == []


def test_connections_panel_selects_keeps_and_digs_with_seed_chips(tmp_path, monkeypatch):
    with served_app(tmp_path, monkeypatch) as server, library_page(server, "#keeps") as (
            page, errors, external):
        panel = page.locator("#keeps-connections")
        page.locator("#keeps-region .library-empty").wait_for()
        page.locator("#keeps-connections-toggle").click()
        panel.locator(".connections-empty h4").wait_for()
        assert panel.locator(".connections-empty h4").text_content() == "No recurring pairs yet."
        assert panel.locator(".connection-cluster").count() == 0
        assert page.locator("#keeps-connections-toggle").get_attribute("aria-expanded") == "true"

        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_connections(conn, hostile=True)
        page.reload()
        page.wait_for_selector('#device[data-shell-state="ready"]')
        page.locator("#keeps-region .keeps-grid").wait_for()
        assert panel.is_hidden()
        assert page.locator("#keeps-connections-toggle").get_attribute("aria-expanded") == "false"
        assert page.locator("#keeps-body").evaluate(
            "el => el.childNodes.length === 1 && el.firstElementChild.id === 'keeps-grid'") is True
        assert panel.locator(".connection-cluster").count() == 0, "the default Keeps shelf stays clean"

        page.locator("#keeps-connections-toggle").click()
        panel.locator(".connection-cluster").first.wait_for()
        clusters = panel.locator(".connection-cluster")
        assert clusters.count() == 2
        first, second = clusters.nth(0), clusters.nth(1)
        assert first.locator(".connection-cluster__meta").text_content().lower() == (
            "3 keeps · together in 2 digs")
        assert first.locator(".connection-pick").count() == 3
        assert first.locator(".connection-pick__artist").all_text_contents() == [
            "Binary Digit", "GGGG " + CONN_PAYLOAD, "Wild Geese"]
        assert first.locator(".connection-pick__title").all_text_contents() == [
            "Sneaking Out Of The Club", "4Get", "What Am I?"]
        assert first.locator(".connection-cluster__labels--none").text_content() == "No shared labels"
        assert first.locator(".connection-cluster__shared .connection-dig").all_text_contents() == [
            "Second Wind " + CONN_PAYLOAD, "First Light"]
        hrefs = first.locator(".connection-cluster__shared .connection-dig").evaluate_all(
            "els => els.map(a => a.getAttribute('href'))")
        assert hrefs[0].endswith("#/dig/conn-d2/step/c2a?view=list")
        assert hrefs[1].endswith("#/dig/conn-d1/step/c1a?view=list")
        fine = first.locator(".connection-cluster__fine")
        assert fine.count() == 1
        fine_text = " ".join(fine.inner_text().split())
        assert "Binary Digit" in fine_text and "Wild Geese" in fine_text
        assert "share 3 digs" in fine_text and "the 2 above" in fine_text and "Third Rail" in fine_text
        assert fine.locator("a.connection-dig").get_attribute("href").endswith(
            "#/dig/conn-d3/step/c3a?view=list")
        assert second.locator(".connection-cluster__meta").text_content().lower() == (
            "2 keeps · together in 2 digs")
        assert second.locator(".connection-cluster__labels--shared").text_content() == (
            "Shared label: Orbit Records")
        assert second.locator(".connection-cluster__fine").count() == 0
        assert "Third Rail" in second.locator(".connection-cluster__shared").text_content()

        assert CONN_PAYLOAD in panel.text_content()
        assert page.evaluate("window.__pwned") is None
        assert panel.locator("img").count() == 0
        recs = panel.locator(".connection-recurrence")
        assert recs.count() == 2
        assert recs.nth(0).locator("strong").first.text_content() == (
            f"dj Silver — 9 o'clock {CONN_PAYLOAD}")
        assert "3 steps" in recs.nth(0).text_content() and "First Light" in recs.nth(0).text_content()
        assert "2 steps" in recs.nth(1).text_content() and "Second Wind" in recs.nth(1).text_content()
        assert "not a second dig" in panel.locator(".connections-recurrences__note").text_content()

        checks = first.locator(".connection-pick__check")
        button = first.locator(".connection-cluster__dig")
        assert "btn--go" in (button.get_attribute("class") or "")
        assert button.is_disabled() and button.text_content() == "Dig from these 0 keeps →"
        checks.nth(0).check()
        assert button.is_disabled() and button.text_content() == "Dig from these 1 keeps →"
        checks.nth(1).check()
        assert button.is_enabled() and button.text_content() == "Dig from these 2 keeps →"
        checks.nth(2).check()
        assert button.is_enabled() and button.text_content() == "Dig from these 3 keeps →"
        assert first.locator(".connection-cluster__selected b").text_content() == "3"
        button.click()
        page.wait_for_function("location.hash.endsWith('#/dig/new')")
        page.locator("#new-dig-region .seedbox-chip").first.wait_for()
        assert page.locator("#new-dig-region .seedbox-chip").count() == 3
        assert page.locator("#new-dig-region .seedbox-chip-name").all_text_contents() == [
            "Binary Digit - Sneaking Out Of The Club",
            f"GGGG {CONN_PAYLOAD} - 4Get",
            "Wild Geese - What Am I?",
        ]
        assert errors == [] and external == []


def test_connections_panel_live_refreshes_after_judgment_and_undo(tmp_path, monkeypatch):
    shared = key("Shared Artist", "Shared Song")
    with served_app(tmp_path, monkeypatch) as server, library_page(server, "#keeps") as (
            page, errors, external):
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn, hostile=True)
        page.reload()
        page.wait_for_selector('#device[data-shell-state="ready"]')
        page.locator("#keeps-region .keeps-grid").wait_for()
        page.locator("#keeps-connections-toggle").click()
        panel = page.locator("#keeps-connections")
        panel.locator(".connection-cluster").first.wait_for()
        assert panel.locator(".connection-cluster").count() == 2
        # Unlabelled facts are not a claim of "no shared labels".
        assert panel.locator(".connection-cluster__labels--unknown").count() == 2
        assert "No shared labels" not in panel.inner_text()
        assert "still loading" not in panel.inner_text()
        assert page.evaluate("window.__pwned") is None
        assert panel.locator("img").count() == 0

        page.evaluate("""async ({trackKey, stepId}) => {
          const shell = await (await import('/static/slice.js')).boot();
          window.__connStore = shell.store;
          const snapshot = await shell.api.request('GET', `/api/steps/${stepId}`);
          shell.store.actions.mergeSnapshot(snapshot);
          await shell.store.actions.judge({trackKey, stepId, verdict: 'pass', mode: 'key'});
        }""", {"trackKey": shared, "stepId": "b1"})
        panel.locator(".connections-empty h4").wait_for()
        assert panel.locator(".connections-empty h4").text_content() == "No recurring pairs yet."
        assert panel.locator(".connection-cluster").count() == 0

        page.locator("#page-toasts .toast-undo").click()
        page.wait_for_function(
            "document.querySelectorAll('#keeps-connections .connection-cluster').length === 2")
        assert panel.locator(".connection-cluster__labels--unknown").count() == 2

        # A failed Connections refresh must not leave the old cluster actions
        # selectable: clear them, show the error, and let Try again reload.
        def unavailable(route):
            route.fulfill(status=503, content_type="application/json",
                          body=json.dumps({"detail": "connections unavailable"}))

        page.route("**/api/library/connections", unavailable)
        page.evaluate("""async ({trackKey, stepId}) => {
          await window.__connStore.actions.judge({trackKey, stepId, verdict: 'pass', mode: 'key'});
        }""", {"trackKey": shared, "stepId": "b1"})
        panel.locator(".library-note--error").wait_for()
        assert panel.locator(".library-note--error").text_content().find("Could not load connections.") >= 0
        assert panel.locator(".connection-cluster").count() == 0
        assert panel.locator(".connection-cluster__dig").count() == 0
        page.unroute("**/api/library/connections")
        panel.locator(".library-note--error button", has_text="Try again").click()
        panel.locator(".connections-empty h4").wait_for()
        assert panel.locator(".connections-empty h4").text_content() == "No recurring pairs yet."
        assert panel.locator(".connection-cluster").count() == 0
        assert errors == [] and external == []


def test_connections_panel_shelf_failure_clears_old_cluster(tmp_path, monkeypatch):
    shared = key("Shared Artist", "Shared Song")
    with served_app(tmp_path, monkeypatch) as server, library_page(server, "#keeps") as (
            page, errors, external):
        with closing(storage.connect(server.cfg.db_path)) as conn:
            seed_library(conn)
        page.reload()
        page.wait_for_selector('#device[data-shell-state="ready"]')
        page.locator("#keeps-region .keeps-grid").wait_for()
        page.locator("#keeps-connections-toggle").click()
        panel = page.locator("#keeps-connections")
        panel.locator(".connection-cluster").first.wait_for()
        assert panel.locator(".connection-cluster").count() == 2
        page.evaluate("""async ({trackKey, stepId}) => {
          const shell = await (await import('/static/slice.js')).boot();
          window.__connStore = shell.store;
          const snapshot = await shell.api.request('GET', `/api/steps/${stepId}`);
          shell.store.actions.mergeSnapshot(snapshot);
        }""", {"trackKey": shared, "stepId": "b1"})

        def unavailable(route):
            route.fulfill(status=503, content_type="application/json",
                          body=json.dumps({"detail": "keeps unavailable"}))

        page.route("**/api/library/keeps", unavailable)
        page.evaluate("""async ({trackKey, stepId}) => {
          await window.__connStore.actions.judge({trackKey, stepId, verdict: 'pass', mode: 'key'});
        }""", {"trackKey": shared, "stepId": "b1"})
        panel.locator(".library-note--error").wait_for()
        assert "Could not load connections." in panel.locator(".library-note--error").text_content()
        assert panel.locator(".connection-cluster").count() == 0
        assert panel.locator(".connection-cluster__dig").count() == 0

        page.unroute("**/api/library/keeps")
        panel.locator(".library-note--error button", has_text="Try again").click()
        panel.locator(".connections-empty h4").wait_for()
        assert panel.locator(".connections-empty h4").text_content() == "No recurring pairs yet."
        assert page.locator("#keeps-grid .keep-card").filter(has_text="Shared Song").count() == 0
        assert errors == [] and external == []
