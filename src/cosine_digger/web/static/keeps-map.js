import {formatRoute} from './state.js';
import {formatDay} from './dom.js';
import {createStage, createInspector, createLoader, keepFocus, connectedGroups, spreadApart, fitText, starPath, ring,
  disc, arrowHead, plural, trackName, artistOf, titleOf, joinNames, similarity, item, block, heading, keepSummary,
  legendItem, glyph, actionButton, playOccurrence, errorNote} from './map-kit.js';

const LAYERS = [
  ['shared_digs', 'Shared digs', 'Digs that hold two or more keeps.'],
  ['seed_lineage', 'Seed lineage', 'Steps a keep seeded, and the keeps those steps reached.'],
  ['labels_credits', 'Labels & credits', 'Discogs labels and credited people on a keep and on other picks.'],
  ['owned_library', 'Owned library', 'A keep’s label that is also on rows in your music library.'],
];
const MAX_SEEDS = 10;
const CHIP = {hw: 132, hh: 13};
const COLUMN = 300, NAME = 176;
const HALF_WIDTH = COLUMN + 24 + NAME;
const PITCH = {keep: 37, bridge: 32, group: 10};
const stepsText = (numbers) => `${numbers.length === 1 ? 'step' : 'steps'} ${numbers.join(', ')}`;
const keepId = (trackKey) => `keep:${trackKey}`;

const elsewhere = (bridge) => bridge.other_pick_count ? `also on ${plural(bridge.other_pick_count, 'other pick')}` :
  bridge.keep_count > 1 ? `on ${plural(bridge.keep_count, 'keep')}` : null;

function bridgeLine(bridge) {
  if (bridge.kind === 'dig') return [plural(bridge.keep_count, 'keep'), formatDay(bridge.created_at)].filter(Boolean).join(' · ');
  if (bridge.kind === 'lineage') return `in ${bridge.dig_name}`;
  if (bridge.recurring) return `hub in ${plural(bridge.hub_dig_count, 'dig')}`;
  return elsewhere(bridge) || 'on this keep only';
}

function keepMatches(keep, lowered) {
  if (!lowered) return true;
  const hay = [keep.artist, keep.title, keep.year, ...(keep.styles || []), ...(keep.labels || []),
    keep.kept_in?.dig_name].filter((v) => v != null).join(' ').toLocaleLowerCase();
  return hay.includes(lowered);
}

function bridgeMatches(bridge, lowered) {
  if (!lowered) return true;
  const hay = [bridge.name, bridge.dig_name, ...(bridge.other_picks || []).flatMap((p) => [p.artist, p.title])]
    .filter((v) => v != null).join(' ').toLocaleLowerCase();
  return hay.includes(lowered);
}

/**
 * Keeps Map: every effective keep beside the digs, seeded steps, labels,
 * credited people, and library matches that connect it, with 1-click Dig & Play.
 */
