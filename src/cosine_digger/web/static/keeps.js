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
  const search = h('input', {className: 'input library-search', id: 'keeps-search', type: 'search',
    placeholder: 'Search keeps', 'aria-label': 'Search keeps', autocomplete: 'off', spellcheck: 'false'});
  const sort = h('select', {className: 'input library-sort', id: 'keeps-sort', 'aria-label': 'Sort keeps'},
    ...sortOptions.map(([value, label]) => h('option', {value}, label)));
  sort.value = 'newest';
  const body = h('div', {className: 'library-body', id: 'keeps-body'});
  root.replaceChildren(h('div', {className: 'page library-page'},
    h('header', {className: 'page__head library-head'},
      h('div', {className: 'library-heading'},
        h('p', {className: 'library-eyebrow'}, 'Library / keeps'),
        h('div', {className: 'library-title-line'},
          h('h2', {className: 'page__title', id: 'keeps-heading'}, 'Keeps'), count),
        h('p', {className: 'page__lead keeps-lede'}, 'More like this, in later digs and both feeds.'),
        h('p', {className: 'keeps-helper'}, 'Every keep, where you kept it, and what it changes.')),
      h('div', {className: 'library-controls', role: 'search', 'aria-label': 'Search and sort keeps'},
        search, sort)),
    h('div', {className: 'keeps-meaning', id: 'keeps-meaning', role: 'note'},
      h('span', {className: 'keeps-meaning__star', 'aria-hidden': 'true'}, '★'),
      h('p', {}, h('strong', {}, 'Keeping means “look for more like this.”'),
        ' It steers future picks and feeds Digger Daily and Weekly. ',
        h('span', {className: 'keeps-meaning__muted'}, 'Passing asks Digger to leave that track out.'))),
    body));

  let lastItems, lastStatus, lastError, lastQuery, lastSort;
  function render() {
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
