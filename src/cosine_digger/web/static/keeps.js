import {formatRoute} from './state.js';

const sortOptions = [
  ['newest', 'Newest kept'], ['oldest', 'Oldest kept'], ['artist', 'Artist A–Z'], ['seen', 'Most seen'],
];

const byArtist = (a, b) => String(a.artist || '').toLocaleLowerCase().localeCompare(String(b.artist || '').toLocaleLowerCase()) ||
  String(a.title || '').toLocaleLowerCase().localeCompare(String(b.title || '').toLocaleLowerCase());
const newestFirst = (a, b) => String(b.kept_at || '').localeCompare(String(a.kept_at || '')) || byArtist(a, b);

function keepHaystack(keep) {
  return [keep.artist, keep.title, keep.year, ...(Array.isArray(keep.styles) ? keep.styles : []),
    keep.kept_in?.dig_name, ...(keep.step_recurrence || []).map((item) => item.dig_name)]
    .filter((value) => value != null).join(' ').toLocaleLowerCase();
}

function originNode(keep, h) {
  const info = keep.kept_in || {};
  if (info.source === 'gui' && info.dig_id && info.step_id) {
    return h('a', {className: 'keep-card__origin keep-card__origin--link',
      href: formatRoute({page: 'dig', digId: info.dig_id, stepId: info.step_id, view: 'list'})},
      `Kept in ${info.dig_name || 'this dig'} · step ${info.step_number ?? '—'}`);
  }
  return h('span', {className: 'keep-card__origin keep-card__origin--legacy'}, 'Kept previously');
}

function keepName(keep) {
  const artist = String(keep.artist || '').trim() || 'Unknown artist';
  const title = String(keep.title || '').trim() || 'Untitled track';
  return `${artist} — ${title}`;
}

function signalsNode(keep, h) {
  const signals = [];
  const seen = Number(keep.seen_dig_count) || 0;
  if (seen > 1) signals.push(h('span', {className: 'keep-card__signal keep-card__signal--digs'},
    `SEEN IN ${seen} DIGS`));
  for (const item of keep.step_recurrence || []) {
    if (Number(item.steps) > 1) signals.push(h('span', {className: 'keep-card__signal keep-card__signal--steps'},
      `${item.steps} STEPS IN ${item.dig_name || 'this dig'}`));
  }
  return signals.length ? h('div', {className: 'keep-card__signals'}, ...signals) : null;
}