export function mountKeepsMap(root, shell) {
  const {store, h, api, clock} = shell;
  const stage = createStage({h, clock, store, id: 'keeps-map', title: 'Keeps & bridges',
    describe: 'A map of keeps and what connects them. Drag to pan, scroll to zoom, press 0 to fit. ' +
      'Every keep and bridge is also listed in the panel beside the map.'});
  const inspector = createInspector(h, {id: 'keeps-map-inspector', title: 'Inspector', onOverview: () => select(null)});
  const active = new Set(LAYERS.map(([id]) => id)), seeds = new Set(), toggles = new Map();
  let data = null, scene = null, selected = null, filterQuery = '', visible = false, dirty = false, destroyed = false;

  for (const [id, label, help] of LAYERS) {
    const count = h('span', {className: 'kmap-toggle__count'}, '—');
    const button = h('button', {type: 'button', className: 'chip-btn kmap-toggle', 'aria-pressed': 'true',
      'data-layer': id, title: help}, h('span', {className: `kmap-swatch kmap-swatch--${id}`, 'aria-hidden': 'true'}),
      label, count);
    button.addEventListener('click', () => {
      if (active.has(id)) active.delete(id); else active.add(id);
      button.setAttribute('aria-pressed', String(active.has(id)));
      if (selected && scene && !isShown(scene.nodes.get(selected)) && scene.nodes.get(selected)?.kind !== 'keep') selected = null;
      refresh(true);
    });
    toggles.set(id, {button, count});
    stage.controls.append(button);
  }
  stage.legend.append(legendItem(h, 'keep', 'keep'), legendItem(h, 'dig', 'shared dig'),
    legendItem(h, 'lineage', 'seeded step'), legendItem(h, 'label', 'label'), legendItem(h, 'person', 'person'),
    legendItem(h, 'owned', 'label you own'),
    h('span', {className: 'kmap-legend__item'}, h('span', {className: 'kmap-line kmap-line--strong', 'aria-hidden': 'true'}), 'shares 2+ digs'),
    h('span', {className: 'kmap-legend__item'}, h('span', {className: 'kmap-line kmap-line--weak', 'aria-hidden': 'true'}), 'shares 1 dig'));
  stage.footer.hidden = false;
  stage.footer.classList.add('kmap-tray');
  inspector.foot.hidden = false;
  const pane = h('div', {className: 'kmap-pane'}, stage.root, inspector.root);
  root.replaceChildren(pane);

  function matchedIds() {
    const q = filterQuery.trim().toLocaleLowerCase();
    if (!q || !scene) return null;
    const ids = new Set();
    for (const node of scene.nodes.values()) {
      if (node.kind === 'keep' && keepMatches(node.keep, q)) {
        ids.add(node.id);
        for (const link of node.links) ids.add(link.bridge.id);
      } else if (node.kind !== 'keep' && bridgeMatches(node.bridge, q)) {
        ids.add(node.id);
        for (const link of node.links) ids.add(link.keep.id);
      }
    }
    return ids;
  }

  const linkShown = (link, filter = null) => link.edge.layers.some((layer) => active.has(layer)) &&
    (!filter || (filter.has(link.keep.id) && filter.has(link.bridge.id)));
  const isShown = (node, filter = matchedIds()) => {
    if (!node) return false;
    if (filter && !filter.has(node.id)) return false;
    return node.kind === 'keep' ? node.links.some((link) => linkShown(link, filter)) :
      node.bridge.layers.some((layer) => active.has(layer));
  };
  const shownNodes = () => {
    if (!scene) return [];
    const filter = matchedIds();
    return [...scene.nodes.values()].filter((node) => isShown(node, filter));
  };
  const keepOf = (trackKey) => scene?.nodes.get(keepId(trackKey))?.keep;

  function build(next) {
    data = next;
    const nodes = new Map(), links = [];
    const nameFont = stage.font('body', 12), lineFont = stage.font('body', 10.5);
    for (const keep of data.keeps) nodes.set(keepId(keep.track_key),
      {id: keepId(keep.track_key), kind: 'keep', column: 'keep', keep, links: [], x: 0, y: 0});
    for (const bridge of data.bridges) {
      const line = bridgeLine(bridge);
      nodes.set(bridge.id, {id: bridge.id, kind: bridge.kind, bridge, links: [], x: 0, y: 0, line,
        column: bridge.kind === 'dig' || bridge.kind === 'lineage' ? 'left' : 'right',
        nameWidth: Math.max(stage.measure(bridge.name, nameFont, NAME), stage.measure(line, lineFont, NAME),
          bridge.owned ? Math.min(NAME, stage.measure(`${bridge.owned.count} rows in your library`, lineFont, NAME) + 12) : 0)});
    }
    for (const edge of data.edges) {
      const keep = nodes.get(keepId(edge.keep)), bridge = nodes.get(edge.bridge);
      if (!keep || !bridge) continue;
      const link = {edge, keep, bridge, port: 0};
      links.push(link); keep.links.push(link); bridge.links.push(link);
    }
    const placed = [...nodes.values()].filter((node) => node.links.length);
    const groups = connectedGroups(placed, links.map((link) => ({source: link.keep.id, target: link.bridge.id})));
    groups.forEach((group, index) => { for (const node of group) node.group = index; });
    const ordered = groups.flat(), far = (node, link) => node.kind === 'keep' ? link.bridge : link.keep;
    const columns = {keep: [], left: [], right: []};
    for (const node of ordered) columns[node.column].push(node);
    const rank = new Map();
    const setRanks = (list) => list.forEach((node, index) => rank.set(node.id, index / Math.max(1, list.length - 1)));
    const sweep = (list) => {
      const pull = new Map(list.map((node) => [node.id,
        node.links.reduce((sum, link) => sum + rank.get(far(node, link).id), 0) / node.links.length]));
      list.sort((a, b) => a.group - b.group || pull.get(a.id) - pull.get(b.id) || (a.id < b.id ? -1 : 1));
      setRanks(list);
    };
    Object.values(columns).forEach(setRanks);
    for (let pass = 0; pass < 8; pass++) { sweep(columns.left); sweep(columns.right); sweep(columns.keep); }
    let y = 0;
    columns.keep.forEach((node, index) => {
      if (index) y += PITCH.keep + (node.group !== columns.keep[index - 1].group ? PITCH.group : 0);
      node.y = y;
    });
    for (const node of columns.keep) node.y -= y / 2;
    for (const [side, x] of [['left', -COLUMN], ['right', COLUMN]]) {
      const list = columns[side];
      for (const node of list) node.want = node.links.reduce((sum, link) => sum + link.keep.y, 0) / node.links.length;
      list.sort((a, b) => a.want - b.want || (a.id < b.id ? -1 : 1));
      const rows = spreadApart(list.map((node) => node.want), PITCH.bridge);
      list.forEach((node, index) => { node.x = x; node.y = rows[index]; });
    }
    for (const keep of columns.keep) for (const side of ['left', 'right']) {
      const own = keep.links.filter((link) => link.bridge.column === side).sort((a, b) => a.bridge.y - b.bridge.y);
      const step = Math.min(4.5, 18 / Math.max(1, own.length - 1));
      own.forEach((link, index) => { link.port = (index - (own.length - 1) / 2) * step; });
    }
    const loose = [...nodes.values()].filter((node) => node.kind !== 'keep' && !node.links.length)
      .sort((a, b) => b.bridge.hub_dig_count - a.bridge.hub_dig_count || a.bridge.name.localeCompare(b.bridge.name));
    const top = Math.min(0, ...placed.map((node) => node.y)) - 16, bottom = Math.max(0, ...placed.map((node) => node.y)) + 16;
    loose.forEach((node, index) => {
      node.loose = true;
      node.x = -HALF_WIDTH + 14 + index * (2 * HALF_WIDTH - 8) / Math.max(1, loose.length);
      node.y = bottom + 48;
    });
    for (const node of nodes.values()) {
      node.box = node.kind === 'keep' ? {x0: -CHIP.hw, x1: CHIP.hw, y0: node.y - CHIP.hh, y1: node.y + CHIP.hh} :
        node.column === 'left' ? {x0: node.x - 24 - node.nameWidth, x1: node.x + 16, y0: node.y - 16, y1: node.y + 16} :
          {x0: node.x - 16, x1: node.x + 24 + node.nameWidth, y0: node.y - 16, y1: node.y + 16};
    }
    scene = {nodes, links, loose, top, bottom};
    for (const key of [...seeds]) if (!nodes.has(keepId(key))) seeds.delete(key);
    if (selected && !nodes.has(selected)) selected = null;
    for (const layer of data.layers) toggles.get(layer.id)?.count.replaceChildren(String(layer.bridge_count));
    refresh(false);
    stage.refit(false);
  }

  function focusSet(filter) {
    const id = stage.hovered?.key || selected;
    const node = id && scene?.nodes.get(id);
    if (!node || !isShown(node, filter)) return null;
    const nodes = new Set([node.id]), links = new Set();
    for (const link of node.links.filter((l) => linkShown(l, filter))) {
      links.add(link);
      const other = node.kind === 'keep' ? link.bridge : link.keep;
      nodes.add(other.id);
      if (node.kind === 'keep') {
        for (const far of other.links.filter((l) => linkShown(l, filter))) {
          links.add(far); nodes.add(far.keep.id);
        }
      }
    }
    return {nodes, links};
  }

  function linkStyle(link) {
    const {colors} = stage, {edge, bridge} = link;
    if (bridge.kind === 'dig') return edge.strength === 'strong' ? {color: colors['--cyan'], width: 2, dash: []} :
      {color: colors['--cyan'], width: 1.25, dash: [2, 4]};
    if (bridge.kind === 'lineage') return {color: colors['--node-seed'], width: 1.25, dash: [], arrow: edge.role};
    const color = colors[bridge.kind === 'label' ? '--node-label' : '--node-person'];
    const direct = edge.layers.includes('labels_credits') && active.has('labels_credits');
    return {color, width: 1.25, dash: direct ? [] : [5, 4]};
  }

  function drawBridge(ctx, node) {
    const {colors} = stage, bridge = node.bridge, p = node;
    if (node.kind === 'dig') {
      ctx.fillStyle = colors['--panel']; disc(ctx, p, 12);
      ctx.strokeStyle = colors['--cyan']; ctx.lineWidth = 1.25; ctx.setLineDash([1, 3]); ring(ctx, p, 12); ctx.setLineDash([]);
      ctx.font = stage.font('ui', 10, 700); ctx.fillStyle = colors['--cyan'];
      ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
      ctx.fillText(String(bridge.keep_count), p.x + 0.5, p.y + 0.5);
    } else if (node.kind === 'lineage') {
      ctx.fillStyle = colors['--panel']; disc(ctx, p, 11);
      ctx.strokeStyle = colors['--node-seed']; ctx.lineWidth = 1; ring(ctx, p, 11);
      ctx.fillStyle = colors['--node-seed']; starPath(ctx, p, 5.5); ctx.fill();
    } else if (node.kind === 'label') {
      const solid = bridge.layers.includes('labels_credits') && active.has('labels_credits');
      ctx.fillStyle = colors[solid ? '--node-label' : '--panel']; ctx.fillRect(p.x - 6, p.y - 6, 12, 12);
      if (!solid) { ctx.strokeStyle = colors['--node-label']; ctx.lineWidth = 2; ctx.strokeRect(p.x - 5, p.y - 5, 10, 10); }
    } else {
      ctx.fillStyle = colors['--panel']; disc(ctx, p, 6);
      ctx.strokeStyle = colors['--node-person']; ctx.lineWidth = 2; ring(ctx, p, 6);
    }
    if (node.id === selected) { ctx.strokeStyle = colors['--mark-selected']; ctx.lineWidth = 1.5; ring(ctx, p, 17); }
  }

  function drawName(ctx, node, lit) {
    const {colors} = stage, bridge = node.bridge;
    const x = node.column === 'left' ? node.x - 24 : node.x + 24, y = node.y - 6.5;
    ctx.textAlign = node.column === 'left' ? 'right' : 'left'; ctx.textBaseline = 'middle';
    ctx.font = stage.font('body', 12); ctx.fillStyle = colors[lit ? '--white' : '--text'];
    ctx.fillText(fitText(ctx, bridge.name, NAME), x, y);
    ctx.font = stage.font('body', 10.5);
    const owned = bridge.owned && active.has('owned_library') && !node.loose;
    if (owned) {
      ctx.font = stage.font('lcd', 15);
      const value = String(bridge.owned.count), w = ctx.measureText(value).width + 7;
      ctx.fillStyle = colors['--lcd-bg']; ctx.fillRect(x, y + 7, w, 13);
      ctx.strokeStyle = colors['--lcd-dim']; ctx.lineWidth = 1; ctx.strokeRect(x + 0.5, y + 7.5, w - 1, 12);
      ctx.fillStyle = colors['--lcd']; ctx.fillText(value, x + 3.5, y + 14);
      ctx.font = stage.font('body', 10.5); ctx.fillStyle = colors['--muted'];
      ctx.fillText(fitText(ctx, 'rows in your library', NAME - w - 6), x + w + 6, y + 13.5);
    } else {
      ctx.fillStyle = colors['--muted']; ctx.fillText(fitText(ctx, node.line, NAME), x, y + 13.5);
    }
    ctx.textAlign = 'start'; ctx.textBaseline = 'alphabetic';
  }

  function drawChip(ctx, node, lit) {
    const {colors} = stage, {keep} = node, x = -CHIP.hw, y = node.y - CHIP.hh, wide = CHIP.hw * 2, tall = CHIP.hh * 2;
    const seed = seeds.has(keep.track_key), chosen = node.id === selected;
    ctx.fillStyle = colors['--panel-2']; ctx.fillRect(x, y, wide, tall);
    ctx.strokeStyle = colors[chosen ? '--mark-selected' : seed ? '--lcd' : lit ? '--text' : '--case-hi'];
    ctx.lineWidth = chosen || seed ? 1.5 : 1; ctx.strokeRect(x + 0.5, y + 0.5, wide - 1, tall - 1);
    ctx.fillStyle = colors['--mark-kept']; starPath(ctx, {x: x + 15, y: node.y}, 7); ctx.fill();
    ctx.fillStyle = colors[seed ? '--lcd' : '--panel']; ctx.fillRect(x + wide - 16, node.y - 4, 8, 8);
    ctx.strokeStyle = colors[seed ? '--lcd' : '--line']; ctx.lineWidth = 1; ctx.strokeRect(x + wide - 15.5, node.y - 3.5, 7, 7);
    const room = wide - 28 - 24;
    ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
    ctx.font = stage.font('body', 12, 600);
    const artist = fitText(ctx, artistOf(keep), room * 0.62), artistWidth = ctx.measureText(artist).width;
    ctx.fillStyle = colors[lit ? '--white' : '--text']; ctx.fillText(artist, x + 28, node.y + 0.5);
    if (room - artistWidth - 8 > 30) {
      ctx.font = stage.font('body', 11.5); ctx.fillStyle = colors['--muted'];
      ctx.fillText(fitText(ctx, titleOf(keep), room - artistWidth - 8), x + 28 + artistWidth + 8, node.y + 0.5);
    }
    ctx.textAlign = 'start'; ctx.textBaseline = 'alphabetic';
  }

  function draw(ctx) {
    if (!scene) return false;
    const {colors} = stage, camera = stage.camera, filter = matchedIds(), focus = focusSet(filter), hover = stage.hovered?.key;
    const shown = shownNodes(), dim = (alpha, on) => !focus ? alpha : on ? 1 : 0.16;
    if (!shown.length && data.keeps.length) {
      const {width, height} = stage.size;
      ctx.font = stage.font('body', 13); ctx.fillStyle = colors['--muted']; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
      ctx.fillText(filterQuery.trim() ? `No keeps or bridges match “${filterQuery.trim()}”.` :
        active.size ? 'No keep has a bridge in the layers that are on.' :
        'Every layer is off. Turn one on above to see what connects your keeps.', width / 2, height / 2);
      ctx.textAlign = 'start'; ctx.textBaseline = 'alphabetic';
      return false;
    }
    ctx.save();
    ctx.translate(camera.tx, camera.ty); ctx.scale(camera.scale, camera.scale);
    const heads = [['right', -COLUMN + 13, [['shared_digs', 'Shared digs'], ['seed_lineage', 'Seeded steps']], 'left'],
      ['left', COLUMN - 13, [['labels_credits', 'Labels & credits'], ['owned_library', 'Your library']], 'right']];
    ctx.font = stage.font('ui', 10, 700); ctx.fillStyle = colors['--muted']; ctx.textBaseline = 'bottom';
    for (const [align, x, layers, column] of heads) {
      if (!shown.some((node) => node.column === column && !node.loose)) continue;
      ctx.textAlign = align;
      ctx.fillText(layers.filter(([layer]) => active.has(layer)).map(([, label]) => label).join(' · ').toUpperCase(), x, scene.top - 10);
    }
    if (shown.some((node) => node.kind === 'keep')) { ctx.textAlign = 'center'; ctx.fillText('KEEPS', 0, scene.top - 10); }
    ctx.textAlign = 'start'; ctx.textBaseline = 'alphabetic';
    for (const link of scene.links) {
      if (!linkShown(link, filter)) continue;
      const style = linkStyle(link), side = link.bridge.column === 'left' ? -1 : 1;
      const from = {x: side * CHIP.hw, y: link.keep.y + link.port};
      const to = {x: link.bridge.x - side * (link.bridge.column === 'left' ? 13 : 10), y: link.bridge.y};
      const bend = (to.x - from.x) / 2, alpha = dim(0.8, focus?.links.has(link));
      ctx.strokeStyle = style.color; ctx.globalAlpha = alpha; ctx.lineWidth = style.width; ctx.setLineDash(style.dash);
      ctx.beginPath(); ctx.moveTo(from.x, from.y);
      ctx.bezierCurveTo(from.x + bend, from.y, to.x - bend, to.y, to.x, to.y); ctx.stroke();
      ctx.setLineDash([]); ctx.globalAlpha = 1;
      if (style.arrow === 'seed') arrowHead(ctx, {x: to.x - side * 20, y: to.y}, to, {color: style.color, alpha});
      else if (style.arrow === 'surfaced') arrowHead(ctx, {x: from.x + side * 20, y: from.y}, from, {color: style.color, alpha});
    }
    const loose = scene.loose.filter((node) => isShown(node, filter));
    if (loose.length) {
      const y = loose[0].y - 26;
      ctx.strokeStyle = colors['--line']; ctx.lineWidth = 1; ctx.setLineDash([1, 3]);
      ctx.beginPath(); ctx.moveTo(-HALF_WIDTH + 4, y); ctx.lineTo(HALF_WIDTH - 4, y); ctx.stroke(); ctx.setLineDash([]);
      ctx.font = stage.font('ui', 10, 700); ctx.fillStyle = colors['--lcd-soft']; ctx.textBaseline = 'bottom';
      ctx.fillText('RECURRING HUBS ACROSS DIGS · CLICK TO INSPECT & DIG', -HALF_WIDTH + 4, y - 4);
      ctx.textBaseline = 'alphabetic';
    }
    for (const node of shown) {
      const lit = node.id === hover || node.id === selected;
      ctx.globalAlpha = dim(node.loose ? 0.92 : 1, focus?.nodes.has(node.id));
      if (node.kind === 'keep') drawChip(ctx, node, lit);
      else { drawBridge(ctx, node); drawName(ctx, node, lit); }
      ctx.globalAlpha = 1;
    }
    ctx.restore();
    return false;
  }

  function hit(p) {
    if (!scene) return null;
    const q = stage.unproject(p);
    const node = shownNodes().find(({box}) => q.x >= box.x0 - 2 && q.x <= box.x1 + 2 && q.y >= box.y0 && q.y <= box.y1);
    return node ? {key: node.id, node} : null;
  }

  function tip({node}) {
    if (node.kind === 'keep') {
      const count = node.links.filter((link) => linkShown(link)).length;
      return `★ ${trackName(node.keep)} · ${plural(count, 'bridge')} · Shift-click picks it as a seed`;
    }
    const bridge = node.bridge;
    if (node.kind === 'dig') return `Shared dig: ${bridge.name} · ${plural(bridge.keep_count, 'keep')} · ` +
      `${plural(bridge.step_count, 'step')} · ${bridge.strength === 'strong' ? 'keeps here share 2+ digs' : 'the only dig these keeps share'}`;
    if (node.kind === 'lineage') {
      const reached = bridge.surfaced_keys.map((key) => artistOf(keepOf(key)));
      return `${bridge.name} · ${stepsText(bridge.steps.map((step) => step.number))} of ${bridge.dig_name}` +
        (reached.length ? ` · reached ${joinNames(reached)}` : ' · reached no other keep');
    }
    const parts = [`${node.kind === 'label' ? 'Label' : 'Credited person'}: ${bridge.name}`,
      `${plural(bridge.keep_count, 'keep')}`, `${plural(bridge.other_pick_count, 'other pick')}`];
    if (bridge.recurring) parts.push(`hub in ${bridge.hub_dig_count} digs`);
    if (bridge.owned) parts.push(`${plural(bridge.owned.count, 'library row')} you own`);
    if (bridge.point) parts.push('Click to inspect & dig');
    return parts.join(' · ');
  }

  function select(id) {
    selected = id && scene?.nodes.has(id) ? id : null;
    refresh(false);
  }
  function toggleSeed(trackKey) {
    const keep = keepOf(trackKey);
    if (!keep) return;
    if (seeds.has(trackKey)) seeds.delete(trackKey);
    else if (!keep.point) store.actions.showToast(null, {}, {message: 'This keep has no track to seed a dig with.', error: true});
    else if (seeds.size >= MAX_SEEDS) store.actions.showToast(null, {}, {message: `A dig takes up to ${MAX_SEEDS} seeds.`});
    else seeds.add(trackKey);
    refresh(false, true);
  }
  function setSeeds(trackKeys) {
    seeds.clear();
    for (const key of trackKeys) if (seeds.size < MAX_SEEDS && keepOf(key)?.point) seeds.add(key);
    refresh(false, true);
  }

  function refresh(refit, keepPlace = false) {
    if (!scene) return;
    renderTray(); renderSeeds(); renderInspector(keepPlace);
    if (refit) stage.refit(true); else stage.paint();
    stage.retarget();
  }

  function renderTray() {
    const filter = matchedIds();
    const unlinked = data.keeps.filter((keep) => {
      if (filter && !filter.has(keepId(keep.track_key))) return false;
      return !isShown(scene.nodes.get(keepId(keep.track_key)), filter);
    });
    const allOn = active.size === LAYERS.length;
    keepFocus(stage.footer, () => stage.footer.replaceChildren(
      h('span', {className: 'kmap-tray__title', id: 'keeps-map-tray-title'}, 'Unlinked keeps'),
      h('span', {className: 'library-count kmap-tray__count', 'aria-label': plural(unlinked.length, 'unlinked keep')},
        String(unlinked.length)),
      unlinked.length ? h('div', {className: 'kmap-tray__list', role: 'group', 'aria-labelledby': 'keeps-map-tray-title'},
        ...unlinked.map((keep) => {
          const chip = h('button', {type: 'button', 'data-track-key': keep.track_key, title: 'Click to inspect · Shift-click picks it as a seed',
            className: 'kmap-chip' + (selected === keepId(keep.track_key) ? ' is-current' : '') +
              (seeds.has(keep.track_key) ? ' is-seed' : '')}, glyph(h, 'keep'), trackName(keep));
          chip.addEventListener('click', (event) => {
            if (event.shiftKey || event.metaKey || event.ctrlKey) toggleSeed(keep.track_key);
            else select(keepId(keep.track_key));
          });
          return chip;
        })) : null,
      h('span', {className: 'kmap-tray__note'}, !unlinked.length ? 'Every keep has a bridge under these layers.' :
        allOn ? 'Nothing in your digs or library ties these to another keep yet.' :
          'No bridge under the layers that are on.')));
  }

  function renderSeeds() {
    const chosen = [...seeds].map(keepOf).filter(Boolean);
    const go = actionButton(h, store, {className: 'btn btn--small btn--go kmap-seeds__go', disabled: !chosen.length,
      title: 'Start a new dig with these keeps as seeds',
      label: chosen.length === 1 ? 'Dig from this keep →' : chosen.length ? `Dig from these ${chosen.length} keeps →` :
        'Dig from these keeps →',
      run: () => store.actions.openNewDig({chips: chosen.map((keep) => keep.point).filter(Boolean), further: false})});
    const goDeep = chosen.length ? actionButton(h, store, {className: 'btn btn--small kmap-seeds__deep',
      attrs: {'data-action': 'dig-keeps-deep'},
      title: 'Open New Dig preselected to Deep (+25 Discogs label/artist/credit branches)',
      label: 'Deep dig →',
      run: () => store.actions.openNewDig({chips: chosen.map((keep) => keep.point).filter(Boolean), further: true})}) : null;
    keepFocus(inspector.foot, () => inspector.foot.replaceChildren(
      h('div', {className: 'kmap-seeds__head'},
        h('span', {className: 'kmap-seeds__title'}, 'Seeds for a new dig'),
        h('span', {className: 'kmap-seeds__count', 'aria-live': 'polite'}, `${chosen.length} / ${MAX_SEEDS}`)),
      chosen.length ? h('div', {className: 'kmap-seeds__list'}, ...chosen.map((keep) =>
        h('button', {type: 'button', className: 'kmap-chip is-seed', title: 'Remove this seed',
          'aria-label': `Remove ${trackName(keep)} from the seeds`, onclick: () => toggleSeed(keep.track_key)},
          glyph(h, 'keep'), artistOf(keep), h('span', {className: 'kmap-chip__x', 'aria-hidden': 'true'}, '×')))) :
        h('p', {className: 'kmap-seeds__hint'}, 'Shift-click keeps on the map, or tick them in the list, to pick seeds.'),
      h('div', {className: 'kmap-seeds__actions'},
        chosen.length ? h('button', {type: 'button', className: 'btn btn--small', onclick: () => setSeeds([])}, 'Clear') : null,
        goDeep, go)), inspector.body, '.kmap-chip');
  }

  const seedBox = (keep) => {
    const box = h('input', {type: 'checkbox', className: 'kmap-check', checked: seeds.has(keep.track_key),
      disabled: !keep.point || !seeds.has(keep.track_key) && seeds.size >= MAX_SEEDS,
      'aria-label': `Pick ${trackName(keep)} as a seed`, title: keep.point ? 'Pick as a seed' : 'No track to seed a dig with'});
    box.addEventListener('change', () => toggleSeed(keep.track_key));
    return box;
  };
  const keepRow = (keep, sub, meta) => h('div', {className: 'kmap-pickrow', 'data-track-key': keep.track_key}, seedBox(keep),
    item(h, {kind: 'keep', main: trackName(keep), sub, meta, current: selected === keepId(keep.track_key),
      onClick: () => select(keepId(keep.track_key))}));
  const bridgeKind = (node) => node.kind === 'label' && !node.bridge.layers.includes('labels_credits') ? 'owned' : node.kind;
  const bridgeRow = (node, sub, meta) => item(h, {kind: bridgeKind(node), main: node.bridge.name, sub, meta,
    current: selected === node.id, onClick: () => select(node.id)});
  const digHref = (digId, stepId, sel) => formatRoute({page: 'dig', digId, stepId, view: 'list', ...(sel ? {sel} : {})});

  function linkFacts(link) {
    const {edge} = link, {bridge} = link.bridge;
    if (bridge.kind === 'dig') return [`${stepsText(edge.steps)} · ${edge.kept_here ? 'kept here' : 'seen here'}`,
      edge.strength === 'strong' ? 'shares 2+ digs with a keep here' : 'shares only this dig'].join(' · ');
    if (bridge.kind === 'lineage') {
      if (edge.role === 'surfaced') return `surfaced at rank ${edge.rank} in step ${edge.step_number} of ${bridge.dig_name}`;
      const reached = bridge.surfaced_keys.map((key) => artistOf(keepOf(key)));
      return `seeded ${stepsText(edge.steps)} of ${bridge.dig_name}` + (reached.length ? ` · reached ${joinNames(reached)}` : '');
    }
    const parts = [];
    if (edge.role === 'credit') parts.push(edge.roles.length ? edge.roles.join(', ') : 'credited');
    if (edge.layers.includes('labels_credits')) {
      if (elsewhere(bridge)) parts.push(elsewhere(bridge));
      if (bridge.recurring) parts.push(`hub in ${bridge.hub_dig_count} digs`);
    }
    if (bridge.owned) parts.push(`${plural(bridge.owned.count, 'library row')} you own`);
    return parts.join(' · ');
  }

  function keepView(node) {
    const keep = node.keep, shown = node.links.filter((l) => linkShown(l)), hidden = node.links.filter((l) => !linkShown(l));
    const pairs = data.pairs.filter((pair) => pair.track_keys.includes(keep.track_key));
    const picked = seeds.has(keep.track_key);
    const actions = h('div', {className: 'kmap-actions'},
      h('button', {type: 'button', className: 'btn btn--small', 'aria-pressed': String(picked), disabled: !keep.point,
        onclick: () => toggleSeed(keep.track_key)}, picked ? '− Remove seed' : '+ Pick as seed'),
      keep.point ? actionButton(h, store, {className: 'btn btn--small btn--go', label: 'Dig from this keep →',
        title: 'Start a new dig with this track as its seed', run: () => store.actions.openNewDig({chips: [keep.point]})}) : null,
      keep.play ? actionButton(h, store, {label: '▶ Play', title: 'Play it in Digger, from the step that holds it',
        run: () => playOccurrence(shell, keep.play)}) :
        keep.video_id ? actionButton(h, store, {label: '▶ Play', title: 'Play in Digger',
          run: () => store.actions.playTrackList([{id: `keep:${keep.track_key}`, track_key: keep.track_key,
            artist: keep.artist, title: keep.title, video_id: keep.video_id, cosine_id: keep.cosine_id}], 0,
            {sourceLabel: 'from Keeps', route: {page: 'keeps', view: 'map'}})}) : null);
    return [
      ...keepSummary(h, keep, formatRoute), actions,
      block(h, `Bridges · ${shown.length}`, shown.length ? LAYERS.flatMap(([layer]) => shown
        .filter((link) => link.edge.layers[0] === layer)
        .map((link) => bridgeRow(link.bridge, linkFacts(link), link.bridge.kind === 'dig' ?
          plural(link.bridge.bridge.keep_count, 'keep') : null))) :
        h('p', {className: 'kmap-empty'}, 'No bridge under the layers that are on.')),
      hidden.length ? h('p', {className: 'kmap-muted'}, `Hidden by the layer toggles: ${joinNames(hidden.map((link) =>
        link.bridge.bridge.name))}.`) : null,
      !node.links.length ? h('p', {className: 'kmap-muted'},
        'No dig, seeded step, label, credit or library row ties this keep to another one yet.') : null,
      pairs.length ? block(h, 'Shares digs with', ...pairs.map((pair) => {
        const other = keepOf(pair.track_keys.find((key) => key !== keep.track_key));
        return other && keepRow(other, pair.strength === 'strong' ? 'strong: 2 or more digs' : 'weak: one dig',
          plural(pair.dig_count, 'dig'));
      })) : null,
    ];
  }

  function digView(node) {
    const bridge = node.bridge, members = node.links.map((link) => link.keep.keep.track_key);
    const inside = data.pairs.filter((pair) => pair.dig_count >= 2 && pair.track_keys.every((key) => members.includes(key)));
    return [
      ...heading(h, `Shared dig · ${bridge.strength === 'strong' ? 'strong link' : 'weak link'}`, bridge.name,
        [formatDay(bridge.created_at), plural(bridge.step_count, 'step'), plural(bridge.keep_count, 'keep')].filter(Boolean).join(' · ')),
      h('div', {className: 'kmap-actions'},
        h('a', {className: 'btn btn--small', href: digHref(bridge.dig_id, bridge.open_step_id)}, 'Open this dig →'),
        h('button', {type: 'button', className: 'btn btn--small', onclick: () => setSeeds(members)},
          `Pick these ${members.length} as seeds`)),
      block(h, 'Keeps in this dig', ...node.links.map((link) => keepRow(link.keep.keep, linkFacts(link)))),
      block(h, 'Why solid or dotted', h('p', {className: 'kmap-prose'},
        'A solid line is a keep that shares two or more digs with another keep here. A dotted line is a keep that shares only this dig.'),
        ...inside.map((pair) => h('p', {className: 'kmap-prose'},
          `${joinNames(pair.track_keys.map((key) => artistOf(keepOf(key))))} share ${pair.dig_count} digs.`))),
    ];
  }

  const reachedLine = (edge, bridge) => [`rank ${edge.rank} in step ${edge.step_number}`,
    Number.isFinite(edge.sim) ? `similarity ${similarity(edge.sim)}` +
      (bridge.seed_keys.length > 1 ? ` to ${artistOf(keepOf(edge.sim_seed))}` : '') : null].filter(Boolean).join(' · ');

  function lineageView(node) {
    const bridge = node.bridge;
    return [
      ...heading(h, 'Seed lineage', bridge.name, `In ${bridge.dig_name} · ${formatDay(bridge.created_at)}`),
      h('div', {className: 'kmap-actions'},
        h('a', {className: 'btn btn--small', href: digHref(bridge.dig_id, bridge.open_step_id)}, 'Open the step →'),
        h('button', {type: 'button', className: 'btn btn--small', onclick: () => setSeeds(node.links.map((link) =>
          link.keep.keep.track_key))}, `Pick these ${node.links.length} as seeds`)),
      block(h, bridge.seed_keys.length === 1 ? 'Seed' : 'Seeds', ...bridge.seed_keys.map((key) => keepOf(key))
        .filter(Boolean).map((keep) => keepRow(keep))),
      block(h, 'Steps it seeded', ...bridge.steps.map((step) => item(h, {kind: 'lineage',
        main: `Step ${step.number} · ${step.header}`, href: digHref(bridge.dig_id, step.step_id),
        sub: step.surfaced.length ? step.surfaced.map((found) =>
          `★ ${artistOf(keepOf(found.track_key))} at rank ${found.rank}`).join(' · ') : 'reached no other keep'}))),
      bridge.surfaced_keys.length ? block(h, 'Keeps it reached', ...node.links.filter((link) => link.edge.role === 'surfaced')
        .map((link) => keepRow(link.keep.keep, reachedLine(link.edge, bridge)))) :
        h('p', {className: 'kmap-muted'}, 'These keeps seeded a step together. That step reached no other keep.'),
    ];
  }

  async function launchBridgeDig(bridge) {
    const label = bridge.kind === 'label';
    const token = store.getState().ui.settings?.discogs_token;
    if (token && (!token.set || token.malformed)) {
      const target = label ? 'this label' : 'this person';
      const msg = token.malformed
        ? `Sounds like ${target} needs Discogs, and the Discogs token has a space or line break in it. Paste it again in Setup.`
        : `Sounds like ${target} needs a Discogs token. Add one in Setup.`;
      store.actions.showToast(null, {}, {message: msg, error: true, link: {href: '#setup', id: 'S-E-CONNECT-DISCOGS'}});
      return;
    }
    await store.actions.startDirectDig([bridge.point]);
  }

  function otherPickRow(pick) {
    const playBtn = pick.play ? actionButton(h, store, {
      label: '▶ Play',
      title: `Play ${trackName(pick)} in Digger`,
      className: 'btn btn--small kmap-other__btn',
      attrs: {'data-action': 'play-other-pick'},
      run: () => playOccurrence(shell, pick.play),
    }) : pick.video_id ? actionButton(h, store, {
      label: '▶ Play',
      title: `Play ${trackName(pick)} in Digger`,
      className: 'btn btn--small kmap-other__btn',
      attrs: {'data-action': 'play-other-pick'},
      run: () => store.actions.playTrackList([{id: `pick:${pick.track_key}`, trackKey: pick.track_key,
        artist: pick.artist, title: pick.title, videoId: pick.video_id, cosineId: pick.cosine_id}], 0,
        {sourceLabel: 'from Keeps map', route: {page: 'keeps', view: 'map'}}),
    }) : null;
    const digBtn = pick.point ? actionButton(h, store, {
      label: 'Dig →',
      title: `Start a new dig from ${trackName(pick)}`,
      className: 'btn btn--small kmap-other__btn',
      attrs: {'data-action': 'dig-other-pick'},
      run: () => store.actions.openNewDig({chips: [pick.point]}),
    }) : null;
    return h('div', {className: 'kmap-other', 'data-track-key': pick.track_key},
      h('div', {className: 'kmap-other__head'},
        glyph(h, 'pick'),
        h('div', {className: 'kmap-other__text'},
          h('span', {className: 'kmap-other__main'}, trackName(pick)),
          h('span', {className: 'kmap-other__meta'}, plural(pick.dig_count, 'dig'))),
      ),
      (playBtn || digBtn) ? h('div', {className: 'kmap-other__actions'}, playBtn, digBtn) : null);
  }

  function nameView(node) {
    const bridge = node.bridge, label = node.kind === 'label';
    const discogs = bridge.discogs_id && /^\d+$/.test(bridge.discogs_id) ?
      `https://www.discogs.com/${label ? 'label' : 'artist'}/${bridge.discogs_id}` : null;
    const actions = [];
    if (bridge.point) {
      actions.push(actionButton(h, store, {
        className: 'btn btn--small btn--go',
        label: label ? 'Dig this label →' : 'Dig this person →',
        title: label ? `Start a new dig from records on ${bridge.name}` : `Start a new dig from records ${bridge.name} is credited on`,
        attrs: {'data-action': 'dig-bridge'},
        run: () => launchBridgeDig(bridge),
      }));
    }
    if (discogs) {
      actions.push(h('a', {className: 'btn btn--small', href: discogs, target: '_blank', rel: 'noopener'}, 'Discogs ↗'));
    }
    return [
      ...heading(h, [label ? 'Label' : 'Credited person', bridge.recurring ? 'recurring hub' : null,
        bridge.owned ? 'in your library' : null].filter(Boolean).join(' · '), bridge.name,
        `On ${plural(bridge.pick_count, 'pick')} across ${plural(bridge.dig_count, 'dig')}`),
      bridge.recurring ? h('p', {className: 'kmap-prose'},
        `Formed as a hub in ${bridge.hub_dig_count} digs (${plural(bridge.hub_step_count, 'step')}).`) : null,
      actions.length ? h('div', {className: 'kmap-actions'}, ...actions) : null,
      node.links.length ? block(h, `Keeps · ${node.links.length}`, ...node.links.map((link) =>
        keepRow(link.keep.keep, link.edge.role === 'credit' && link.edge.roles.length ? link.edge.roles.join(', ') : null))) :
        h('p', {className: 'kmap-muted'}, 'No keep carries this name yet. It recurs on picks you have not kept.'),
      bridge.other_pick_count ? block(h, `Other picks · ${bridge.other_pick_count}`,
        ...bridge.other_picks.map(otherPickRow),
        bridge.other_pick_count > bridge.other_picks.length ? h('p', {className: 'kmap-muted'},
          `and ${bridge.other_pick_count - bridge.other_picks.length} more`) : null) : null,
      bridge.owned ? block(h, `Owned library · ${plural(bridge.owned.count, 'row')}`,
        h('p', {className: 'kmap-prose'}, bridge.owned.artists.map((artist) =>
          `${artist.name || 'Unknown artist'} ×${artist.count}`).join(' · ')),
        ...bridge.owned.tracks.map((track) => item(h, {kind: 'owned', main: trackName(track),
          sub: [track.album, track.year].filter(Boolean).join(' · ')})),
        bridge.owned.count > bridge.owned.tracks.length ? h('p', {className: 'kmap-muted'},
          `and ${bridge.owned.count - bridge.owned.tracks.length} more`) : null) : null,
    ];
  }

  function overview() {
    const filter = matchedIds();
    const shown = shownNodes(), bridges = shown.filter((node) => node.kind !== 'keep');
    const looseHubs = scene.loose.filter((node) => isShown(node, filter));
    const connectedBridges = bridges.filter((node) => !node.loose);
    const strongest = data.pairs.filter((pair) => !filter || pair.track_keys.some((k) => filter.has(keepId(k)))).slice(0, 6);
    const visibleKeeps = data.keeps.filter((keep) => !filter || filter.has(keepId(keep.track_key)));
    return [
      ...heading(h, 'Overview', 'What connects your keeps',
        'Each ★ is a keep. Everything else is a real dig, seeded step, label, credit, or library match.'),
      h('p', {className: 'kmap-stat'},
        `${plural(visibleKeeps.length, 'keep')}${filter ? ` of ${data.summary.keeps}` : ''} · ` +
        `${plural(bridges.length, 'bridge')} shown of ${data.summary.bridges}`),
      looseHubs.length ? block(h, `Recurring hubs · ${looseHubs.length}`,
        h('p', {className: 'kmap-muted'}, 'No keeps yet — click any hub to inspect its picks or dig from it.'),
        ...looseHubs.map((node) => bridgeRow(node, `hub in ${plural(node.bridge.hub_dig_count, 'dig')}`,
          plural(node.bridge.other_pick_count, 'pick')))) : null,
      strongest.length ? block(h, 'Keeps that share digs', ...strongest.map((pair) => {
        const [first, second] = pair.track_keys.map(keepOf);
        return first && second && item(h, {kind: 'keep', main: `${artistOf(first)} + ${artistOf(second)}`,
          sub: pair.strength === 'strong' ? 'strong: 2 or more digs' : 'weak: one dig', meta: plural(pair.dig_count, 'dig'),
          title: 'Pick both as seeds', onClick: () => setSeeds(pair.track_keys)});
      })) : null,
      block(h, `Keeps · ${visibleKeeps.length}`, ...visibleKeeps.map((keep) => {
        const count = scene.nodes.get(keepId(keep.track_key)).links.filter((l) => linkShown(l, filter)).length;
        return keepRow(keep, null, count ? plural(count, 'bridge') : 'unlinked');
      })),
      connectedBridges.length ? block(h, `Bridges · ${connectedBridges.length}`, ...connectedBridges.map((node) =>
        bridgeRow(node, null, node.links.length ? plural(node.links.length, 'keep') : 'no keep'))) : null,
    ];
  }

  function renderInspector(keepPlace) {
    const node = selected && scene.nodes.get(selected);
    inspector.set(!node ? overview() : node.kind === 'keep' ? keepView(node) : node.kind === 'dig' ? digView(node) :
      node.kind === 'lineage' ? lineageView(node) : nameView(node), !!node, keepPlace);
  }

  stage.on.draw = draw;
  stage.on.hit = hit;
  stage.on.tip = tip;
  stage.on.bounds = () => {
    const boxes = shownNodes().map((node) => node.box);
    if (!boxes.length) return null;
    return {x0: -HALF_WIDTH, x1: HALF_WIDTH, y0: Math.min(...boxes.map((box) => box.y0)) - 26,
      y1: Math.max(...boxes.map((box) => box.y1))};
  };
  stage.on.click = (target, event) => {
    if (target?.node.kind === 'keep' && (event.shiftKey || event.metaKey || event.ctrlKey)) toggleSeed(target.node.keep.track_key);
    else select(target?.key || null);
  };
  stage.on.dblclick = (target) => { if (target.node.kind === 'keep') toggleSeed(target.node.keep.track_key); };

  const WHAT = 'the keeps map';
  const loader = createLoader({api, store, path: '/api/library/keeps/map', what: WHAT, onData: build, onState(state, error) {
    if (destroyed) return;
    stage.message(state === 'loading' ? h('p', {className: 'library-note'}, 'Loading keeps map…') :
      state === 'error' ? errorNote(h, WHAT, error, () => loader.load()) :
        data && !data.keeps.length && !data.bridges.length ? h('section', {className: 'library-empty'},
          h('h3', {}, 'Nothing kept yet.'),
          h('p', {}, 'Press K on a track you want to hear more like. Its bridges will show up here.'),
          h('a', {className: 'btn btn--small', href: '#digs'}, 'Browse digs →')) : null);
  }});

  return {
    setVisible(next) {
      visible = !!next;
      stage.show(visible);
      if (visible) {
        dirty = false;
        loader.load();
      }
    },
    reload() {
      if (visible) {
        dirty = false;
        loader.load();
      } else {
        dirty = true;
      }
    },
    setFilter(query) {
      const next = String(query || '');
      if (next === filterQuery) return;
      filterQuery = next;
      if (scene) refresh(true);
    },
    destroy() { destroyed = true; loader.destroy(); stage.destroy(); root.replaceChildren(); },
  };
}
