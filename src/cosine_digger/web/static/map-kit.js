// Shared canvas stage, glyphs, deterministic layout helpers, and inspector frame
// for the Keeps Map view.

const CAMERA_MS = 300, MIN_SCALE = 0.05, MAX_SCALE = 6, MAX_FIT_SCALE = 1.5;
const TOKENS = ['node-pick', 'node-label', 'node-person', 'node-seed', 'mark-selected', 'mark-playing',
  'mark-kept', 'mark-passed', 'panel', 'panel-2', 'panel-3', 'text', 'muted', 'line', 'white', 'lcd',
  'lcd-soft', 'lcd-dim', 'lcd-bg', 'cyan', 'amber', 'magenta', 'red', 'case-hi'];
const FAMILIES = ['f-ui', 'f-lcd', 'f-body', 'f-mono'];

export const plural = (count, word, many = word + 's') => `${count} ${count === 1 ? word : many}`;
export const artistOf = (track) => String(track?.artist || '').trim() || 'Unknown artist';
export const titleOf = (track) => String(track?.title || '').trim() || 'Untitled track';
export const trackName = (track) => `${artistOf(track)} — ${titleOf(track)}`;
export const similarity = (value) => Number.isFinite(value) ? value.toFixed(3) : '—';
export const joinNames = (names) => names.length < 2 ? names.join('') :
  `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`;

export function starPath(ctx, p, outer = 7) {
  const inner = outer * 3 / 7;
  ctx.beginPath();
  for (let i = 0; i < 10; i++) {
    const angle = -Math.PI / 2 + i * Math.PI / 5, radius = i % 2 ? inner : outer;
    const x = p.x + Math.cos(angle) * radius, y = p.y + Math.sin(angle) * radius;
    if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y);
  }
  ctx.closePath();
}

export function ring(ctx, p, radius) {
  ctx.beginPath(); ctx.arc(p.x, p.y, radius, 0, Math.PI * 2); ctx.stroke();
}

export function disc(ctx, p, radius) {
  ctx.beginPath(); ctx.arc(p.x, p.y, radius, 0, Math.PI * 2); ctx.fill();
}

export function arrowHead(ctx, from, to, {color, alpha = 1, size = 7, inset = 0} = {}) {
  const dx = to.x - from.x, dy = to.y - from.y, length = Math.hypot(dx, dy);
  if (length < size + inset) return;
  const ux = dx / length, uy = dy / length, tip = {x: to.x - ux * inset, y: to.y - uy * inset};
  ctx.fillStyle = color; ctx.globalAlpha = alpha;
  ctx.beginPath(); ctx.moveTo(tip.x, tip.y);
  ctx.lineTo(tip.x - ux * size - uy * size * 0.5, tip.y - uy * size + ux * size * 0.5);
  ctx.lineTo(tip.x - ux * size + uy * size * 0.5, tip.y - uy * size - ux * size * 0.5);
  ctx.closePath(); ctx.fill(); ctx.globalAlpha = 1;
}

export function fitText(ctx, value, maxWidth) {
  let out = String(value ?? '');
  if (ctx.measureText(out).width <= maxWidth) return out;
  while (out.length > 1 && ctx.measureText(out + '…').width > maxWidth) out = out.slice(0, -1);
  return out.trimEnd() + '…';
}

export function spreadApart(wants, pitch) {
  const blocks = [];
  wants.forEach((want, index) => {
    blocks.push({sum: want - index * pitch, count: 1});
    while (blocks.length > 1 && blocks.at(-2).sum / blocks.at(-2).count > blocks.at(-1).sum / blocks.at(-1).count) {
      const last = blocks.pop();
      blocks.at(-1).sum += last.sum; blocks.at(-1).count += last.count;
    }
  });
  const out = [];
  for (const block of blocks) for (let k = 0; k < block.count; k++) out.push(block.sum / block.count + out.length * pitch);
  return out;
}