/** Keeps shelf: every effective keep, where it came from, and the way back in. */
export function mountKeeps(root, {store, h}) {
  const count = h('span', {className: 'library-count', id: 'keeps-count'});
  const connectionsToggle = h('button', {type: 'button', className: 'btn btn--small keeps-connections-toggle',
    id: 'keeps-connections-toggle', 'aria-expanded': 'false', 'aria-controls': 'keeps-connections',
    title: 'Show keeps that recur together'}, 'Connections');
  const search = h('input', {className: 'input library-search', id: 'keeps-search', type: 'search',
    placeholder: 'Search keeps', 'aria-label': 'Search keeps', autocomplete: 'off', spellcheck: 'false'});
  const sort = h('select', {className: 'input library-sort', id: 'keeps-sort', 'aria-label': 'Sort keeps'},
    ...sortOptions.map(([value, label]) => h('option', {value}, label)));
  sort.value = 'newest';
  const body = h('div', {className: 'library-body', id: 'keeps-body'});
  const connections = h('section', {className: 'connections-panel', id: 'keeps-connections',
    'aria-labelledby': 'keeps-connections-title', hidden: true});
  root.replaceChildren(h('div', {className: 'page library-page'},
    h('header', {className: 'page__head library-head'},
      h('div', {className: 'library-heading'},
        h('p', {className: 'library-eyebrow'}, 'Library / keeps'),
        h('div', {className: 'library-title-line'},
          h('h2', {className: 'page__title', id: 'keeps-heading'}, 'Keeps'), count, connectionsToggle),
        h('p', {className: 'page__lead keeps-lede'}, 'More like this, in later digs and both feeds.'),
        h('p', {className: 'keeps-helper'}, 'Every keep, where you kept it, and what it changes.')),
      h('div', {className: 'library-controls', role: 'search', 'aria-label': 'Search and sort keeps'},
        search, sort)),
    h('div', {className: 'keeps-meaning', id: 'keeps-meaning', role: 'note'},
      h('span', {className: 'keeps-meaning__star', 'aria-hidden': 'true'}, '★'),
      h('p', {}, h('strong', {}, 'Keeping means “look for more like this.”'),
        ' It steers future picks and feeds Digger Daily and Weekly. ',
        h('span', {className: 'keeps-meaning__muted'}, 'Passing asks Digger to leave that track out.'))),
    connections,
    body));

  let lastItems, lastStatus, lastError, lastQuery, lastSort;
  let connectionsOpen = false, lastConnectionsState = null;
  const selectedByCluster = new Map();

  function clusterIdentity(cluster) {
    return [...(cluster.track_keys || [])].sort().join('\u0001');
  }

  function selectedFor(cluster) {
    const identity = clusterIdentity(cluster), allowed = new Set(cluster.track_keys || []);
    const selected = new Set([...(selectedByCluster.get(identity) || [])].filter((trackKey) => allowed.has(trackKey)));
    selectedByCluster.set(identity, selected);
    return selected;
  }

  function updateClusterActions(section, selected) {
    const hint = section.querySelector('.connection-cluster__selected b');
    const button = section.querySelector('.connection-cluster__dig');
    if (hint) hint.textContent = String(selected.size);
    if (button) {
      button.textContent = `Dig from these ${selected.size} keeps →`;
      button.disabled = selected.size < 2;
    }
    for (const input of section.querySelectorAll('.connection-pick__check')) {
      const locked = selected.size >= 10 && !input.checked;
      input.disabled = locked;
      input.title = locked ? 'A dig takes up to 10 seeds.' : '';
    }
  }

  function connectionDig(dig) {
    const name = String(dig.dig_name || '').trim() || 'this dig';
    if (!dig.dig_id || !dig.step_id) {
      return h('span', {className: 'connection-dig connection-dig--plain'}, name);
    }
    return h('a', {className: 'connection-dig',
      href: formatRoute({page: 'dig', digId: dig.dig_id, stepId: dig.step_id, view: 'list'})}, name);
  }

  function labelStatusNode(cluster) {
    if (cluster.label_status === 'shared') {
      const labels = (cluster.shared_labels || []).map(String).filter(Boolean);
      return h('p', {className: 'connection-cluster__labels connection-cluster__labels--shared'},
        `Shared ${labels.length === 1 ? 'label' : 'labels'}: ${labels.join(', ')}`);
    }
    if (cluster.label_status === 'none') {
      return h('p', {className: 'connection-cluster__labels connection-cluster__labels--none'}, 'No shared labels');
    }
    return h('p', {className: 'connection-cluster__labels connection-cluster__labels--unknown'},
      'Shared labels unknown — label facts are incomplete.');
  }

  function clusterNode(cluster, index) {
    const selected = selectedFor(cluster);
    const keeps = Array.isArray(cluster.keeps) ? cluster.keeps : [];
    const titleId = `keeps-connections-cluster-${index}`;
    const section = h('section', {className: 'connection-cluster', 'aria-labelledby': titleId});
    const picks = keeps.map((keep) => {
      const input = h('input', {type: 'checkbox', className: 'connection-pick__check',
        'data-track-key': keep.track_key, 'aria-label': `Select ${keepName(keep)}`,
        checked: selected.has(keep.track_key)});
      input.addEventListener('change', () => {
        const current = selectedFor(cluster);
        if (input.checked) {
          if (current.size >= 10) { input.checked = false; return; }
          current.add(keep.track_key);
        } else {
          current.delete(keep.track_key);
        }
        updateClusterActions(section, current);
      });
      const year = keep.year == null || keep.year === '' ? null : String(keep.year);
      return h('label', {className: 'connection-pick'},
        input,
        h('span', {className: 'connection-pick__identity'},
          h('span', {className: 'connection-pick__artist'}, String(keep.artist || '').trim() || 'Unknown artist'),
          h('span', {className: 'connection-pick__title'}, String(keep.title || '').trim() || 'Untitled track')),
        year && h('span', {className: 'connection-pick__year'}, year));
    });
    const sharedDigs = (cluster.digs || []).map((dig) => connectionDig(dig));
    const shared = h('p', {className: 'connection-cluster__shared'},
      h('b', {}, 'Appeared together in'), h('br'), ...sharedDigs.flatMap((node, i) => i ? [' ', node] : [node]));
    const stronger = (cluster.stronger_pairs || []).map((pair) => {
      const [first, second] = (pair.track_keys || []).map((trackKey) =>
        keeps.find((keep) => keep.track_key === trackKey) || {track_key: trackKey});
      const common = new Set((cluster.digs || []).map((dig) => dig.dig_id));
      const extra = (pair.digs || []).filter((dig) => !common.has(dig.dig_id));
      const nodes = [h('strong', {}, keepName(first)), ' and ', h('strong', {}, keepName(second)),
        ` share ${pair.dig_count} digs: the ${cluster.dig_count} above`];
      if (extra.length) {
        nodes.push(' and ');
        extra.forEach((dig, i) => {
          if (i) nodes.push(', ');
          nodes.push(connectionDig(dig));
        });
      }
      nodes.push('.');
      return h('p', {className: 'connection-cluster__fine'}, ...nodes);
    });
    const digButton = h('button', {type: 'button', className: 'btn btn--small btn--go connection-cluster__dig',
      title: 'Start a new dig with these keeps as seeds', disabled: selected.size < 2},
      `Dig from these ${selected.size} keeps →`);
    digButton.addEventListener('click', async () => {
      const current = selectedFor(cluster);
      const chips = keeps.filter((keep) => current.has(keep.track_key))
        .map((keep) => keep.point).filter(Boolean);
      if (chips.length < 2) return;
      digButton.disabled = true;
      try { await store.actions.openNewDig({chips}); }
      catch (error) { store.actions.showToast(null, {}, {message: error.message, error: true}); }
      finally { digButton.disabled = selectedFor(cluster).size < 2; }
    });
    const heading = h('div', {},
      h('p', {className: 'connection-cluster__meta'},
        `${keeps.length} ${keeps.length === 1 ? 'keep' : 'keeps'} · together in ${cluster.dig_count} ${cluster.dig_count === 1 ? 'dig' : 'digs'}`),
      h('h4', {className: 'connection-cluster__title', id: titleId},
        'They keep showing up in the same places.'));
    section.append(heading, h('div', {className: 'connection-picks'}, ...picks), shared,
      ...stronger, labelStatusNode(cluster),
      h('div', {className: 'connection-cluster__actions'},
        h('span', {className: 'connection-cluster__selected', 'aria-live': 'polite'},
          h('b', {}, String(selected.size)), ' keeps selected'),
        digButton));
    updateClusterActions(section, selected);
    return section;
  }

  function renderConnections(force = false) {
    if (!connectionsOpen) return;
    const library = store.getState().ui.library.connections;
    if (!force && lastConnectionsState === library) return;
    lastConnectionsState = library;
    if (library.status === 'loading' || library.status === 'idle') {
      connections.replaceChildren(h('p', {className: 'library-note', role: 'status'}, 'Loading connections…'));
      return;
    }
    if (library.status === 'error') {
      connections.replaceChildren(h('div', {className: 'library-note library-note--error', role: 'alert'},
        h('p', {}, 'Could not load connections.'),
        h('p', {className: 'library-error-detail'}, library.error || 'Try again.'),
        h('button', {type: 'button', className: 'btn btn--small',
          onclick: () => store.actions.loadKeepsLibrary().catch(() => {})}, 'Try again')));
      return;
    }
    const clusters = library.clusters || [], recurrences = library.recurrences || [];
    const keepCount = new Set(clusters.flatMap((cluster) => cluster.track_keys || [])).size;
    const head = h('header', {className: 'connections-panel__head'},
      h('div', {},
        h('p', {className: 'connections-eyebrow'}, 'Keeps / connections'),
        h('div', {className: 'connections-title-line'},
          h('h3', {className: 'connections-title', id: 'keeps-connections-title'}, 'Kept together'),
          h('span', {className: 'library-count', 'aria-label': `${keepCount} keeps in recurring pairs`}, String(keepCount)))),
      h('p', {className: 'connections-panel__note'},
        'Counts come from the steps that actually held these tracks. Genre tags are not a relationship.'));
    if (!clusters.length && !recurrences.length) {
      connections.replaceChildren(head, h('div', {className: 'connections-empty'},
        h('h4', {}, 'No recurring pairs yet.'),
        h('p', {}, 'Keeps connect when the same tracks turn up together in two or more digs. Keep more tracks and their shared digs will show up here.')));
      return;
    }
    const clusterColumn = h('div', {className: 'connections-clusters'},
      ...(clusters.length ? clusters.map(clusterNode) : [h('div', {className: 'connections-empty'},
        h('h4', {}, 'No shared-dig pairs yet.'),
        h('p', {}, 'Keeps that appear together in two or more digs will show up here. A keep that recurs within one dig is listed beside this panel.'))]));
    let recurrenceBody;
    if (recurrences.length) {
      recurrenceBody = h('div', {className: 'connections-recurrences__list'},
        ...recurrences.map((item) => h('p', {className: 'connection-recurrence'},
          h('strong', {}, keepName(item)), ' was picked in ',
          h('strong', {}, `${item.steps} steps`), ' of ',
          connectionDig({dig_id: item.dig_id, dig_name: item.dig_name, step_id: item.step_id}), '.')));
    } else {
      recurrenceBody = h('p', {className: 'connections-recurrences__empty'},
        'No keep recurs across multiple steps of one dig yet.');
    }
    const aside = h('aside', {className: 'connections-recurrences', 'aria-label': 'Same-dig recurrence'},
      h('p', {className: 'connections-recurrences__meta'}, 'Same dig, different kind'),
      recurrenceBody,
      h('p', {className: 'connections-recurrences__note'},
        'That is a recurrence inside one dig, not a second dig. It does not add to the cross-dig counts.'));
    connections.replaceChildren(head, h('div', {className: 'connections-layout'}, clusterColumn, aside));
  }

  function render() {
    renderConnections();
    const s = store.getState(), library = s.ui.library.keeps, items = library.items || [];
    if (lastItems === items && lastStatus === library.status && lastError === library.error &&
        lastQuery === search.value && lastSort === sort.value) return;
    lastItems = items; lastStatus = library.status; lastError = library.error;
    lastQuery = search.value; lastSort = sort.value;
    const total = items.length;
    count.textContent = library.status === 'ready' ? String(total) : '—';
    count.setAttribute('aria-label', library.status === 'ready' ?
      `${total} ${total === 1 ? 'keep' : 'keeps'}` : 'Keep count loading');
    count.title = library.status === 'ready' ? `${total} ${total === 1 ? 'keep' : 'keeps'}` : '';

    if (library.status === 'loading' || library.status === 'idle') {
      body.replaceChildren(h('p', {className: 'library-note', role: 'status'}, 'Loading keeps…'));
      return;
    }
    if (library.status === 'error') {
      body.replaceChildren(h('div', {className: 'library-note library-note--error', role: 'alert'},
        h('p', {}, 'Could not load keeps.'),
        h('p', {className: 'library-error-detail'}, library.error || 'Try again.'),
        h('button', {type: 'button', className: 'btn btn--small',
          onclick: () => store.actions.loadKeepsLibrary().catch(() => {})}, 'Try again')));
      return;
    }
    if (!total) {
      body.replaceChildren(h('section', {className: 'library-empty', 'aria-labelledby': 'keeps-empty-title'},
        h('h3', {id: 'keeps-empty-title'}, 'Nothing kept yet.'),
        h('p', {}, 'Press K on a track you want to hear more like, then come back. You can also dig from any single track on a step.'),
        h('div', {className: 'library-empty__actions'},
          h('a', {className: 'btn btn--small', href: '#digs'}, 'Browse digs →'),
          h('a', {className: 'btn btn--small', href: '#/dig/new'}, 'Start a dig →'))));
      return;
    }

    const query = search.value.trim(), lowered = query.toLocaleLowerCase();
    const matching = query ? items.filter((keep) => keepHaystack(keep).includes(lowered)) : items;
    const visible = [...matching].sort((a, b) => {
      if (sort.value === 'oldest') return String(a.kept_at || '').localeCompare(String(b.kept_at || '')) || byArtist(a, b);
      if (sort.value === 'artist') return byArtist(a, b) || newestFirst(a, b);
      if (sort.value === 'seen') return (b.seen_dig_count || 0) - (a.seen_dig_count || 0) || newestFirst(a, b);
      return newestFirst(a, b);
    });

    if (!visible.length) {
      body.replaceChildren(h('section', {className: 'library-empty', 'aria-labelledby': 'keeps-no-match-title'},
        h('h3', {id: 'keeps-no-match-title'}, `No keeps match “${query}”.`),
        h('p', {}, 'Try an artist, title, style or the name of a dig.'),
        h('button', {type: 'button', className: 'btn btn--small',
          onclick: () => { search.value = ''; search.focus(); render(); }}, 'Clear search')));
      return;
    }

    const cards = visible.map((keep) => {
      const title = String(keep.title || '').trim() || 'Untitled track';
      const artist = String(keep.artist || '').trim() || 'Unknown artist';
      const styles = [...new Set((Array.isArray(keep.styles) ? keep.styles : [])
        .map((style) => String(style).trim()).filter(Boolean))];
      const shown = styles.slice(0, 4), extra = styles.length - shown.length;
      const year = keep.year == null || keep.year === '' ? null : String(keep.year);
      const tags = styles.length ? h('ul', {className: 'keep-card__tags', 'aria-label': 'Styles'},
        ...shown.map((style) => h('li', {className: 'keep-card__tag'}, style)),
        extra ? h('li', {className: 'keep-card__tag keep-card__tag--more',
          title: styles.slice(4).join(', ')}, `+${extra}`) : null) : null;
      let digButton = null;
      if (keep.point?.point_id) {
        digButton = h('button', {type: 'button', className: 'btn btn--small btn--go keep-card__dig',
          title: 'Start a new dig with this track as its seed',
          onclick: async (event) => {
            const button = event.currentTarget;
            button.disabled = true;
            try { await store.actions.openNewDig({chips: [keep.point]}); }
            catch (error) { store.actions.showToast(null, {}, {message: error.message, error: true}); }
            finally { button.disabled = false; }
          }}, 'Dig from this keep →');
      }
      return h('article', {className: 'keep-card', 'data-track-key': keep.track_key},
        h('header', {className: 'keep-card__head'},
          h('span', {className: 'keep-card__star', 'aria-hidden': 'true'}, '★'),
          h('div', {className: 'keep-card__identity'},
            h('span', {className: 'keep-card__artist'}, artist),
            h('h3', {className: 'keep-card__title'}, title)),
          year && h('span', {className: 'keep-card__year'}, year)),
        tags,
        originNode(keep, h),
        h('div', {className: 'keep-card__footer'}, signalsNode(keep, h), digButton));
    });
    const summary = query ? h('p', {id: 'keeps-filter-count', className: 'library-filter-count', role: 'status'},
      `${visible.length} of ${total} ${total === 1 ? 'keep' : 'keeps'} match “${query}”.`) : null;
    const grid = h('div', {className: 'keeps-grid', id: 'keeps-grid'}, ...cards);
    body.replaceChildren(...(summary ? [summary, grid] : [grid]));
  }

  search.addEventListener('input', render);
  search.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && search.value) { event.preventDefault(); search.value = ''; render(); }
  });
  sort.addEventListener('change', render);
  connectionsToggle.addEventListener('click', () => {
    connectionsOpen = !connectionsOpen;
    connectionsToggle.setAttribute('aria-expanded', String(connectionsOpen));
    connections.hidden = !connectionsOpen;
    if (connectionsOpen) {
      renderConnections(true);
      connections.scrollIntoView?.({block: 'nearest'});
    }
  });
  function clearFilterForToast(event) {
    const link = event.target?.closest?.('.toast__link');
    if (!link || !(link.getAttribute('href') || '').endsWith('#keeps') || !search.value) return;
    search.value = '';
    render();
  }
  globalThis.document?.addEventListener?.('click', clearFilterForToast);
  const unsubscribe = store.subscribe(render);
  render();
  return {destroy() {
    unsubscribe();
    globalThis.document?.removeEventListener?.('click', clearFilterForToast);
    root.replaceChildren();
  }};
}
