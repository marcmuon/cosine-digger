import {selectors} from './state.js';
import {formatWhen, youtubeTarget} from './dom.js';

const kinds = [
  {kind: 'daily', title: 'Digger Daily', sizeKey: 'daily_size'},
  {kind: 'weekly', title: 'Digger Weekly', sizeKey: 'weekly_size'},
];
const badges = {ok: ['ok', 'OK'], success: ['ok', 'OK'], error: ['fail', 'Error'],
  failed: ['fail', 'Failed'], running: ['warn', 'Running']};
const dateOf = (value) => {
  if (!value) return null;
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? date : null;
};
const timeOf = (date) => String(date.getHours()).padStart(2, '0') + ':' + String(date.getMinutes()).padStart(2, '0');
const nextWhen = (value) => {
  const date = dateOf(value);
  return date ? ['SUN', 'MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT'][date.getDay()] + ' ' + timeOf(date) : '--- --:--';
};
function relative(value) {
  const date = dateOf(value);
  if (!date) return '';
  const seconds = Math.round((date.getTime() - Date.now()) / 1000), minutes = Math.floor(Math.abs(seconds) / 60);
  const days = Math.floor(minutes / 1440), hours = Math.floor(minutes % 1440 / 60);
  const label = days ? `${days}d ${hours}h` : hours ? `${hours}h ${minutes % 60}m` : `${Math.max(1, minutes)}m`;
  return seconds >= 0 ? `in ${label}` : `${label} ago`;
}
const lastWhen = (value) => (formatWhen(value) || '—') + (dateOf(value) ? ` (${relative(value)})` : '');
// A missing or refused YouTube Music login sends the user to its Setup card, never to a Terminal command (P14).
const loginProblem = (message) => /signed out/i.test(message || '') ? 'rejected' :
  /login missing/i.test(message || '') ? 'missing' : null;
function exportCounts(report) {
  return [['missing', 'missing'], ['failed', 'failed'], ['omitted', 'left out']]
    .filter(([key]) => Array.isArray(report[key]) && report[key].length)
    .map(([key, label]) => `${report[key].length} ${label}`);
}
function outcome(result, dryRun, yt) {
  const report = result.export && typeof result.export === 'object' ? result.export : null;
  if (dryRun) return {tone: 'warn', label: 'Dry run'};
  if (result.export_error) return {tone: 'fail', label: 'Export failed', error: result.export_error};
  if (!result.tracks?.length && !report) return {tone: 'warn', label: 'Nothing written',
    empty: `No tracks came back, so nothing was written to ${yt.name}.`};
  if (!report) return {tone: 'fail', label: 'Not written',
    warning: 'The run returned no export report; writing the playlist could not be confirmed.'};
  if (report.verified === false) return {tone: 'warn', label: 'Not verified',
    warning: `Written, but reading the playlist back didn't confirm every track${exportCounts(report).length ?
      ' (' + exportCounts(report).join(', ') + ')' : ''}. Open it to check.`};
  if (report.verified === true) return {tone: 'ok', label: 'Verified'};
  return {tone: 'warn', label: 'Written', warning: "The export report doesn't say whether the playlist was checked."};
}
function sourceMixText(sources, tracks) {
  const s = sources && typeof sources === 'object' ? sources : {};
  const counts = {
    similar: s.picked_similar ?? tracks.filter((t) => t.source === 'similar').length,
    chain: s.picked_chain ?? tracks.filter((t) => t.source === 'chain').length,
    bridge: s.picked_bridge ?? tracks.filter((t) => t.source === 'bridge').length,
    fresh: s.picked_fresh ?? tracks.filter((t) => t.source === 'fresh').length,
  };
  return [
    counts.similar && `${counts.similar} similar`,
    counts.chain && `${counts.chain} Discogs`,
    counts.bridge && `${counts.bridge} bridge`,
    counts.fresh && `${counts.fresh} fresh`,
  ].filter(Boolean).join(' · ');
}
function trackKeyOf(track) {
  if (track.track_key) return track.track_key;
  return `${(track.artist || '').trim().toLowerCase()}|${(track.title || '').trim().toLowerCase()}`;
}
function trackPointOf(track) {
  if (track.point) return track.point;
  const key = trackKeyOf(track);
  const tid = track.cosine_id || (track.id && !String(track.id).startsWith('yt:') ? track.id : null);
  const name = track.artist ? `${track.artist} - ${track.title}` : (track.title || key);
  return {
    point_id: `track:${key}`,
    kind: 'track',
    name,
    track_key: key,
    artist: track.artist || null,
    title: track.title || null,
    cosine_id: tid,
    video_id: track.video_id || null,
    indexed: tid ? true : null,
  };
}