export function connectedGroups(nodes, links) {
  const neighbors = new Map(nodes.map((node) => [node.id, []]));
  for (const link of links) {
    neighbors.get(link.source)?.push(link.target); neighbors.get(link.target)?.push(link.source);
  }
  const byId = new Map(nodes.map((node) => [node.id, node])), seen = new Set(), groups = [];
  const busiest = [...nodes].sort((a, b) => neighbors.get(b.id).length - neighbors.get(a.id).length ||
    (a.id < b.id ? -1 : 1));
  for (const start of busiest) {
    if (seen.has(start.id)) continue;
    const group = [], queue = [start.id];
    seen.add(start.id);
    while (queue.length) {
      const id = queue.shift();
      group.push(byId.get(id));
      for (const next of [...neighbors.get(id)].sort()) if (!seen.has(next) && byId.has(next)) { seen.add(next); queue.push(next); }
    }
    groups.push(group);
  }
  return groups.sort((a, b) => b.length - a.length);
}

export function createStage({h, clock, store, id, title, describe}) {
  const controls = h('div', {className: 'kmap-controls'});
  const tools = h('div', {className: 'kmap-tools'},
    ...[['zoom-out', '−', 'Zoom out'], ['zoom-in', '+', 'Zoom in'], ['fit', 'Fit', 'Fit everything in view']]
      .map(([action, label, name]) => h('button', {type: 'button', className: 'btn btn--small',
        'data-action': action, 'aria-label': name, title: name}, label)));
  const canvas = h('canvas', {className: 'kmap-canvas', id: `${id}-canvas`, tabindex: 0,
    'aria-labelledby': `${id}-title`, 'aria-describedby': `${id}-hint`});
  const hint = h('p', {className: 'sr-only', id: `${id}-hint`}, describe);
  const tooltip = h('div', {className: 'kmap-tooltip', role: 'tooltip', hidden: true});
  const note = h('div', {className: 'kmap-note', role: 'status', hidden: true});
  const legend = h('div', {className: 'kmap-legend'});
  const footer = h('div', {className: 'kmap-footer', hidden: true});
  const surface = h('div', {className: 'kmap-surface'}, canvas, hint, legend, note, tooltip);
  const root = h('section', {className: 'kmap-map', 'aria-labelledby': `${id}-title`},
    h('header', {className: 'panel__bar'}, h('h3', {className: 'panel__title', id: `${id}-title`}, title),
      controls, tools), surface, footer);

  const ctx = canvas.getContext('2d'), motion = matchMedia('(prefers-reduced-motion: reduce)');
  const disposers = [], on = {draw: null, bounds: null, hit: null, tip: null, hover: null, click: null, dblclick: null};
  let colors = {}, families = {}, width = 0, height = 0, dpr = 0, density = null;
  let camera = {scale: 1, tx: 0, ty: 0}, transition = null, following = true;
  let frame = null, drag = null, dragged = false, pressed = null, pointer = null, hovered = null, visible = false, destroyed = false;
  const reduced = () => motion.matches || !!store.getState().ui.reducedMotion;
  const project = (p) => ({x: camera.tx + camera.scale * p.x, y: camera.ty + camera.scale * p.y});
  const unproject = (p) => ({x: (p.x - camera.tx) / camera.scale, y: (p.y - camera.ty) / camera.scale});
  function listen(target, event, handler, options) {
    target.addEventListener(event, handler, options);
    disposers.push(() => target.removeEventListener(event, handler, options));
  }
  const margins = () => ({left: 16, right: 16, top: 12, bottom: Math.max(14, legend.offsetHeight + 16)});
  function targetCamera() {
    const box = on.bounds?.();
    if (!box || !width || !height) return null;
    const {left, right, top, bottom} = margins();
    const scale = Math.max(MIN_SCALE, Math.min(MAX_FIT_SCALE, (width - left - right) / Math.max(1, box.x1 - box.x0),
      (height - top - bottom) / Math.max(1, box.y1 - box.y0)));
    return {scale, tx: left + (width - left - right) / 2 - (box.x0 + box.x1) / 2 * scale,
      ty: top + (height - top - bottom) / 2 - (box.y0 + box.y1) / 2 * scale};
  }
  function fit(animate = false) {
    following = true;
    const target = targetCamera();
    if (!target) { paint(); return; }
    transition = animate && !reduced() ? {from: {...camera}, target, at: clock.now()} : null;
    if (!transition) camera = target;
    paint();
  }
  function refit(animate = false) {
    if (following) fit(animate); else paint();
  }
  function zoom(x, y, factor) {
    transition = null; following = false;
    const scale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, camera.scale * factor));
    camera = {scale, tx: x - (x - camera.tx) / camera.scale * scale, ty: y - (y - camera.ty) / camera.scale * scale};
    paint();
  }
  function paint() {
    if (frame != null) { cancelAnimationFrame(frame); frame = null; }
    if (destroyed || !visible || !width || !height) return;
    if (transition) {
      const progress = reduced() ? 1 : Math.min(1, (clock.now() - transition.at) / CAMERA_MS);
      const ease = 1 - (1 - progress) ** 3;
      camera = Object.fromEntries(['scale', 'tx', 'ty'].map((key) => [key,
        transition.from[key] + (transition.target[key] - transition.from[key]) * ease]));
      if (progress === 1) transition = null;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height); ctx.fillStyle = colors['--panel']; ctx.fillRect(0, 0, width, height);
    ctx.font = font('body', 12);
    const animated = on.draw?.(ctx) || !!transition;
    if (animated) frame = requestAnimationFrame(() => { frame = null; paint(); });
  }
  function resize() {
    if (destroyed) return;
    const rect = canvas.getBoundingClientRect(), nextDpr = window.devicePixelRatio || 1;
    if (!rect.width || !rect.height || rect.width === width && rect.height === height && nextDpr === dpr) return;
    const sizeChanged = rect.width !== width || rect.height !== height;
    width = rect.width; height = rect.height; dpr = nextDpr;
    canvas.width = Math.round(width * dpr); canvas.height = Math.round(height * dpr);
    if (following && sizeChanged) { camera = targetCamera() || camera; transition = null; }
    paint();
  }
  function watchDensity() {
    if (destroyed) return;
    density?.removeEventListener('change', watchDensity);
    density = matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`);
    density.addEventListener('change', watchDensity);
    resize();
  }
  function readTheme() {
    const css = getComputedStyle(document.documentElement);
    colors = Object.fromEntries(TOKENS.map((token) => ['--' + token, css.getPropertyValue('--' + token).trim()]));
    families = Object.fromEntries(FAMILIES.map((name) => [name.slice(2), css.getPropertyValue('--' + name).trim()]));
    paint();
  }
  const font = (family, px, weight = 400) => `${weight} ${px}px ${families[family] || 'sans-serif'}`;
  const local = (event) => {
    const rect = canvas.getBoundingClientRect();
    return {x: event.clientX - rect.left, y: event.clientY - rect.top};
  };
  function showTip() {
    const content = pointer && hovered != null ? on.tip?.(hovered) : null;
    tooltip.hidden = !content;
    if (!content) return;
    tooltip.textContent = content;
    tooltip.style.left = `${Math.max(4, Math.min(width - tooltip.offsetWidth - 4, pointer.x + 14))}px`;
    tooltip.style.top = `${Math.max(4, Math.min(height - tooltip.offsetHeight - 4, pointer.y + 14))}px`;
  }
  function setHover(hit) {
    const changed = (hit?.key ?? null) !== (hovered?.key ?? null);
    hovered = hit || null;
    canvas.classList.toggle('is-over', !!hovered);
    if (changed) { on.hover?.(hovered); paint(); }
    showTip();
  }

  listen(tools, 'click', (event) => {
    const action = event.target.closest('[data-action]')?.dataset.action;
    if (!action) return;
    if (action === 'fit') fit(true);
    else zoom(width / 2, height / 2, action === 'zoom-in' ? 1.25 : 0.8);
  });
  listen(canvas, 'keydown', (event) => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === 'Escape') { on.click?.(null, event); return; }
    if (!['+', '=', '-', '_', '0'].includes(event.key)) return;
    event.preventDefault(); event.stopPropagation();
    if (event.key === '0') fit(true);
    else zoom(width / 2, height / 2, ['+', '='].includes(event.key) ? 1.25 : 0.8);
  });
  listen(canvas, 'wheel', (event) => {
    event.preventDefault();
    const p = local(event), unit = event.deltaMode === 1 ? 32 : event.deltaMode === 2 ? 400 : 1;
    zoom(p.x, p.y, Math.exp(-event.deltaY * unit * (event.ctrlKey ? 0.01 : 0.0018)));
  }, {passive: false});
  listen(canvas, 'pointerdown', (event) => {
    if (event.button !== 0) return;
    transition = null;
    drag = {id: event.pointerId, ...local(event), camera: {...camera}}; dragged = false;
    pressed = {x: drag.x, y: drag.y};
    canvas.setPointerCapture(event.pointerId); canvas.focus({preventScroll: true});
  });
  listen(canvas, 'pointermove', (event) => {
    const p = local(event);
    if (drag) {
      if (drag.id !== event.pointerId || !dragged && Math.hypot(p.x - drag.x, p.y - drag.y) < 4) return;
      dragged = true; following = false; pointer = null; tooltip.hidden = true;
      camera = {...drag.camera, tx: drag.camera.tx + p.x - drag.x, ty: drag.camera.ty + p.y - drag.y};
      canvas.classList.add('is-dragging'); paint();
      return;
    }
    pointer = p; setHover(on.hit?.(p) || null);
  });
  function endDrag(event) {
    if (drag?.id !== event.pointerId) return;
    drag = null; canvas.classList.remove('is-dragging');
    if (canvas.hasPointerCapture(event.pointerId)) canvas.releasePointerCapture(event.pointerId);
  }
  listen(canvas, 'pointerup', endDrag);
  listen(canvas, 'pointercancel', (event) => { dragged = true; endDrag(event); });
  listen(canvas, 'pointerleave', () => { pointer = null; setHover(null); });
  listen(canvas, 'click', (event) => {
    if (dragged || event.detail > 1) return;
    on.click?.(on.hit?.(pressed || local(event)) || null, event);
  });
  listen(canvas, 'dblclick', (event) => {
    if (dragged) return;
    const hit = on.hit?.(pressed || local(event)) || null;
    if (hit) on.dblclick?.(hit, event); else fit(true);
  });
  listen(motion, 'change', paint);
  const observer = new ResizeObserver(resize); observer.observe(canvas);
  const theme = new MutationObserver(readTheme);
  theme.observe(document.documentElement, {attributes: true, attributeFilter: ['class', 'style']});
  readTheme(); watchDensity();
  const densityTimer = setInterval(() => { if (!density.matches) watchDensity(); }, 250);
  Promise.all([document.fonts?.load(`700 10px ${families.ui}`), document.fonts?.load(`16px ${families.lcd}`),
    document.fonts?.ready]).then(() => { if (!destroyed) paint(); }, () => {});

  return {
    root, controls, legend, footer, on, project, unproject, paint, refit, font,
    get colors() { return colors; },
    get scale() { return camera.scale; },
    get camera() { return {...camera}; },
    get size() { return {width, height}; },
    get hovered() { return hovered; },
    measure(text, textFont, maxWidth = Infinity) {
      ctx.font = textFont;
      return Math.min(maxWidth, ctx.measureText(String(text ?? '')).width);
    },
    show(next) {
      if (visible === next) return;
      visible = next;
      if (!visible) { pointer = null; hovered = null; tooltip.hidden = true; transition = null; return; }
      resize();
      if (following) camera = targetCamera() || camera;
      paint();
    },
    message(content) {
      note.hidden = content == null;
      note.replaceChildren(...(content == null ? [] : [content]));
    },
    retarget() { if (pointer && !drag) setHover(on.hit?.(pointer) || null); },
    destroy() {
      destroyed = true; observer.disconnect(); theme.disconnect();
      density?.removeEventListener('change', watchDensity);
      clearInterval(densityTimer);
      if (frame != null) cancelAnimationFrame(frame);
      disposers.reverse().forEach((dispose) => dispose());
    },
  };
}

const CONTROLS = 'button, a[href], input';

export function keepFocus(container, change, fallback = null, alike = null) {
  const had = container.contains(document.activeElement) ? document.activeElement : null;
  const group = alike && had?.matches(alike) ? alike : CONTROLS;
  const index = had ? [...container.querySelectorAll(group)].indexOf(had) : -1;
  change();
  if (index < 0) return;
  const now = container.querySelectorAll(group);
  const next = now[group === alike ? Math.min(index, now.length - 1) : index];
  (next && !next.disabled ? next : fallback)?.focus({preventScroll: true});
}

export function createInspector(h, {id, title, onOverview}) {
  const back = h('button', {type: 'button', className: 'btn btn--small kmap-inspector__back', hidden: true,
    title: 'Clear the selection', onclick: onOverview}, 'Overview');
  const body = h('div', {className: 'kmap-inspector__body', tabindex: -1});
  const foot = h('div', {className: 'kmap-inspector__foot', hidden: true});
  const root = h('aside', {className: 'kmap-inspector', 'aria-labelledby': `${id}-title`},
    h('header', {className: 'panel__bar'}, h('h3', {className: 'panel__title', id: `${id}-title`}, title), back),
    body, foot);
  return {root, body, foot, back,
    set(nodes, selected, keepPlace = false) {
      const top = body.scrollTop, swap = () => body.replaceChildren(...nodes.flat(Infinity).filter(Boolean));
      const leaving = body.contains(document.activeElement) || (!selected && document.activeElement === back);
      back.hidden = !selected;
      if (keepPlace) { keepFocus(body, swap, body); body.scrollTop = top; return; }
      swap();
      body.scrollTop = 0;
      if (leaving) body.focus({preventScroll: true});
    }};
}

export const glyph = (h, kind) => h('span', {className: `kmap-glyph kmap-glyph--${kind}`, 'aria-hidden': 'true'});

export function item(h, {kind, main, sub, meta, onClick, href, title, current = false}) {
  const children = [kind ? glyph(h, kind) : null,
    h('span', {className: 'kmap-item__text'}, h('span', {className: 'kmap-item__main'}, main),
      sub ? h('span', {className: 'kmap-item__sub'}, sub) : null),
    meta != null ? h('span', {className: 'kmap-item__meta'}, meta) : null];
  const className = 'kmap-item' + (current ? ' is-current' : '');
  if (href) return h('a', {className, href, title}, ...children);
  if (onClick) return h('button', {type: 'button', className, title, onclick: onClick}, ...children);
  return h('div', {className: className + ' kmap-item--still', title}, ...children);
}

export const block = (h, headingText, ...children) => h('section', {className: 'kmap-block'},
  h('h5', {className: 'kmap-block__title'}, headingText), ...children);

export const legendItem = (h, kind, label) => h('span', {className: 'kmap-legend__item'}, glyph(h, kind), label);

export const heading = (h, kicker, name, sub) => [
  h('p', {className: 'kmap-kicker'}, kicker),
  h('h4', {className: 'kmap-name'}, name),
  sub ? h('p', {className: 'kmap-sub'}, sub) : null,
];

export function keepSummary(h, keep, formatRoute, kicker = 'Keep') {
  const year = keep.year == null || keep.year === '' ? null : String(keep.year);
  const labels = (keep.labels || []).map((label) => label?.name || label).filter(Boolean);
  const styles = [...new Set((Array.isArray(keep.styles) ? keep.styles : []).map((style) => String(style).trim())
    .filter(Boolean))];
  const kept = keep.kept_in || {};
  let origin;
  if (kept.source === 'gui' && kept.dig_id && kept.step_id) {
    origin = h('a', {className: 'kmap-link', href: formatRoute({page: 'dig', digId: kept.dig_id, stepId: kept.step_id,
      sel: `track:${keep.track_key}`, view: 'list'})},
      `Kept in ${kept.dig_name || 'this dig'} · step ${kept.step_number ?? '—'}`);
  } else if (kept.source === 'feed') {
    origin = h('a', {className: 'kmap-link', href: '#feeds'},
      `Kept from ${kept.feed_name || 'Feeds'}`);
  } else if (kept.source === 'bridge') {
    origin = h('a', {className: 'kmap-link', href: '#feeds'}, 'Kept from Near your keeps');
  } else if (kept.source === 'ytmusic') {
    origin = h('span', {className: 'kmap-muted'}, 'Liked on YouTube Music');
  } else {
    origin = h('span', {className: 'kmap-muted'}, 'Kept previously');
  }
  return [
    h('p', {className: 'kmap-kicker kmap-kicker--keep'}, `★ ${kicker}`),
    h('p', {className: 'kmap-artist'}, artistOf(keep)),
    h('h4', {className: 'kmap-name'}, titleOf(keep)),
    year || labels.length ? h('p', {className: 'kmap-sub'}, [year, ...labels].filter(Boolean).join(' · ')) : null,
    styles.length ? h('ul', {className: 'kmap-tags', 'aria-label': 'Styles'},
      ...styles.slice(0, 5).map((style) => h('li', {}, style)),
      styles.length > 5 ? h('li', {className: 'kmap-tags__more', title: styles.slice(5).join(', ')},
        `+${styles.length - 5}`) : null) : null,
    h('p', {className: 'kmap-origin'}, origin),
  ];
}

export async function playOccurrence({store, api}, play) {
  const pickId = `${play.step_id}:${play.rank}`;
  if (!store.getState().picks.byId[pickId]) {
    store.actions.mergeSnapshot(await api.request('GET', `/api/steps/${encodeURIComponent(play.step_id)}`));
  }
  store.actions.playPick({pickId});
}

export function actionButton(h, store, {label, title, className = 'btn btn--small', disabled = false, attrs = {}, run}) {
  const button = h('button', {type: 'button', className, title, disabled, ...attrs});
  button.textContent = label;
  button.addEventListener('click', async () => {
    button.disabled = true;
    try { await run(); }
    catch (error) { store.actions.showToast(null, {}, {message: error.message, error: true}); }
    finally { if (button.isConnected) button.disabled = false; }
  });
  return button;
}

export function createLoader({api, store, path, what, onData, onState}) {
  let controller = null, signature = null;
  async function load() {
    controller?.abort();
    const mine = controller = new AbortController();
    if (signature == null) onState('loading');
    let data;
    try {
      data = await api.request('GET', path, undefined, {signal: mine.signal});
    } catch (error) {
      if (error.name === 'AbortError' || mine !== controller) return;
      if (signature == null) onState('error', error);
      else store.actions.showToast(null, {}, {message: `Could not refresh ${what}. It shows what loaded before.`, error: true});
      return;
    }
    if (mine === controller) show(data);
  }
  function show(data) {
    const next = JSON.stringify(data);
    if (next !== signature) {
      try { onData(data); } catch (error) { signature = null; onState('error', error); throw error; }
      signature = next;
    }
    onState('ready');
  }
  return {load,
    accept(data) { controller?.abort(); controller = null; show(data); },
    destroy() { controller?.abort(); controller = null; }};
}

export function errorNote(h, what, error, retry) {
  return h('div', {className: 'library-note library-note--error', role: 'alert'},
    h('p', {}, `Could not load ${what}.`),
    h('p', {className: 'library-error-detail'}, error?.message || 'Try again.'),
    h('button', {type: 'button', className: 'btn btn--small', onclick: retry}, 'Try again'));
}
