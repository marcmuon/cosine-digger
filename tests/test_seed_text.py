"""Typed seeds resolve through the public API without trusting fuzzy ranking."""
import pytest

from cosine_digger import api
from cosine_digger.models import SimilarTracksData, Track


def track(tid, artist, title):
    return Track(id=tid, name=title, artist=artist, track=title)


class Cosine:
    def __init__(self, hits):
        self.hits = hits
        self.dug = []

    def search(self, query, limit=20):
        return self.hits[:limit]

    def similar(self, track_id, limit=50, **filters):
        self.dug.append(track_id)
        return SimilarTracksData(
            source_track=next(t for t in self.hits if t.id == track_id),
            similar_tracks=[],
        )


@pytest.mark.parametrize("seed,artist", [("klaus", "Klaus Wiese"), ("Ulla", "Ulla Straus")])
def test_bare_artist_does_not_dig_from_a_longer_name(seed, artist):
    client = Cosine([track("wrong", artist, "Bell")])
    out = api.quick([seed], client=client, export_playlist=False, record=False)
    assert out["seeds"][0]["tracks"] == []
    assert not out["seeds"][0]["ok"]
    assert client.dug == []
    assert out["seeds"][0]["notes"] == [
        f"No exact artist or title match for '{seed}' (closest: {artist} - Bell); "
        "try 'Artist - Title' or a Discogs URL"
    ]


def test_bare_artist_uses_up_to_two_exact_artist_hits_before_title_hits():
    client = Cosine([
        track("title", "Someone Else", "klaus"),
        track("wrong", "Klaus Wiese", "Bell"),
        track("first", "Klaus", "First"),
        track("second", "KLAUS", "Second"),
        track("third", "Klaus", "Third"),
    ])
    out = api.quick(["klaus"], client=client, export_playlist=False, record=False)
    assert [t["id"] for t in out["seeds"][0]["tracks"]] == ["first", "second"]
    assert set(client.dug) == {"first", "second"}
    assert any("Digging from Klaus's tracks" in note for note in out["seeds"][0]["notes"])


def test_bare_title_uses_the_exact_title_instead_of_the_top_hit():
    client = Cosine([
        track("wrong", "Another Artist", "Bell (Remix)"),
        track("right", "Klaus", "Bell"),
    ])
    seed = api.resolve_seeds(["bell"], client)[0]
    assert [t.id for t in seed.tracks] == ["right"]


@pytest.mark.parametrize("artist,canonical", [
    (f"R{dash}Zone", "R-Zone") for dash in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"
] + [
    (f"O{apostrophe}Zone", "O'Zone") for apostrophe in "\u2018\u2019\u02bc\uff07"
] + [("Ｒ－Ｚｏｎｅ", "R-Zone"), ("  R\t Zone  ", "R Zone")])
def test_artist_title_seed_folds_unicode_artist_typography(artist, canonical):
    client = Cosine([track("right", canonical, "303909")])
    seed = api.resolve_seeds([f"{artist} - 303909"], client)[0]
    assert [t.id for t in seed.tracks] == ["right"]


def test_artist_fallback_uses_the_same_unicode_normalization():
    client = Cosine([track("right", "R-Zone", "303909")])
    out = api.quick([], fallback_artists=["Ｒ‐Ｚｏｎｅ"], client=client,
                    export_playlist=False, record=False)
    assert [t["id"] for t in out["seeds"][0]["tracks"]] == ["right"]
    assert client.dug == ["right"]


