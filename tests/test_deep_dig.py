"""Backend and browser tests for Deep Dig (Option 1 Near|Deep + Option 2 Go deeper via Discogs)."""
from __future__ import annotations

from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from cosine_digger import api, chain, client as cosine_http, discogs
from cosine_digger.config import AppConfig
from cosine_digger.slice_types import Point
from cosine_digger.web.app import create_app
from cosine_digger.web.slice_testmode import SliceFixtures
from tests.test_slice_streaming import eventually


def _make_world(tmp_path, monkeypatch, *, discogs_token="fixture-discogs-key"):
    monkeypatch.setenv("COSINE_DIGGER_HOME", str(tmp_path))
    monkeypatch.delenv("COSINE_DIGGER_TEST_MODE", raising=False)
    monkeypatch.delenv("COSINE_DIGGER_FIXTURE", raising=False)
    monkeypatch.setattr("cosine_digger.config.load_env", lambda: None)
    monkeypatch.setattr(discogs, "load_env", lambda: None)
    monkeypatch.setattr(discogs, "pace", lambda *args: None)
    monkeypatch.setattr(cosine_http, "_retry_wait", lambda *args: 0)
    providers = SliceFixtures()
    monkeypatch.setattr(chain, "make_rate_limited_client", providers.discogs_client)
    cfg = AppConfig(
        home=tmp_path,
        db_path=tmp_path / "taste.db",
        ytmusic_auth_path=tmp_path / "auth.json",
        cosine_token="fixture-cosine-key",
        discogs_token=discogs_token,
        daily_size=10,
        weekly_size=15,
    )
    app = create_app(
        cfg,
        client_factory=providers.cosine_client,
        discogs_client_factory=providers.discogs_client,
        sink_factory=lambda conn: providers.youtube_sink(api.DbIdStore(conn)),
    )
    return app, cfg, providers


def _finish(http: TestClient, result: dict, state: str = "done") -> dict:
    job = eventually(
        lambda: (
            item
            if (item := http.get(f"/api/jobs/{result['job_id']}").json())["state"] != "running"
            else None
        )
    )
    assert job["state"] == state, job
    response = http.get(f"/api/steps/{result['step_id']}")
    assert response.status_code == 200, response.text
    return response.json()


def _from_pick(step_id: str, pick: dict) -> dict:
    return Point(
        point_id=f"track:{pick['track_key']}",
        kind="track",
        track_key=pick["track_key"],
        name=f"{pick['artist']} - {pick['title']}",
        artist=pick["artist"],
        title=pick["title"],
        cosine_id=pick["cosine_id"],
        video_id=pick["video_id"],
        indexed=True,
        source_step_id=step_id,
        source_rank=pick["rank"],
    ).to_dict()


# ---------------------------------------------------------------------------
# Backend: Option 1 (POST /api/digs further=False / True)
# ---------------------------------------------------------------------------