/** Cards are persistent render caches; the store/legacy adapter owns every job. */
export function mountFeeds(root, {store, h, text, safeUrl, clock, mounts}) {
  const wrap = root.querySelector('#pl-cards'), error = root.querySelector('#pl-error');
  const lede = root.querySelector('#feeds-lede'), how = root.querySelector('#feeds-how');
  const lastRun = root.querySelector('#feeds-last');
  function suppressRepeatedClick(event) {
    // A fast run can put a different control under the second click. Capture
    // it before button handlers or a newly inserted link's default action.
    if (event.detail > 1) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }
  wrap.addEventListener('click', suppressRepeatedClick, true);
  root.querySelector('#feeds-heading').textContent = text('S-FEEDS-TITLE');
  how.textContent = text('S-FEEDS-HOW-START');
  const localTime = h('div', {id: 'feeds-clock', class: 'lcd__clock'});
  const nextDaily = h('div', {id: 'feeds-next-daily'}), nextWeekly = h('div', {id: 'feeds-next-weekly'});
  const schedule = h('section', {class: 'lcd feeds-clock', 'aria-label': 'Local time and next feed runs'},
    localTime, h('div', {class: 'lcd__readout'}, nextDaily, nextWeekly));
  root.querySelector('.page__head').after(schedule);
  let destroyed = false, refreshing = false;

  // "Near your keeps" playable smart crate mounted below the Daily/Weekly cards.
  const bridgeBadge = h('span', {class: 'badge', 'data-slot': 'bridge-badge'}, '—');
  const bridgeStatus = h('span', {class: 'bridges__status', 'data-slot': 'bridge-status'});
  const bridgeSyncBtn = h('button', {
    type: 'button', class: 'btn btn--small', 'data-action': 'sync-keep-bridges', hidden: true,
    onclick: () => store.actions.syncKeepBridges(),
  }, 'Sync keeps');
  const bridgeServedToggle = h('input', {
    type: 'checkbox', id: 'bridges-hide-served',
    onchange: (e) => store.actions.loadKeepBridges({silent: true, includeServed: !e.target.checked}),
  });
  const bridgeServedLabel = h('label', {class: 'bridges__toggle'}, bridgeServedToggle, ' Hide served');
  const bridgeList = h('div', {class: 'bridges__list', 'data-slot': 'bridge-list'});
  const bridgePanel = h('section', {
    id: 'keep-bridges-panel', class: 'panel bridges-panel', 'aria-labelledby': 'bridges-title',
  },
    h('header', {class: 'panel__bar'},
      h('h3', {class: 'panel__title', id: 'bridges-title'}, 'Near your keeps'),
      bridgeBadge),
    h('div', {class: 'panel__body'},
      h('div', {class: 'bridges__bar'},
        h('p', {class: 'bridges__lede'}, 'Unheard tracks sitting close to 2+ of your keeps in cosine.club space.'),
        h('div', {class: 'bridges__controls'}, bridgeStatus, bridgeSyncBtn, bridgeServedLabel)),
      bridgeList));
  wrap.after(bridgePanel);

  function alert(node, message) {
    node.textContent = message || '';
    node.hidden = !message;
  }
  async function refresh() {
    if (destroyed || refreshing) return;
    refreshing = true;
    try {
      await store.actions.loadFeeds();
      if (!destroyed) { alert(error, ''); retryWrap.hidden = true; }
    } catch (err) {
      if (!destroyed) { alert(error, `Couldn't load feeds: ${err.message}`); retryWrap.hidden = false; }
    } finally { refreshing = false; }
  }
  const retry = h('button', {type: 'button', class: 'btn btn--small', 'data-action': 'refresh-feeds',
    onclick: refresh}, 'Retry');
  const retryWrap = h('div', {class: 'feeds-retry', hidden: true}, retry);
  error.after(retryWrap);

  function loginText(message, card, yt = youtubeTarget(store.getState().ui.settings)) {
    const problem = loginProblem(message);
    if (card) card.loginProblem = problem;
    return problem ? text(problem === 'rejected' ? 'S-SET-YT-REJECTED' : 'S-FEEDS-LOGIN-MISSING', {service: yt.name}) : message;
  }
  function connectYouTube(card) {
    store.actions.openRoute({page: 'setup'}).then(() => {
      if (mounts.ytForm.hidden) mounts.ytConnect.click();
      else mounts.ytHeaders.focus();
    }).catch((err) => { if (!destroyed) alert(card.error, err.message); });
  }
  function externalLink(url, label, attrs = {}) {
    const href = safeUrl(url);
    return href ? h('a', {class: 'btn btn--yt', href, target: '_blank', rel: 'noopener', ...attrs}, label) : null;
  }

  function buildTrackRow(s, track, index, tracks, {stepId, sourceLabel, yt, canJudge = true, extraLine = null, badgeText = null}) {
    const key = trackKeyOf(track);
    const label = track.artist ? `${track.artist} - ${track.title}` : (track.title || key);
    const judgment = selectors.effectiveJudgment(s, key);
    const kept = judgment.verdict === 'keep';
    const passed = judgment.verdict === 'pass';
    const isPlaying = s.player.state === 'playing' && s.player.current?.trackKey === key;
    const isCurrent = s.player.state !== 'idle' && s.player.current?.trackKey === key;
    const playBtn = track.video_id ? h('button', {
      type: 'button',
      class: 'btn btn--small feed-act' + (isCurrent ? ' is-playing' : ''),
      'data-action': 'feed-play',
      'aria-label': `${isPlaying ? 'Pause' : 'Play'} ${label}`,
      title: isPlaying ? 'Pause' : 'Play in Digger',
      onclick: () => store.actions.playTrackList(tracks, index, {sourceLabel, route: {page: 'feeds'}, stepId}),
    }, isPlaying ? '❚❚' : '▶') : null;

    const actions = h('div', {class: 'pick__actions feed-row__actions'});
    if (track.source) actions.append(h('span', {class: 'src-tag src-tag--' + track.source}, track.source));
    if (badgeText) actions.append(h('span', {class: 'badge badge--muted'}, badgeText));
    if (playBtn) actions.append(playBtn);
    if (canJudge && stepId) {
      actions.append(
        h('button', {
          type: 'button',
          class: 'btn btn--small feed-act' + (kept ? ' is-kept' : ''),
          'data-action': 'feed-keep',
          'aria-pressed': String(kept),
          title: kept ? 'Undo keep' : 'Keep track',
          onclick: () => store.actions.judge({trackKey: key, stepId, verdict: 'keep', mode: 'toggle', label}),
        }, kept ? 'Kept' : 'Keep'),
        h('button', {
          type: 'button',
          class: 'btn btn--small feed-act' + (passed ? ' is-passed' : ''),
          'data-action': 'feed-pass',
          'aria-pressed': String(passed),
          title: passed ? 'Undo pass' : 'Pass track',
          onclick: () => store.actions.judge({trackKey: key, stepId, verdict: 'pass', mode: 'toggle', label}),
        }, passed ? 'Passed' : 'Pass'),
      );
    }
    if (track.artist) {
      actions.append(h('button', {
        type: 'button',
        class: 'btn btn--small feed-act' + (track.muted ? ' is-muted' : ''),
        'data-action': 'feed-mute',
        disabled: !!track.muted,
        title: track.muted ? `${track.artist} is muted` : `Mute artist ${track.artist}`,
        onclick: () => store.actions.muteLead({leadType: 'artist', leadValue: track.artist}),
      }, track.muted ? 'Muted' : 'Mute'));
    }
    actions.append(h('button', {
      type: 'button',
      class: 'btn btn--small feed-act',
      'data-action': 'feed-dig',
      title: `Start a dig from ${label}`,
      onclick: () => store.actions.openNewDig({chips: [trackPointOf(track)]}),
    }, 'Dig →'));
    const ext = externalLink(track.youtube_url || (track.video_id ? yt.watchUrl(track.video_id) : null), `▶ ${yt.short}`, {
      class: 'btn btn--small btn--yt feed-act',
      'aria-label': `Open ${label} in ${yt.name}`,
    });
    if (ext) actions.append(ext);
    else if (!track.video_id) actions.append(h('span', {class: 'pick__noyt', title: `No ${yt.name} match`}, 'No YT'));

    const metaParts = [
      track.max_sim != null && `SIM ${Number(track.max_sim).toFixed(2)}`,
      track.hop > 0 && `HOP ${track.hop}`,
      track.label && `LABEL ${track.label}`,
    ].filter(Boolean);
    return h('li', {
      class: 'pick feed-pick' + (kept ? ' is-kept' : '') + (passed ? ' is-passed' : '') + (isCurrent ? ' is-playing' : ''),
      'data-track-id': track.id || key,
      'data-track-key': key,
    },
      h('span', {class: 'pick__n', 'aria-hidden': 'true'}, String(index + 1).padStart(2, '0')),
      h('div', {class: 'pick__main'},
        h('p', {class: 'pick__title'}, h('b', {}, track.artist || 'Unknown artist'), ' - ', track.title || 'Untitled'),
        (extraLine || track.why) && h('p', {class: 'pick__why'}, extraLine || track.why),
        metaParts.length > 0 && h('p', {class: 'pick__meta'}, metaParts.join(' · '))),
      actions);
  }

  function anchorsBlock(anchors, dropped) {
    const list = Array.isArray(anchors) ? anchors : [];
    const dropObj = dropped && typeof dropped === 'object' ? dropped : {};
    const dropParts = Object.entries(dropObj).filter(([, v]) => Number(v) > 0).map(([k, v]) => `${v} ${k}`);
    if (!list.length && !dropParts.length) return null;
    const keepAnchors = list.filter((a) => a.source === 'keep');
    const libAnchors = list.filter((a) => a.source !== 'keep');
    const summaryText = `Anchors & filtering (${keepAnchors.length} keep · ${libAnchors.length} library${dropParts.length ? ' · ' + dropParts.join(', ') + ' dropped' : ''})`;
    return h('details', {class: 'plcard__details'},
      h('summary', {class: 'plcard__details-summary'}, summaryText),
      h('div', {class: 'plcard__details-body'},
        list.length > 0 && h('ul', {class: 'plcard__anchors'}, list.map((a) =>
          h('li', {},
            h('span', {class: 'src-tag src-tag--' + (a.source === 'keep' ? 'keep' : 'similar')}, a.source || 'library'),
            ' ',
            h('b', {}, a.artist || ''),
            a.title ? ` - ${a.title}` : '',
            a.weight != null ? ` (${Number(a.weight).toFixed(1)})` : ''))),
        dropParts.length > 0 && h('p', {class: 'plcard__dropped'}, 'Filtered out: ' + dropParts.join(' · '))));
  }

  function renderRunView(s, card, {tracks, sources, anchors, dropped, warnings, status, subtitle, playlistUrl, stepId, canJudge, yt}) {
    const mix = sourceMixText(sources, tracks);
    const openBtn = playlistUrl ? externalLink(playlistUrl, '▶ Open', {class: 'btn btn--small btn--yt'}) : null;
    card.result.replaceChildren(...[
      h('div', {class: 'plcard__summary'},
        status && h('span', {class: 'badge badge--' + status.tone}, status.label),
        h('span', {}, `${tracks.length} track${tracks.length === 1 ? '' : 's'}${subtitle ? ' · ' + subtitle : ''}`),
        mix && h('span', {class: 'plcard__mix'}, mix),
        openBtn),
      status?.error && h('div', {class: 'alert', role: 'alert'}, loginText(status.error, card, yt)),
      status?.warning && h('div', {class: 'alert alert--warn', role: 'status'}, status.warning),
      ...(warnings || []).map((warning) => h('div', {class: 'alert alert--warn'}, warning)),
      anchorsBlock(anchors, dropped),
      tracks.length ? h('ol', {class: 'picks plcard__tracks', 'aria-label': `${card.spec.title} tracks`},
        tracks.map((track, index) => buildTrackRow(s, track, index, tracks, {
          stepId, sourceLabel: card.spec.title, yt, canJudge,
        }))) : h('p', {class: 'empty-note'}, status?.empty || 'No tracks came back.'),
    ].filter(Boolean));
    card.result.hidden = false;
  }

  function renderResult(s, card, result, yt = youtubeTarget(s.ui.settings)) {
    const dryRun = card.el.dataset.dryRun === 'true', status = outcome(result, dryRun, yt);
    const tracks = Array.isArray(result.tracks) ? result.tracks : [], report = result.export;
    const counts = !dryRun && report ? exportCounts(report) : [];
    if (!dryRun && Array.isArray(report?.added)) counts.unshift(
      `${report.added.length}${Array.isArray(report.requested) ? '/' + report.requested.length : ''} in playlist`);
    const subtitle = [result.date, counts.join(' · ')].filter(Boolean).join(' · ');
    const stepId = !dryRun && result.feed_run_id ? `feed:${result.feed_run_id}` : null;
    renderRunView(s, card, {
      tracks,
      sources: result.sources,
      anchors: result.anchors,
      dropped: result.dropped,
      warnings: result.warnings,
      status,
      subtitle,
      playlistUrl: !dryRun ? (result.playlist_url || report?.playlist_url) : null,
      stepId,
      canJudge: !!stepId,
      yt,
    });
    return status;
  }

  function renderPersistedRun(s, card, latestRun, yt) {
    const tracks = Array.isArray(latestRun?.tracks) ? latestRun.tracks : [];
    if (!tracks.length) {
      card.result.hidden = true;
      return;
    }
    const subtitle = latestRun.ran_at ? lastWhen(latestRun.ran_at) : '';
    renderRunView(s, card, {
      tracks,
      sources: latestRun.sources,
      anchors: latestRun.anchors,
      dropped: latestRun.dropped,
      warnings: latestRun.warnings,
      status: {tone: 'ok', label: 'Latest run'},
      subtitle,
      playlistUrl: latestRun.playlist_url,
      stepId: `feed:${latestRun.id}`,
      canJudge: true,
      yt,
    });
  }

  function renderBridges(s, yt) {
    const b = s.ui.keepBridges || {};
    const items = Array.isArray(b.items) ? b.items : [];
    bridgeServedToggle.checked = b.includeServed === false;
    bridgeBadge.className = 'badge' + (items.length ? ' badge--ok' : '');
    bridgeBadge.textContent = b.status === 'loading' ? 'Loading…' : `${items.length} track${items.length === 1 ? '' : 's'}`;
    if (b.keeps_total > 0) {
      bridgeStatus.textContent = b.keeps_uncached > 0
        ? `${b.keeps_cached}/${b.keeps_total} keeps cached`
        : `${b.keeps_cached} keeps cached`;
    } else {
      bridgeStatus.textContent = 'Keep tracks in digs or feeds to unlock bridges';
    }
    bridgeSyncBtn.hidden = !(b.keeps_uncached > 0);
    bridgeSyncBtn.disabled = !!b.syncing || s.ui.server !== 'up';
    bridgeSyncBtn.textContent = b.syncing ? 'Syncing…' : `Sync ${b.keeps_uncached} keep${b.keeps_uncached === 1 ? '' : 's'}`;

    const renderKey = JSON.stringify([
      b.status, b.error, b.includeServed, b.keeps_cached, b.keeps_uncached,
      items.map((it) => [it.track_key, selectors.effectiveJudgment(s, it.track_key).verdict,
        s.player.state, s.player.current?.trackKey === it.track_key, it.already_served]),
      yt.short,
    ]);
    if (bridgePanel.dataset.renderKey === renderKey) return;
    bridgePanel.dataset.renderKey = renderKey;

    if (b.error) {
      bridgeList.replaceChildren(h('div', {class: 'alert', role: 'alert'}, `Couldn't load bridges: ${b.error}`));
      return;
    }
    if (b.status === 'loading' && !items.length) {
      bridgeList.replaceChildren(h('p', {class: 'empty-note'}, 'Finding tracks near your keeps…'));
      return;
    }
    if (!items.length) {
      const msg = b.keeps_total < 2
        ? 'Keep at least 2 tracks to discover unheard bridges between them.'
        : b.keeps_uncached > 0
          ? 'No shared bridges cached yet. Click Sync to check cosine.club neighbors for your keeps.'
          : 'No unheard tracks currently bridge 2+ of your keeps.';
      bridgeList.replaceChildren(h('p', {class: 'empty-note'}, msg));
      return;
    }
    const list = h('ol', {class: 'picks bridges__tracks', 'aria-label': 'Tracks near your keeps'},
      items.map((item, index) => {
        const matched = (item.matched_keeps || []).slice(0, 3)
          .map((m) => `${m.title || m.artist} (${Number(m.sim).toFixed(2)})`).join(', ');
        const extra = `Near ${item.keeps_matched} keeps: ${matched}`;
        return buildTrackRow(s, item, index, items, {
          stepId: 'bridge',
          sourceLabel: 'Near your keeps',
          yt,
          canJudge: true,
          extraLine: extra,
          badgeText: item.already_served ? 'Served' : null,
        });
      }));
    bridgeList.replaceChildren(list);
  }

  function logLine(card, message, isError = false) {
    card.log.hidden = false;
    card.log.append(h('li', {class: isError ? 'is-err' : ''}, message));
    card.log.scrollTop = card.log.scrollHeight;
  }
  async function run(card, dryRun) {
    const s = store.getState(), feed = selectors.feedState(s, card.spec.kind), yt = youtubeTarget(s.ui.settings);
    if (s.ui.server !== 'up' || card.el.dataset.submitting === 'true' ||
        feed?.state === 'running' || feed?.last_run?.status === 'running') return;
    card.el.dataset.submitting = 'true';
    card.el.dataset.dryRun = String(dryRun);
    card.log.replaceChildren();
    card.progress = null;
    card.result.hidden = true;
    card.liveResult = null;
    card.renderKey = null;
    card.loginProblem = null;
    alert(card.error, '');
    logLine(card, dryRun ? `Dry run: planning without writing to ${yt.name}` : 'Run: planning and writing the playlist');
    render(s);
    try {
      await store.actions.runFeed(card.spec.kind, {dryRun});
    } catch (err) {
      if (!destroyed) { const shown = loginText(err.message, card, yt); alert(card.error, shown); logLine(card, shown, true); }
    } finally {
      if (!destroyed) { delete card.el.dataset.submitting; render(store.getState()); }
    }
  }
  function buildCard(spec) {
    const card = {spec, jobId: null, progress: null, terminal: null, linkUrl: null, loginProblem: null, liveResult: null, renderKey: null};
    card.badge = h('span', {class: 'badge', 'data-slot': 'badge'}, 'Loading…');
    card.size = h('div', {class: 'plcard__size', 'data-slot': 'size'});
    card.next = h('div', {class: 'plcard__next', 'data-slot': 'next'});
    card.when = h('div', {class: 'plcard__when', 'data-slot': 'when'});
    card.time = h('span', {class: 'plcard__time', 'data-slot': 'time'});
    card.detail = h('p', {class: 'plcard__detail', 'data-slot': 'detail'});
    card.link = h('span', {'data-slot': 'link'}, 'No playlist yet');
    card.run = h('button', {class: 'btn btn--go', type: 'button', 'data-action': 'run-feed', 'data-slot': 'run',
      onclick: () => run(card, false)}, 'Run now');
    card.connect = h('button', {class: 'btn btn--go', type: 'button', 'data-action': 'connect-youtube', 'data-slot': 'connect',
      hidden: true, onclick: () => connectYouTube(card)}, text('S-FEEDS-CONNECT-YT', {service: youtubeTarget(store.getState().ui.settings).name}));
    card.dry = h('button', {class: 'btn', type: 'button', 'data-action': 'dry-run-feed', 'data-slot': 'dry',
      onclick: () => run(card, true)}, 'Dry run');
    card.log = h('ol', {class: 'log log--compact', 'data-slot': 'log', 'aria-label': `${spec.title} progress`, hidden: true});
    card.error = h('div', {class: 'alert', role: 'alert', 'data-slot': 'error', hidden: true});
    card.result = h('div', {class: 'plcard__result', 'data-slot': 'result', hidden: true});
    card.el = h('section', {class: 'panel plcard', 'data-feed-kind': spec.kind, 'aria-labelledby': `pl-${spec.kind}-title`},
      h('header', {class: 'panel__bar'}, h('h3', {class: 'panel__title', id: `pl-${spec.kind}-title`}, spec.title), card.badge),
      h('div', {class: 'panel__body'},
        h('div', {class: 'plcard__screen'}, card.size, card.next, card.when),
        h('div', {class: 'plcard__last'}, h('div', {class: 'plcard__last-top'},
          h('span', {class: 'field__label'}, 'Last run'), card.time), card.detail),
        h('div', {class: 'plcard__actions'}, card.link, card.connect, card.run, card.dry), card.log, card.error, card.result));
    return card;
  }
  const cards = kinds.map(buildCard);
  wrap.replaceChildren(...cards.map((card) => card.el));

  function render(s) {
    if (destroyed) return;
    if (s.ui.route.page === 'feeds' && !selectors.feedState(s, 'daily') && error.hidden &&
        (s.ui.server === 'down' || s.ui.toast?.error)) {
      alert(error, s.ui.toast?.message || "Couldn't load feeds. Reconnect to the local server, then retry.");
    }
    const feeds = kinds.map(({kind}) => selectors.feedState(s, kind));
    const scheduled = feeds.some((feed) => feed?.scheduled === true);
    const latest = feeds.map((feed) => feed?.last_run?.finished_at).filter(dateOf)
      .sort((a, b) => dateOf(b) - dateOf(a))[0];
    const yt = youtubeTarget(s.ui.settings);
    lede.textContent = text(scheduled ? 'S-FEEDS-LEDE' : 'S-FEEDS-LEDE-START', {service: yt.name});
    how.hidden = scheduled;
    lastRun.hidden = scheduled || !feeds.every(Boolean);
    lastRun.textContent = text('S-FEEDS-LAST', {when: latest ? lastWhen(latest) : text('S-FEEDS-LAST-NONE')});
    localTime.textContent = text('S-FEEDS-CLOCK', {'HH:MM': timeOf(new Date())});
    schedule.setAttribute('aria-label', scheduled ? 'Local time and next feed runs' : 'Local time');
    nextDaily.hidden = nextWeekly.hidden = !scheduled;
    nextDaily.textContent = scheduled ? text('S-FEEDS-NEXT-DAILY', {'DDD HH:MM': nextWhen(feeds[0]?.next_run)}) : '';
    nextWeekly.textContent = scheduled ? text('S-FEEDS-NEXT-WEEKLY', {'DDD HH:MM': nextWhen(feeds[1]?.next_run)}) : '';
    retryWrap.hidden = error.hidden;
    const youtube = s.ui.settings?.youtube;
    const needsLogin = !!youtube && (!youtube.saved || youtube.checked === 'rejected');
    for (const card of cards) {
      const feed = selectors.feedState(s, card.spec.kind), last = feed?.last_run;
      const size = s.ui.settings?.[card.spec.sizeKey] ?? '—';
      if (card.size.dataset.value !== String(size)) {
        card.size.dataset.value = String(size); card.size.replaceChildren(String(size), h('small', {}, 'TRK'));
      }
      card.next.hidden = card.when.hidden = !scheduled;
      card.next.textContent = !scheduled ? '' : dateOf(feed?.next_run) ? 'NEXT ' + nextWhen(feed.next_run) : 'NEXT —';
      card.when.textContent = !scheduled ? '' : dateOf(feed?.next_run) ? relative(feed.next_run).toUpperCase() :
        feed ? 'NOT SCHEDULED' : 'SCHEDULE UNAVAILABLE';
      const [tone, label] = last ? badges[last.status] || ['', last.status || 'unknown'] :
        ['', feed ? 'Never run' : error.hidden ? 'Loading…' : 'Unavailable'];
      card.badge.className = 'badge' + (tone ? ' badge--' + tone : ''); card.badge.textContent = label;
      card.time.textContent = last ? lastWhen(last.finished_at) : feed ? 'never' : '—';
      card.detail.textContent = last?.detail ? loginText(last.detail, null, yt) :
        feed && !last ? scheduled ? 'No run yet. Run now, or wait for the schedule.' : text('S-FEEDS-NO-RUN') : '';
      const url = safeUrl(feed?.playlist_url), linkKey = `${url || ''}|${yt.short}`;
      if (linkKey !== card.linkUrl) {
        card.linkUrl = linkKey;
        card.link.replaceChildren(externalLink(url, `▶ Open in ${yt.short}`) || h('span', {class: 'plcard__time'}, 'No playlist yet'));
      }
      const pending = card.el.dataset.submitting === 'true' || feed?.state === 'running' || last?.status === 'running';
      const disabled = pending || s.ui.server !== 'up';
      for (const button of [card.run, card.dry]) {
        button.disabled = disabled;
        button.title = disabled ? pending ? 'A run is already going; it will finish on its own.' : 'Reconnect to the local server to run a feed.' : '';
      }
      const refused = card.loginProblem || (last?.status === 'error' ? loginProblem(last.detail) : null);
      card.run.hidden = needsLogin;
      card.connect.textContent = text('S-FEEDS-CONNECT-YT', {service: yt.name});
      card.connect.hidden = !needsLogin && !refused;
      card.connect.className = 'btn' + (needsLogin ? ' btn--go' : '');
      card.el.setAttribute('aria-busy', String(!!pending));

      if (feed?.job_id) {
        if (card.jobId !== feed.job_id) {
          card.jobId = feed.job_id; card.terminal = null; card.progress = feed.progress?.message ?? null;
          card.liveResult = null; card.renderKey = null;
          card.result.hidden = true; alert(card.error, '');
        }
        const message = feed.progress?.message;
        if (message && message !== card.progress) { card.progress = message; logLine(card, message); }
        if (['done', 'error'].includes(feed.state) && card.terminal !== feed.job_id) {
          card.terminal = feed.job_id;
          if (feed.state === 'error') {
            const shown = loginText(feed.error, card, yt); alert(card.error, shown); logLine(card, shown, true);
          } else {
            card.liveResult = feed.result || {};
            const status = renderResult(s, card, card.liveResult, yt);
            logLine(card, `${card.spec.title}: ${status.label}, ${card.liveResult?.tracks?.length || 0} tracks`);
          }
          refresh();
        }
      }

      // Render either the active dry-run/session result or the persisted latest_run.
      if (!pending) {
        if (card.liveResult && card.el.dataset.dryRun === 'true') {
          const tracks = Array.isArray(card.liveResult.tracks) ? card.liveResult.tracks : [];
          const rk = JSON.stringify(['dry', card.jobId, s.player.state, s.player.current?.trackKey, yt.short, tracks.length]);
          if (card.renderKey !== rk) {
            card.renderKey = rk;
            renderResult(s, card, card.liveResult, yt);
          }
        } else if (feed?.latest_run?.tracks?.length) {
          const lr = feed.latest_run;
          const rk = JSON.stringify([
            'persisted', lr.id, lr.ran_at, s.player.state, s.player.current?.trackKey, yt.short,
            lr.tracks.map((t) => [t.track_key, selectors.effectiveJudgment(s, t.track_key).verdict, t.muted]),
          ]);
          if (card.renderKey !== rk) {
            card.renderKey = rk;
            renderPersistedRun(s, card, lr, yt);
          }
        }
      }
    }
    renderBridges(s, yt);
  }
  const unsubscribe = store.subscribe(render);
  render(store.getState());
  const clockTimer = clock.setInterval(() => render(store.getState()), 1000);
  const refreshTimer = clock.setInterval(() => {
    if (store.getState().ui.route.page === 'feeds') refresh();
  }, 15000);
  return {destroy() {
    destroyed = true; unsubscribe(); clock.clearInterval(clockTimer); clock.clearInterval(refreshTimer);
    wrap.removeEventListener('click', suppressRepeatedClick, true);
    schedule.remove(); retryWrap.remove(); bridgePanel.remove(); wrap.replaceChildren();
  }};
}