def test_cli_resolve_seed_label_fallback_and_placeholders(monkeypatch):
    import httpx

    from cosine_digger import discogs, seeds

    monkeypatch.setattr(discogs, "pace", lambda *args: None)

    class SearchMapCosine:
        def __init__(self, search_map):
            self.search_map = search_map

        def search(self, query, limit=20):
            return list(self.search_map.get(query, []))[:limit]

        def lookup(self, url):
            return []

    def make_discogs_client(responses):
        def handler(request):
            payload = responses.get(request.url.path)
            if payload is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json=payload)

        return httpx.Client(transport=httpx.MockTransport(handler))

    cosine = SearchMapCosine({
        "Label Artist 1 Release 1": [track("l1", "Label Artist 1", "Cut One")],
        "Label Artist 2 Release 2": [track("l2", "Label Artist 2", "Cut Two")],
    })
    dg = make_discogs_client({
        "/releases/101": {
            "id": 101, "title": "Lost Track",
            "artists": [{"name": "Ghost Artist"}],
            "labels": [{"id": 77, "name": "Ilian Tape"}],
        },
        "/labels/77/releases": {"releases": [
            {"id": 1, "artist": "Label Artist 1", "title": "Release 1", "year": 2026},
            {"id": 2, "artist": "Label Artist 2", "title": "Release 2", "year": 2025},
        ], "pagination": {"pages": 1}},
        "/releases/1": {
            "id": 1, "title": "Release 1",
            "artists": [{"name": "Label Artist 1"}],
            "tracklist": [{"position": "A1", "title": "Cut One"}],
        },
        "/releases/2": {
            "id": 2, "title": "Release 2",
            "artists": [{"name": "Label Artist 2"}],
            "tracklist": [{"position": "A1", "title": "Cut Two"}],
        },
    })
    try:
        notes = []
        resolved = seeds.resolve_seed(
            "Ghost Artist - Lost Track", cosine, notify=notes.append,
            find_release=lambda a, b: "https://www.discogs.com/release/101",
            discogs_client=dg,
        )
        assert [t.id for t in resolved] == ["l1", "l2"]
        assert any(
            note.startswith("[dim]") and "Ilian Tape" in note and "Cut One, Cut Two" in note
            for note in notes
        )

        # Without discogs_client, exact cosine-only behavior is preserved (no label fallback).
        notes_no_dg = []
        assert seeds.resolve_seed(
            "Ghost Artist - Lost Track", cosine, notify=notes_no_dg.append,
            discogs_client=None,
        ) == []
        assert notes_no_dg == []
    finally:
        dg.close()

    # Placeholder label ("Self-Released") is skipped cleanly.
    dg_self = make_discogs_client({
        "/releases/102": {
            "id": 102, "title": "DIY Track",
            "artists": [{"name": "Ghost Artist"}],
            "labels": [{"id": 88, "name": "Self-Released"}],
        },
    })
    try:
        notes_self = []
        assert seeds.resolve_seed(
            "Ghost Artist - DIY Track", cosine, notify=notes_self.append,
            find_release=lambda a, b: "https://www.discogs.com/release/102",
            discogs_client=dg_self,
        ) == []
        assert not any("Self-Released" in note for note in notes_self)
    finally:
        dg_self.close()


def test_cli_resolve_seed_matches_collab_alias_without_loosening_bare_artist():
    from cosine_digger import seeds

    client = Cosine([track("5461081", "Ulla Straus & Ultrafog", "Dumb Rain")])
    got = seeds.resolve_seed("Ulla & Ultrafog - dumb rain", client)
    assert [t.id for t in got] == ["5461081"]

    # Bare artist still stays strict ("Ulla" must not match "Ulla Straus").
    bare_client = Cosine([track("u1", "Ulla Straus", "Dumb Rain")])
    assert seeds.resolve_seed("Ulla", bare_client) == []


def test_cli_label_fallback_rejects_substring_artist_air_supply(monkeypatch):
    import httpx

    from cosine_digger import discogs, seeds

    monkeypatch.setattr(discogs, "pace", lambda *args: None)

    class SearchMapCosine:
        def search(self, query, limit=20):
            if query == "Air Moon Safari":
                return [track("bad", "Air Supply", "Unrelated")]
            return []

        def lookup(self, url):
            return []

    responses = {
        "/releases/201": {
            "id": 201, "title": "Lost",
            "artists": [{"name": "Ghost"}],
            "labels": [{"id": 99, "name": "Source"}],
        },
        "/labels/99/releases": {
            "releases": [{"id": 5, "artist": "Air", "title": "Moon Safari", "year": 1998}],
            "pagination": {"pages": 1},
        },
    }
    dg = httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json=responses[req.url.path]) if req.url.path in responses else httpx.Response(404, json={})
    ))
    try:
        resolved = seeds.resolve_seed(
            "Ghost - Lost", SearchMapCosine(),
            find_release=lambda a, b: "https://www.discogs.com/release/201",
            discogs_client=dg,
        )
        assert resolved == []
    finally:
        dg.close()