def test_root_dig_near_default_and_deep_toggle(tmp_path, monkeypatch):
    app, _, providers = _make_world(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost") as http:
        seed = providers.point("seed-a").to_dict()

        # Default (further=False): only hop 0 near picks.
        near_res = http.post("/api/digs", json={"seeds": [seed]})
        assert near_res.status_code == 200, near_res.text
        near_snap = _finish(http, near_res.json())["snapshot"]
        assert near_snap["step"]["further"] is False
        assert [b["hop"] for b in near_snap["batches"]] == [0]
        assert len(near_snap["picks"]) == 25
        assert all(p["batch"] == 0 for p in near_snap["picks"])

        # Deep (further=True): streams hop 0 near picks then hop 1 Discogs-branch picks.
        deep_res = http.post("/api/digs", json={"seeds": [seed], "further": True})
        assert deep_res.status_code == 200, deep_res.text
        deep_snap = _finish(http, deep_res.json())["snapshot"]
        assert deep_snap["step"]["further"] is True
        assert [b["hop"] for b in deep_snap["batches"]] == [0, 1]
        hop0 = [p for p in deep_snap["picks"] if p["batch"] == 0]
        hop1 = [p for p in deep_snap["picks"] if p["batch"] == 1]
        assert len(hop0) == 25
        assert len(hop1) > 0
        assert all(p["route"]["hop"] == 1 and p["route"]["why"].startswith("one step further:") for p in hop1)
        assert not ({p["track_key"] for p in hop0} & {p["track_key"] for p in hop1})


@pytest.mark.parametrize("token,expected_fragment", [
    ("", "needs a Discogs token"),
    ("bad token with space", "space or line break"),
])
def test_root_dig_deep_requires_usable_discogs_token(tmp_path, monkeypatch, token, expected_fragment):
    app, _, providers = _make_world(tmp_path, monkeypatch, discogs_token=token)
    with TestClient(app, base_url="http://localhost") as http:
        seed = providers.point("seed-a").to_dict()
        # Near root dig still works without Discogs.
        near_res = http.post("/api/digs", json={"seeds": [seed]})
        assert near_res.status_code == 200, near_res.text
        _finish(http, near_res.json())

        # Deep root dig returns a crisp 422 pointing to Setup.
        deep_res = http.post("/api/digs", json={"seeds": [seed], "further": True})
        assert deep_res.status_code == 422
        msg = deep_res.json().get("error") or deep_res.json().get("detail") or ""
        assert expected_fragment in msg
        assert "Setup" in msg


# ---------------------------------------------------------------------------
# Backend: Option 2 (POST /api/steps/{step_id}/deepen)
# ---------------------------------------------------------------------------


def test_deepen_root_child_and_these_steps_without_duplicates(tmp_path, monkeypatch):
    app, _, providers = _make_world(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost") as http:
        # 1. Completed root step (parent_id=None)
        root_res = http.post("/api/digs", json={"seeds": [providers.point("seed-a").to_dict()]})
        assert root_res.status_code == 200, root_res.text
        root_id = root_res.json()["step_id"]
        root_snap = _finish(http, root_res.json())["snapshot"]
        assert root_snap["step"]["parent_id"] is None
        root_near_keys = {p["track_key"] for p in root_snap["picks"]}

        deep_root = http.post(f"/api/steps/{root_id}/deepen", json={}, headers={"Idempotency-Key": "deep-root-1"})
        assert deep_root.status_code == 200, deep_root.text
        deep_root_body = deep_root.json()
        assert deep_root_body["created"] is True
        deep_root_snap = _finish(http, deep_root_body)["snapshot"]
        assert deep_root_snap["step"]["parent_id"] == root_id
        assert deep_root_snap["step"]["further"] is True
        assert deep_root_snap["step"]["context"]["deepen"] is True
        assert deep_root_snap["step"]["header"] == "Deeper via Discogs from step 1"
        assert [b["hop"] for b in deep_root_snap["batches"]] == [1]
        assert len(deep_root_snap["picks"]) > 0
        assert all(p["batch"] == 1 and p["route"]["hop"] == 1 for p in deep_root_snap["picks"])
        assert all(p["route"]["why"].startswith("one step further:") for p in deep_root_snap["picks"])
        # Zero overlap with parent step's near picks (normal[0] is in label-source-0's neighbors and must be excluded).
        deep_root_keys = {p["track_key"] for p in deep_root_snap["picks"]}
        assert not (root_near_keys & deep_root_keys)

        # Idempotency & fingerprint deduplication: second call returns existing step without creating a new one.
        dup_same_key = http.post(f"/api/steps/{root_id}/deepen", json={}, headers={"Idempotency-Key": "deep-root-1"})
        assert dup_same_key.status_code == 200
        assert dup_same_key.json()["step_id"] == deep_root_body["step_id"]
        dup_new_key = http.post(f"/api/steps/{root_id}/deepen", json={}, headers={"Idempotency-Key": "deep-root-2"})
        assert dup_new_key.status_code == 200
        assert dup_new_key.json()["step_id"] == deep_root_body["step_id"]
        assert dup_new_key.json()["created"] is False

        # Parent snapshot reports deepen_steps in live overlays.
        parent_live = http.get(f"/api/steps/{root_id}").json()["live"]
        assert parent_live["deepen_steps"] == [{"step_id": deep_root_body["step_id"], "number": 2}]

        # Cannot deepen an already-deepened step.
        nested = http.post(f"/api/steps/{deep_root_body['step_id']}/deepen", json={})
        assert nested.status_code == 422

        # Re-run of the deepened step succeeds and preserves context["deepen"].
        rerun_res = http.post("/api/steps", json={
            "parent_step_id": root_id,
            "origins": [{k: v for k, v in p.items() if k not in ("resolved_tracks", "resolution")}
                        for p in deep_root_snap["step"]["origins"]],
            "move": deep_root_snap["step"]["move"],
            "further": True,
            "rerun_of": deep_root_body["step_id"],
        })
        assert rerun_res.status_code == 200, rerun_res.text
        rerun_snap = _finish(http, rerun_res.json())["snapshot"]
        assert rerun_snap["step"]["context"]["deepen"] is True
        assert rerun_snap["step"]["rerun_of"] == deep_root_body["step_id"]
        assert len(rerun_snap["picks"]) > 0

        # 2. Completed child move step (move="track")
        pick = next(p for p in root_snap["picks"] if p["cosine_id"] == "shared-track")
        child_res = http.post("/api/steps", json={
            "parent_step_id": root_id,
            "origins": [_from_pick(root_id, pick)],
            "move": "track",
            "further": False,
        })
        assert child_res.status_code == 200, child_res.text
        child_id = child_res.json()["step_id"]
        child_snap = _finish(http, child_res.json())["snapshot"]
        child_near_keys = {p["track_key"] for p in child_snap["picks"]}

        deep_child = http.post(f"/api/steps/{child_id}/deepen", json={})
        assert deep_child.status_code == 200, deep_child.text
        deep_child_snap = _finish(http, deep_child.json())["snapshot"]
        assert deep_child_snap["step"]["parent_id"] == child_id
        assert deep_child_snap["step"]["header"] == f"Deeper via Discogs from step {child_snap['step']['number']}"
        assert not (child_near_keys & {p["track_key"] for p in deep_child_snap["picks"]})

        # 3. Completed "these" keeps step
        keep_pick = root_snap["picks"][0]
        j_res = http.put(
            "/api/judgments/" + quote(keep_pick["track_key"], safe=""),
            json={"step_id": root_id, "verdict": "keep", "expected_revision": 0},
        )
        assert j_res.status_code == 200, j_res.text
        these_res = http.post("/api/steps", json={
            "parent_step_id": root_id,
            "origins": [_from_pick(root_id, keep_pick)],
            "move": "these",
            "further": False,
            "scope": "step",
            "requested_count": 1,
        })
        assert these_res.status_code == 200, these_res.text
        these_id = these_res.json()["step_id"]
        these_snap = _finish(http, these_res.json())["snapshot"]
        these_near_keys = {p["track_key"] for p in these_snap["picks"]}

        deep_these = http.post(f"/api/steps/{these_id}/deepen", json={})
        assert deep_these.status_code == 200, deep_these.text
        deep_these_snap = _finish(http, deep_these.json())["snapshot"]
        assert deep_these_snap["step"]["parent_id"] == these_id
        assert deep_these_snap["step"]["move"] == "these"
        assert deep_these_snap["step"]["context"]["deepen"] is True
        assert not (these_near_keys & {p["track_key"] for p in deep_these_snap["picks"]})


def test_deepen_without_discogs_token_returns_clear_setup_422(tmp_path, monkeypatch):
    app, _, providers = _make_world(tmp_path, monkeypatch, discogs_token="")
    with TestClient(app, base_url="http://localhost") as http:
        root_res = http.post("/api/digs", json={"seeds": [providers.point("seed-a").to_dict()]})
        assert root_res.status_code == 200, root_res.text
        root_id = root_res.json()["step_id"]
        _finish(http, root_res.json())

        deep_res = http.post(f"/api/steps/{root_id}/deepen", json={})
        assert deep_res.status_code == 422
        msg = deep_res.json().get("error") or deep_res.json().get("detail") or ""
        assert "Discogs token" in msg
        assert "Setup" in msg


def test_deepen_unknown_step_returns_404(tmp_path, monkeypatch):
    app, _, _ = _make_world(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost") as http:
        res = http.post("/api/steps/nonexistent-step/deepen", json={})
        assert res.status_code == 404


@pytest.mark.parametrize("token,expected_fragment", [
    ("", "Discogs token"),
    ("bad token", "space or line break"),
])
def test_rerun_of_deep_root_requires_discogs_token(tmp_path, monkeypatch, token, expected_fragment):
    app, _, providers = _make_world(tmp_path, monkeypatch)
    with TestClient(app, base_url="http://localhost") as http:
        seed = providers.point("seed-a").to_dict()
        deep_root = http.post("/api/digs", json={"seeds": [seed], "further": True})
        assert deep_root.status_code == 200, deep_root.text
        deep_id = deep_root.json()["step_id"]
        snap = _finish(http, deep_root.json())["snapshot"]

    # Re-open app against the same DB with a missing or malformed Discogs token.
    app2, _, _ = _make_world(tmp_path, monkeypatch, discogs_token=token)
    with TestClient(app2, base_url="http://localhost") as http2:
        rerun = http2.post("/api/steps", json={
            "parent_step_id": None,
            "origins": [{k: v for k, v in p.items() if k not in ("resolved_tracks", "resolution")}
                        for p in snap["step"]["origins"]],
            "move": "seed",
            "further": True,
            "rerun_of": deep_id,
        })
        assert rerun.status_code == 422
        msg = rerun.json().get("error") or rerun.json().get("detail") or ""
        assert expected_fragment in msg and "Setup" in msg


def test_empty_parent_deepen_fallback_does_not_fabricate_ranks_or_scores(tmp_path, monkeypatch):
    from cosine_digger.models import Track
    from cosine_digger.playlists import Exclusions

    _, _, providers = _make_world(tmp_path, monkeypatch)
    c = providers.cosine_client()
    d, _ = providers.discogs_client()
    # Grab real Discogs facts from an existing fixture track to return for the empty seed.
    sample_facts = discogs.fetch_track_facts(Track.model_validate(providers._tracks["shared-track"]), client=d)
    monkeypatch.setattr(discogs, "fetch_track_facts", lambda *a, **k: sample_facts)
    ev = list(api.run_move([providers.point("empty")], "seed", False, client=c, discogs_client=d, exclusions=Exclusions()))
    parent_step = {"move": "seed", "origins": ev[0].data["progress"]["origins"]}
    picks = [e.data for e in api.run_deepen(parent_step, [], client=c, discogs_client=d, exclusions=Exclusions()) if e.event == "pick"]
    assert len(picks) > 0
    for pick in picks:
        assert pick["route"]["parent_pick_ranks"] == []
        assert pick["route"]["parent_pick_keys"] == []
        assert all(v is None for v in pick["route"]["seed_scores"].values())


def test_short_near_batch_persists_admitted_count_for_progress_switch(tmp_path, monkeypatch):
    from contextlib import closing
    from cosine_digger import storage

    app, cfg, providers = _make_world(tmp_path, monkeypatch)
    providers._neighbors["seed-a"] = providers._neighbors["seed-a"][:3]
    with TestClient(app, base_url="http://localhost") as http:
        res = http.post("/api/digs", json={"seeds": [providers.point("seed-a").to_dict()], "further": True})
        assert res.status_code == 200, res.text
        body = res.json()
        snap = _finish(http, body)["snapshot"]
        assert set(snap["batches"][0]) == {"hop", "start_rank", "label", "count"}
        with closing(storage.connect(cfg.db_path)) as conn:
            events = storage.slice_events(conn, body["job_id"])
        batch0 = next(e["data"] for e in events if e["event"] == "batch" and e["data"]["hop"] == 0)
        assert batch0["admitted_count"] == 3
        assert batch0["target_count"] == 25


# ---------------------------------------------------------------------------
# Browser UI: Option 1 (Near | Deep toggle) + Option 2 (Go deeper CTA)
# ---------------------------------------------------------------------------


def test_browser_near_deep_toggle_and_go_deeper_flow(tmp_path, monkeypatch):
    playwright_mod = pytest.importorskip("playwright.sync_api")
    from tests.slice_browser import launch, route_youtube_stub, served_app

    providers = SliceFixtures()
    with served_app(tmp_path, monkeypatch, providers=providers) as server, playwright_mod.sync_playwright() as pw:
        browser = launch(pw)
        context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
        page = context.new_page()
        route_youtube_stub(page)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        try:
            page.goto(server.url + "/#/dig/new")
            page.wait_for_selector('#device[data-shell-state="ready"]')

            near_btn = page.locator("#seed-depth-near")
            deep_btn = page.locator("#seed-depth-deep")
            playwright_mod.expect(near_btn).to_have_attribute("aria-pressed", "true")
            playwright_mod.expect(deep_btn).to_have_attribute("aria-pressed", "false")
            playwright_mod.expect(deep_btn).to_be_enabled()
            playwright_mod.expect(page.locator("#seed-depth-note")).to_contain_text("Near: ~25 picks")

            # Add seed-a and launch a Near dig first.
            seed_a = providers.point("seed-a").to_dict()
            page.evaluate("""async (seed) => {
              const mod = await import('/static/slice.js');
              const shell = await mod.boot();
              await shell.store.actions.openNewDig({chips: [seed], further: false});
            }""", seed_a)
            page.locator('[data-action="start-dig"]').click()
            page.wait_for_selector(".steplist-deepen [data-action='deepen']")

            # Populated near-only root step shows the Go deeper CTA and header shortcut.
            deepen_cta = page.locator('.steplist-deepen [data-action="deepen"]')
            playwright_mod.expect(deepen_cta).to_be_visible()
            playwright_mod.expect(deepen_cta).to_contain_text("Go deeper via Discogs")
            near_titles = set(page.locator(".steplist-row .steplist-title").all_text_contents())
            assert len(near_titles) == 25

            # Click Go deeper -> opens deepened step with fresh Discogs-branch picks and why lines.
            deepen_cta.click()
            page.wait_for_function("""() => {
              const heading = document.querySelector('.steplist-sentence')?.textContent || '';
              const rows = document.querySelectorAll('.steplist-row').length;
              return heading.includes('Deeper via Discogs from step 1') && rows > 0;
            }""")
            playwright_mod.expect(page.locator(".steplist-sentence")).to_have_text("Deeper via Discogs from step 1")
            deep_titles = set(page.locator(".steplist-row .steplist-title").all_text_contents())
            assert deep_titles and not (near_titles & deep_titles)
            first_why = page.locator(".steplist-row .steplist-why").first.text_content()
            assert first_why and first_why.startswith("one step further:")
            # Deepened step does not show another Go deeper button.
            playwright_mod.expect(page.locator('.steplist-deepen [data-action="deepen"]')).to_have_count(0)

            # Returning to step 1 shows the link to existing step 2 instead of a duplicate deepen button.
            page.locator('.steplist-from[data-action="from"]').click()
            page.wait_for_selector(".steplist-deepen--done")
            playwright_mod.expect(page.locator(".steplist-deepen--done")).to_contain_text("Already deepened via Discogs in step 2")
            playwright_mod.expect(page.locator('.steplist-deepen [data-action="deepen"]')).to_have_count(0)

            # openNewDig({chips, further: true}) preselects Deep and launches a 2-batch root dig.
            page.evaluate("""async (seed) => {
              const mod = await import('/static/slice.js');
              const shell = await mod.boot();
              await shell.store.actions.openNewDig({chips: [seed], further: true});
            }""", seed_a)
            playwright_mod.expect(deep_btn).to_have_attribute("aria-pressed", "true")
            playwright_mod.expect(near_btn).to_have_attribute("aria-pressed", "false")
            playwright_mod.expect(page.locator("#seed-depth-note")).to_contain_text("Discogs")
            page.locator('[data-action="start-dig"]').click()
            page.wait_for_function("""() => document.querySelectorAll('.steplist-row').length > 25""")
            playwright_mod.expect(page.locator(".steplist-divider")).to_be_visible()

            # Unresolved empty step is ineligible for deepen (canDeepen returns false).
            unresolved_ok = page.evaluate("""async () => {
              const mod = await import('/static/state.js');
              const fakeState = {picks: {byStep: {x: []}}, picksById: {}};
              const unresolvedStep = {id: 'x', status: 'done', further: false, note: [{code: 'S-E-EMPTY'}],
                origins: [{point_id: 'track:a|b', kind: 'track', name: 'A - B', resolved_tracks: []}]};
              const resolvedEmptyStep = {...unresolvedStep,
                origins: [{point_id: 'track:a|b', kind: 'track', name: 'A - B', resolved_tracks: [{cosine_id: 'c1'}]}]};
              return !mod.selectors.canDeepen(fakeState, unresolvedStep) &&
                     mod.selectors.canDeepen(fakeState, resolvedEmptyStep);
            }""")
            assert unresolved_ok is True
            assert errors == []
        finally:
            context.close()
            browser.close()


def test_browser_no_discogs_token_shows_setup_hints(tmp_path, monkeypatch):
    playwright_mod = pytest.importorskip("playwright.sync_api")
    from tests.slice_browser import launch, route_youtube_stub, served_app

    providers = SliceFixtures()
    cfg = AppConfig(
        home=tmp_path,
        db_path=tmp_path / "taste.db",
        ytmusic_auth_path=tmp_path / "auth.json",
        cosine_token="fixture-cosine-key",
        discogs_token="",
        daily_size=10,
        weekly_size=15,
    )
    with served_app(tmp_path, monkeypatch, providers=providers, cfg=cfg) as server, playwright_mod.sync_playwright() as pw:
        browser = launch(pw)
        context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
        page = context.new_page()
        route_youtube_stub(page)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        try:
            page.goto(server.url + "/#/dig/new")
            page.wait_for_selector('#device[data-shell-state="ready"]')
            page.wait_for_function("document.getElementById('seed-depth-deep')?.disabled === true")
            playwright_mod.expect(page.locator("#seed-depth-deep")).to_be_disabled()
            playwright_mod.expect(page.locator("#seed-depth-note")).to_contain_text("Discogs token in Setup")

            # Launch a near dig: it still succeeds and shows disabled Go deeper + Connect Discogs Setup CTA.
            seed_a = providers.point("seed-a").to_dict()
            page.evaluate("""async (seed) => {
              const mod = await import('/static/slice.js');
              const shell = await mod.boot();
              await shell.store.actions.openNewDig({chips: [seed]});
            }""", seed_a)
            page.locator('[data-action="start-dig"]').click()
            page.wait_for_selector(".steplist-deepen--notoken")
            playwright_mod.expect(page.locator('.steplist-deepen [data-action="deepen"]')).to_be_disabled()
            playwright_mod.expect(page.locator('.steplist-deepen [data-action="setup"]')).to_be_visible()
            assert errors == []
        finally:
            context.close()
            browser.close()
