import {formatRoute} from './state.js';
import {formatWhen} from './dom.js';

const sortOptions = [
  ['newest', 'Newest first'], ['oldest', 'Oldest first'], ['steps', 'Most steps'],
  ['kept', 'Most kept here'], ['seen', 'Most keeps seen'],
];

const newestFirst = (a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')) ||
  String(a.name || '').localeCompare(String(b.name || ''));

function stepLabel(n) { return `${n} ${n === 1 ? 'step' : 'steps'}`; }
function seenLabel(n) { return `${n} ${n === 1 ? 'keep' : 'keeps'} seen`; }
function hasStep(dig) { return !!(dig.last_step_id || dig.root_step_id); }
function dateLabel(value) { return formatWhen(value) || '—'; }

/** All digs: the latest step to pick up, then the compact library ledger. */
export function mountDigs(root, {store, h}) {
  const count = h('span', {className: 'library-count', id: 'digs-count'});
  const search = h('input', {className: 'input library-search', id: 'digs-search', type: 'search',
    placeholder: 'Search digs', 'aria-label': 'Search digs', autocomplete: 'off', spellcheck: 'false'});
  const sort = h('select', {className: 'input library-sort', id: 'digs-sort', 'aria-label': 'Sort digs'},
    ...sortOptions.map(([value, label]) => h('option', {value}, label)));
  sort.value = 'newest';
  const body = h('div', {className: 'library-body', id: 'digs-body'});
  root.replaceChildren(h('div', {className: 'page library-page'},
    h('header', {className: 'page__head library-head'},
      h('div', {className: 'library-heading'},
        h('p', {className: 'library-eyebrow'}, 'Library / digs'),
        h('div', {className: 'library-title-line'},
          h('h2', {className: 'page__title', id: 'digs-heading'}, 'All digs'), count)),
      h('div', {className: 'library-controls', role: 'search', 'aria-label': 'Search and sort digs'},
        search, sort, h('a', {className: 'btn btn--small library-new', href: '#/dig/new'}, '+ New dig'))),
    body));

  let lastItems, lastStatus, lastError, lastQuery, lastSort;
  function render() {
    const s = store.getState(), library = s.ui.library.digs, items = library.items || [];
    if (lastItems === items && lastStatus === library.status && lastError === library.error &&
        lastQuery === search.value && lastSort === sort.value) return;
    lastItems = items; lastStatus = library.status; lastError = library.error;
    lastQuery = search.value; lastSort = sort.value;
    const total = items.length;
    count.textContent = library.status === 'ready' ? String(total) : '—';
    count.setAttribute('aria-label', library.status === 'ready' ?
      `${total} ${total === 1 ? 'dig' : 'digs'}` : 'Dig count loading');
    count.title = library.status === 'ready' ? `${total} ${total === 1 ? 'dig' : 'digs'}` : '';

    if (library.status === 'loading' || library.status === 'idle') {
      body.replaceChildren(h('p', {className: 'library-note', role: 'status'}, 'Loading digs…'));
      return;
    }
    if (library.status === 'error') {
      body.replaceChildren(h('div', {className: 'library-note library-note--error', role: 'alert'},
        h('p', {}, 'Could not load digs.'),
        h('p', {className: 'library-error-detail'}, library.error || 'Try again.'),
        h('button', {type: 'button', className: 'btn btn--small',
          onclick: () => store.actions.loadDigsLibrary().catch(() => {})}, 'Try again')));
      return;
    }
    if (!total) {
      body.replaceChildren(h('section', {className: 'library-empty', 'aria-labelledby': 'digs-empty-title'},
        h('h3', {id: 'digs-empty-title'}, 'No digs yet.'),
        h('p', {}, 'Start with a track you love. Digger will find the ones that sound like it.'),
        h('a', {className: 'btn btn--small', href: '#/dig/new'}, 'Start a dig →')));
      return;
    }

    const query = search.value.trim(), lowered = query.toLowerCase();
    const matches = query ? items.filter((dig) => String(dig.name || '').toLowerCase().includes(lowered)) : items;
    const visible = [...matches].sort((a, b) => {
      if (sort.value === 'oldest') return String(a.created_at || '').localeCompare(String(b.created_at || '')) ||
        String(a.name || '').localeCompare(String(b.name || ''));
      if (sort.value === 'steps') return b.step_count - a.step_count || newestFirst(a, b);
      if (sort.value === 'kept') return b.kept_here_count - a.kept_here_count || newestFirst(a, b);
      if (sort.value === 'seen') return b.keeps_seen_count - a.keeps_seen_count || newestFirst(a, b);
      return newestFirst(a, b);
    });

    if (!visible.length) {
      body.replaceChildren(h('section', {className: 'library-empty', 'aria-labelledby': 'digs-no-match-title'},
        h('h3', {id: 'digs-no-match-title'}, `No digs match “${query}”.`),
        h('p', {}, 'Try a shorter name, or clear the search to see every dig.'),
        h('button', {type: 'button', className: 'btn btn--small',
          onclick: () => { search.value = ''; search.focus(); render(); }}, 'Clear search')));
      return;
    }

    const parts = [];
    const continueDig = [...items].filter(hasStep).sort(newestFirst)[0];
    if (!query && continueDig) {
      const stepId = continueDig.last_step_id || continueDig.root_step_id;
      const route = formatRoute({page: 'dig', digId: continueDig.id, stepId, view: 'list'});
      const stepNumber = continueDig.last_step_number ?? continueDig.step_count;
      parts.push(h('a', {className: 'continue-card', href: route, 'data-continue-id': continueDig.id},
        h('span', {className: 'continue-card__label'}, 'Continue'),
        h('span', {className: 'continue-card__main'},
          h('strong', {className: 'continue-card__name'}, continueDig.name),
          h('span', {className: 'continue-card__meta'},
            `${stepLabel(continueDig.step_count)} · ${continueDig.kept_here_count} kept here · ` +
            `${seenLabel(continueDig.keeps_seen_count)} · step ${stepNumber}`)),
        h('span', {className: 'continue-card__go', 'aria-hidden': 'true'}, 'Open →')));
    }

    const header = h('div', {className: 'digs-list__head', 'aria-hidden': 'true'},
      h('span', {}, 'Dig'), h('span', {}, 'Started'), h('span', {}, 'Steps'),
      h('span', {}, 'Kept here'), h('span', {}, 'Keeps seen'), h('span', {}));
    const rows = visible.map((dig) => {
      const when = dateLabel(dig.created_at);
      const cells = [
        h('span', {className: 'digs-name', title: dig.name}, dig.name),
        h('span', {className: 'digs-meta'}, when), h('span', {className: 'digs-meta'}, dig.step_count),
        h('span', {className: 'digs-meta' + (dig.kept_here_count ? '' : ' is-zero')}, dig.kept_here_count),
        h('span', {className: 'digs-meta' + (dig.keeps_seen_count ? '' : ' is-zero')}, dig.keeps_seen_count),
        h('span', {className: 'digs-go', 'aria-hidden': 'true'}, '→'),
      ];
      const label = `${dig.name}. Started ${when}. ${stepLabel(dig.step_count)}. ` +
        `${dig.kept_here_count} kept here. ${seenLabel(dig.keeps_seen_count)}.`;
      if (!hasStep(dig)) {
        return h('div', {className: 'digs-row digs-row--still', title: 'This dig has no steps yet.'}, ...cells);
      }
      return h('a', {className: 'digs-row', href: formatRoute({page: 'dig', digId: dig.id,
        stepId: dig.last_step_id || dig.root_step_id, view: 'list'}), 'aria-label': label,
        'data-dig-id': dig.id}, ...cells);
    });
    const list = h('div', {className: 'digs-list', id: 'digs-list'}, header, ...rows);
    const legend = h('p', {className: 'library-legend', id: 'digs-legend'},
      h('strong', {}, 'Kept here'), ' = you chose Keep in this dig. ',
      h('strong', {}, 'Keeps seen'), ' = a kept track that appears in its steps, wherever you chose it. ',
      'Legacy saves count as seen, not kept here.');
    parts.push(h('section', {className: 'digs-library', 'aria-label': 'Digs', 'aria-describedby': 'digs-legend'},
      list, legend));
    body.replaceChildren(...parts);
  }

  search.addEventListener('input', render);
  search.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && search.value) { event.preventDefault(); search.value = ''; render(); }
  });
  sort.addEventListener('change', render);
  const unsubscribe = store.subscribe(render);
  render();
  return {destroy() { unsubscribe(); root.replaceChildren(); }};
}
