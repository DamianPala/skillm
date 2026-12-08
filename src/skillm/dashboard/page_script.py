_PAGE_JS = r"""
'use strict';
const TIERS = ['installed', 'shelved', 'library'];
const TIER_ORDER = { installed: 0, shelved: 1, library: 2, leftover: 3 };
const DESC_CUT = 90;
const SHELF_LIMIT_WARN = 0.9;
// Install folders by the harness that reads them (R45a).
const HARNESS_FOLDERS = [['/.claude/skills', 'Claude Code'], ['/.agents/skills', 'shared']];
const STATE_TIPS = {
  new: 'installed under 7 days ago', active: 'used in the last 90 days',
  dormant: 'used, but not in the last 90 days', unused: 'never used',
};
// The token comes in the address once; it moves into this tab's sessionStorage and
// leaves the address and the history entry, and a reload takes it back from there.
const token = (() => {
  let kept = '';
  try { kept = sessionStorage.getItem('skillm-token') || ''; } catch (_) { kept = ''; }
  const given = new URLSearchParams(location.search).get('token');
  if (given) {
    try { sessionStorage.setItem('skillm-token', given); } catch (_) { /* kept in memory only */ }
    history.replaceState(null, '', location.pathname);
    return given;
  }
  return kept;
})();
let data = null;
let rows = [];
const pinned = new Set();
const states = new Map();
const rowEls = new Map();
const filters = { text: '', tier: '', state: '', origin: '', installer: '', shelf: '', differs: false };
// The default order: installed, shelved, library, then by name (R45a).
let sortKey = 'tier';
let sortDir = 1;
let working = false;
let lastTopic = '';
let skillTexts = new Map();

// Invisible format characters (Unicode Cf: bidi controls, joiners and the like) show
// as their code point, so a name or a path cannot pass for another one. Display only:
// what a request carries is the value as it is.
const INVISIBLE = /\p{Cf}/gu;
function showable(text) {
  return String(text).replace(INVISIBLE, (c) => '\u27e8U+' + c.codePointAt(0).toString(16).toUpperCase().padStart(4, '0') + '\u27e9');
}
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = showable(text);
  return node;
}
function add(parent, ...kids) {
  for (const kid of kids) if (kid) parent.append(kid);
  return parent;
}
function button(label, onClick, opts) {
  const cls = [opts && opts.primary ? 'primary' : '', opts && opts.cls ? opts.cls : ''].filter(Boolean).join(' ');
  const node = el('button', cls, label);
  node.type = 'button';
  if (opts && opts.disabled) node.disabled = true;
  if (opts && opts.pressed !== undefined) node.setAttribute('aria-pressed', String(opts.pressed));
  if (opts && opts.tier) node.dataset.t = opts.tier;
  node.addEventListener('click', onClick);
  return node;
}
function field(label, input) {
  const wrap = el('label', '', label + ' ');
  wrap.append(input);
  return wrap;
}
function fmt(n) { return String(Math.round(n)).replace(/\B(?=(\d{3})+(?!\d))/g, '\u00a0'); }
function tokensText(n) { return n === null || n === undefined ? '-' : '~' + fmt(n); }
function dateOf(text) { return text ? text.slice(0, 10) : 'never'; }
// A description as one line: whitespace folded, cut with an ellipsis (R45a).
function cutLine(text, max) {
  const line = String(text || '').replace(/\s+/g, ' ').trim();
  return line.length > max ? line.slice(0, max - 1).trimEnd() + '\u2026' : line;
}
function harnessNames(folders) {
  const names = folders.map((f) => {
    const hit = HARNESS_FOLDERS.find(([tail]) => f.endsWith(tail));
    return hit ? hit[1] : f;
  });
  return [...new Set(names)].join(', ');
}
function setCount(tab, text, bad) {
  const node = document.getElementById('c-' + tab);
  if (!node) return;
  node.textContent = text;
  node.className = 'count' + (bad ? ' bad' : '');
}
function syncHeaderHeight() {
  const hdr = document.getElementById('hdr');
  if (hdr) document.documentElement.style.setProperty('--hh', hdr.offsetHeight + 'px');
}
if (typeof window !== 'undefined') window.addEventListener('resize', syncHeaderHeight);
// The line of a description with its expand control; opened, it shows the full text
// and the skill's folder, which are shown nowhere else (R45a).
function descBlock(row, st, redraw, prefix) {
  const open = Boolean(st.open);
  const box = el('div');
  const head = el('div', 'dline');
  const toggle = button(open ? '\u25be' : '\u25b8', () => { st.open = !open; redraw(); }, { cls: 'ex' });
  toggle.setAttribute('aria-expanded', String(open));
  toggle.setAttribute('aria-label', (open ? 'hide' : 'show') + ' the full description and the folder of ' + row.name);
  const line = open ? '' : cutLine(row.description, DESC_CUT);
  add(head, toggle, el('span', open ? 'small' : 'small ell', [prefix, line].filter(Boolean).join(' \u00b7 ')));
  box.append(head);
  if (open) {
    if (row.description) box.append(el('div', 'small dfull', row.description));
    box.append(el('div', 'mono muted', row.folder));
  }
  return box;
}

async function api(path, body) {
  const options = { headers: { 'X-Skillm-Token': token } };
  if (body !== undefined) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  try {
    const response = await fetch(path, options);
    let json = null;
    try { json = await response.json(); } catch (err) { json = null; }
    return { ok: response.ok, status: response.status, json };
  } catch (err) {
    return { ok: false, status: 0, json: { error: 'the dashboard cannot be reached: ' + err } };
  }
}

// Rows

function stateOf(name) {
  if (!states.has(name)) states.set(name, {});
  return states.get(name);
}
function visible(row) {
  if (pinned.has(row.name)) return true;
  const f = filters;
  if (f.tier && row.tier !== f.tier) return false;
  if (f.state && row.state !== f.state) return false;
  if (f.origin && row.origin !== f.origin) return false;
  if (f.installer && row.installer.name !== f.installer) return false;
  if (f.shelf && !onShelf(row, f.shelf)) return false;
  if (f.differs && !row.suggestion) return false;
  if (f.text) {
    const hay = [row.name, row.description, row.folder, row.note].join(' ').toLowerCase();
    if (!hay.includes(f.text.toLowerCase())) return false;
  }
  return true;
}
const sorters = {
  name: (r) => r.name.toLowerCase(),
  tier: (r) => (TIER_ORDER[r.tier] === undefined ? 9 : TIER_ORDER[r.tier]),
  suggestion: (r) => r.suggestion || '',
  uses: (r) => r.uses.total,
  last_used: (r) => r.last_used || '',
  state: (r) => r.state,
  tokens: (r) => (r.tokens === null ? -1 : r.tokens),
  installed: (r) => r.installed_at || '',
  note: (r) => (r.note || '').toLowerCase(),
};
function sortedRows() {
  const key = sorters[sortKey];
  return rows.filter(visible).sort((a, b) => {
    const x = key(a), y = key(b);
    if (x < y) return -sortDir;
    if (x > y) return sortDir;
    const n = a.name.toLowerCase(), m = b.name.toLowerCase();
    if (n !== m) return n < m ? -1 : 1;
    return a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
  });
}

function reviewNameCell(row) {
  const cell = el('td', 'namecol');
  const st = stateOf(row.name);
  const title = el('div', 'name');
  title.append(el('span', '', row.name));
  if (row.real_folder) title.append(el('span', 'tag t-real badge', 'real folder'));
  if (row.broken) title.append(el('span', 'tag v-block badge', 'broken'));
  cell.append(title);
  cell.append(descBlock(row, st, () => refreshRow(row.name), row.origin));
  if (row.conflict) cell.append(el('div', 'small warnings', row.conflict));
  return cell;
}

function tierCell(row) {
  const cell = el('td');
  const st = stateOf(row.name);
  if (row.tier === 'leftover') {
    cell.append(el('div', '', 'leftover'));
    cell.append(button('remove leftover', () => removeLeftover(row), { disabled: working }));
  } else if (!(st.prompt && st.prompt.kind === 'blocked')) {
    cell.append(tierControl(row, (tier) => onTier(row, tier), working));
  }
  if (st.prompt) cell.append(promptPanel(row, st));
  if (st.message) cell.append(msgLine(st));
  if (st.notes && st.notes.length) {
    const list = el('ul', 'plain small muted');
    for (const note of st.notes) list.append(el('li', '', note));
    cell.append(list);
  }
  if (st.undo) cell.append(button('undo', () => undo(row, st.undo), { disabled: working }));
  if (st.noUndo) cell.append(el('div', 'small muted', 'No undo: ' + st.noUndo));
  return cell;
}

function promptPanel(row, st) {
  const p = st.prompt;
  const panel = el('div', 'panel');
  if (p.kind === 'shelve') return shelvePanel(panel, row, st);
  if (p.kind === 'trash') {
    panel.append(el('p', '', st.message));
    add(panel,
      button('Move to the trash', () => request(row, Object.assign({}, p.payload, { trash_ok: true })), { primary: true, disabled: working }),
      button('Cancel', () => closePrompt(row)));
    return panel;
  }
  return scanPanel(panel, row, st);
}

function shelvePanel(panel, row, st) {
  const topics = data.topics.map((t) => t.topic);
  const select = el('select');
  select.setAttribute('aria-label', 'topic');
  const preset = row.last_shelf || lastTopic || topics[0] || '';
  for (const topic of topics) {
    const option = el('option', '', topic);
    option.value = topic;
    if (topic === preset) option.selected = true;
    select.append(option);
  }
  const fresh = el('input');
  fresh.placeholder = 'or a new topic';
  if (preset && !topics.includes(preset)) fresh.value = preset;
  const hint = el('input');
  hint.placeholder = 'optional hint';
  hint.maxLength = 300;
  add(panel, el('p', '', 'Shelve ' + row.name + ' on which topic?'),
    field('Topic', select), field('New topic', fresh), field('Hint', hint));
  const go = button('Shelve', () => {
    const topic = (fresh.value.trim() || select.value || '').trim();
    if (!/^[a-z0-9]+(-[a-z0-9]+)*$/.test(topic)) {
      st.message = 'A topic is lowercase letters, digits and hyphens.';
      st.status = 'refused';
      refreshRow(row.name);
      return;
    }
    lastTopic = topic;
    const payload = { tier: 'shelved', topic };
    if (hint.value.trim()) payload.hint = hint.value.trim();
    request(row, payload);
  }, { primary: true, disabled: working });
  add(panel, go, button('Cancel', () => closePrompt(row)));
  return panel;
}

function scanPanel(panel, row, st) {
  const p = st.prompt;
  const scan = p.scan || {};
  const id = scan.result_id ? ' (result ' + scan.result_id + ')' : '';
  panel.append(el('p', '', 'Scan: ' + (scan.verdict || scan.scanner || 'refused') + id));
  if (scan.findings && scan.findings.length) {
    const list = el('ul', 'plain small');
    for (const line of scan.findings) list.append(el('li', '', line));
    panel.append(list);
  }
  if (scan.notes && scan.notes.length) {
    const list = el('ul', 'plain small muted');
    for (const line of scan.notes) list.append(el('li', '', line));
    panel.append(list);
  }
  panel.append(button('Show SKILL.md', () => showSkillText(row, scan)));
  if (p.kind === 'flagged' && scan.result_id) {
    const payload = Object.assign({}, p.payload, { result_id: scan.result_id });
    add(panel,
      button('Confirm and go on', () => request(row, payload, '/api/confirm'), { primary: true, disabled: working }),
      button('Cancel', () => closePrompt(row)));
  } else {
    panel.append(button('Close', () => closePrompt(row)));
  }
  const shown = skillTexts.get(textKey(row, scan));
  if (shown) panel.append(el('pre', 'skilltext', shown));
  return panel;
}

function buildRow(row) {
  const tr = el('tr', pinned.has(row.name) ? 'changed' : '');
  const uses = row.uses;
  const suggestion = el('td');
  if (row.suggestion) suggestion.append(el('span', 'chip', row.suggestion));
  const used = el('td', 'num', String(uses.total));
  used.append(el('div', 'small', uses.claude + ' CC \u00b7 ' + uses.codex + ' Cx'));
  const state = el('td', 'st-' + row.state, row.state);
  if (STATE_TIPS[row.state]) state.setAttribute('title', STATE_TIPS[row.state]);
  const tokens = el('td', 'num', tokensText(row.tokens));
  if (row.idle_tokens !== null && row.tier !== 'installed') {
    tokens.append(el('span', 'small', ' (' + tokensText(row.idle_tokens) + ' installed)'));
  }
  add(tr, reviewNameCell(row), tierCell(row), suggestion, used,
    el('td', 'small nw', dateOf(row.last_used)), state, tokens, installedCell(row), noteCell(row));
  return tr;
}

function installedCell(row) {
  const cell = el('td');
  cell.append(el('div', 'small nw', row.installer.name + ' \u00b7 ' + dateOf(row.installed_at)));
  if (row.tier === 'shelved') cell.append(el('div', 'small nw', 'via its shelf'));
  else if (row.install_folders.length) cell.append(el('div', 'small nw', 'in: ' + harnessNames(row.install_folders)));
  if (row.leftover_folders.length) cell.append(el('div', 'small nw', 'leftover in ' + harnessNames(row.leftover_folders)));
  if (row.installer.evidence) {
    const details = el('details');
    add(details, el('summary', '', 'evidence'), el('div', 'mono small', row.installer.evidence));
    cell.append(details);
  }
  return cell;
}

// A note is behind a `+ note` link; a saved one shows as text and opens on a click.
function noteCell(row) {
  const cell = el('td');
  const st = stateOf(row.name);
  if (!st.noteOpen) {
    const open = () => { st.noteOpen = true; refreshRow(row.name); };
    if (row.note) {
      const text = el('button', 'notetxt', row.note);
      text.type = 'button';
      text.setAttribute('title', 'click to edit');
      text.addEventListener('click', open);
      cell.append(text);
    } else {
      cell.append(button('+ note', open, { cls: 'lk' }));
    }
    return cell;
  }
  const input = el('input', 'note');
  input.value = row.note || '';
  input.maxLength = 2000;
  input.placeholder = 'note';
  input.setAttribute('aria-label', 'note for ' + row.name);
  const status = el('div', 'small muted');
  // Replacing the row blurs the field, whose blur handler closes again: close once.
  const close = () => { if (!st.noteOpen) return; st.noteOpen = false; refreshRow(row.name); };
  input.addEventListener('change', async () => {
    const res = await api('/api/note', { name: row.name, text: input.value });
    if (res.ok && res.json.status === 'done') {
      row.note = input.value.trim() || null;
      close();
      return;
    }
    status.textContent = showable(res.json && res.json.message ? res.json.message : (res.json && res.json.error) || 'not saved');
  });
  input.addEventListener('blur', () => { if (input.value.trim() === (row.note || '')) close(); });
  input.addEventListener('keydown', (event) => { if (event.key === 'Escape') close(); });
  add(cell, input, status);
  setTimeout(() => input.focus(), 0);
  return cell;
}

function refreshRow(name) {
  const old = rowEls.get(name);
  const row = rows.find((r) => r.name === name);
  if (!old || !row) return;
  const fresh = buildRow(row);
  old.replaceWith(fresh);
  rowEls.set(name, fresh);
}
function refreshAll() { for (const row of rows) refreshRow(row.name); }

function renderTable() {
  const body = document.getElementById('rows');
  body.replaceChildren();
  rowEls.clear();
  const shown = sortedRows();
  for (const row of shown) {
    const tr = buildRow(row);
    rowEls.set(row.name, tr);
    body.append(tr);
  }
  document.getElementById('empty').hidden = shown.length > 0;
  if (reviewCount) reviewCount.textContent = shown.length + ' of ' + rows.length;
}

// Changes

function setWorking(on) {
  working = on;
  refreshAll();
}

// A running change (R24e, D109): the row shows a spinner, the seconds elapsed and the
// step the server reports. A step stays at least 2 s, and 0,25 s more for each word
// past 8, before the next step or the result replaces it; steps and the result wait in
// a queue. The first text is a placeholder and has no minimum.
const STEP_MIN_MS = 2000;
const STEP_WORD_MS = 250;
const STEP_FREE_WORDS = 8;
const STEP_POLL_MS = 500;
function stepHold(text) {
  const words = String(text).trim().split(/\s+/).length;
  return STEP_MIN_MS + Math.max(0, words - STEP_FREE_WORDS) * STEP_WORD_MS;
}
function startWork(st, redraw, scanning) {
  const work = { queue: [], seen: new Set(), shownAt: 0, hold: 0, timer: null, idle: null, over: false };
  st.status = 'working';
  st.message = scanning ? 'Checking the stored scan\u2026' : 'Working\u2026';
  st.workStart = Date.now();
  work.pump = () => {
    clearTimeout(work.timer);
    work.timer = null;
    const wait = work.shownAt + work.hold - Date.now();
    if (wait > 0) {
      if (work.queue.length || work.idle) work.timer = setTimeout(work.pump, wait);
      return;
    }
    if (work.queue.length) {
      st.message = work.queue.shift();
      work.shownAt = Date.now();
      work.hold = stepHold(st.message);
      redraw();
      if (work.queue.length || work.idle) work.timer = setTimeout(work.pump, work.hold);
    } else if (work.idle) {
      work.idle();
    }
  };
  work.push = (text) => {
    if (!text || work.seen.has(text)) return;
    work.seen.add(text);
    work.queue.push(text);
    work.pump();
  };
  work.poller = setInterval(async () => {
    const res = await api('/api/progress?task=change');
    if (!work.over && res.ok && res.json && res.json.running) work.push(res.json.text);
  }, STEP_POLL_MS);
  work.ticker = setInterval(redraw, 1000);
  return work;
}
// The result is in: stop asking, queue the steps it lists, and resolve once the last
// step has had its time; the seconds keep counting until then.
function endWork(work, steps) {
  work.over = true;
  clearInterval(work.poller);
  for (const text of steps || []) work.push(text);
  return new Promise((resolve) => {
    work.idle = () => {
      clearInterval(work.ticker);
      resolve();
    };
    work.pump();
  });
}
// One change's message; while it works it carries the spinner and the seconds.
function msgLine(st) {
  const cls = 'msg ' + (st.status || '');
  if (st.status !== 'working') return el('div', cls, st.message);
  const box = el('div', cls);
  const spin = el('span', 'spin');
  spin.setAttribute('aria-hidden', 'true');
  const seconds = Math.max(0, Math.floor((Date.now() - (st.workStart || Date.now())) / 1000));
  add(box, spin, el('span', 'step', st.message), el('span', 'secs', seconds + ' s'));
  return box;
}
function textKey(row, scan) {
  return scan.text_id ? 'result:' + scan.text_id : 'folder:' + row.name + ':' + row.folder;
}
function closePrompt(row) {
  const st = stateOf(row.name);
  if (st.prompt && st.prompt.scan) skillTexts.delete(textKey(row, st.prompt.scan));
  st.prompt = null;
  st.message = '';
  refreshRow(row.name);
}
function onTier(row, tier) {
  const st = stateOf(row.name);
  st.undo = null;
  st.noUndo = null;
  if (tier === 'shelved') {
    st.prompt = { kind: 'shelve' };
    st.message = '';
    refreshRow(row.name);
    return;
  }
  if (tier === row.tier) {
    st.message = row.name + ' is already ' + tier + '.';
    st.status = 'done';
    refreshRow(row.name);
    return;
  }
  request(row, { tier });
}
function undo(row, undoBody) {
  const st = stateOf(row.name);
  st.undo = null;
  request(row, undoBody, '/api/change', true);
}

async function request(row, payload, path, isUndo) {
  const st = stateOf(row.name);
  const body = isUndo ? payload : Object.assign({ name: row.name, shown_tier: row.tier, shown_folder: row.folder }, payload);
  const scanning = row.origin === 'third-party' && body.tier !== 'library';
  const work = startWork(st, () => refreshRow(row.name), scanning);
  st.prompt = null;
  st.notes = [];
  setWorking(true);
  const res = await api(path || '/api/change', body);
  await endWork(work, res.json && res.json.steps);
  setWorking(false);
  handle(row, body, res);
}

function handle(row, body, res) {
  const st = stateOf(row.name);
  const result = res.json || {};
  if (!res.ok && !result.status) {
    st.message = result.error || 'The request failed.';
    st.status = 'failed';
  } else {
    st.message = result.message || '';
    st.status = result.status;
    st.notes = result.notes || [];
    if (result.status === 'done' || result.status === 'unchanged') applyResult(row, result);
    if (result.status === 'confirm_trash') st.prompt = { kind: 'trash', payload: payloadOf(body) };
    if (result.status === 'flagged') st.prompt = { kind: 'flagged', scan: result.scan, payload: payloadOf(body) };
    if (result.status === 'blocked') st.prompt = { kind: 'blocked', scan: result.scan, payload: payloadOf(body) };
  }
  refreshRow(row.name);
  refreshSummary();
}
function payloadOf(body) {
  const payload = { tier: body.tier };
  if (body.topic) payload.topic = body.topic;
  if (body.hint) payload.hint = body.hint;
  return payload;
}
function applyResult(row, result) {
  const st = stateOf(row.name);
  st.undo = result.undo;
  st.noUndo = result.no_undo;
  if (result.removed) {
    st.message = result.message;
    return;
  }
  if (result.row) {
    const at = rows.findIndex((r) => r.name === row.name);
    if (at >= 0) rows[at] = result.row;
    pinned.add(row.name);
  }
}
async function removeLeftover(row) {
  const st = stateOf(row.name);
  setWorking(true);
  const res = await api('/api/leftover', { name: row.name, folder: row.leftover_folders[0] || '' });
  setWorking(false);
  const result = res.json || {};
  st.message = result.message || result.error || '';
  st.status = result.status || 'failed';
  st.noUndo = result.no_undo;
  refreshRow(row.name);
  refreshSummary();
}
async function showSkillText(row, scan) {
  // A result that waits shows the text its scan read, by the result's id; any other
  // view reads the folder the name leads to now.
  const query = scan.text_id ? 'result=' + encodeURIComponent(scan.text_id)
    : 'name=' + encodeURIComponent(row.name) + '&folder=' + encodeURIComponent(row.folder);
  const res = await api('/api/skill-text?' + query);
  const text = res.json && res.json.text !== null && res.json.text !== undefined ? res.json.text : (res.json && res.json.problem) || 'SKILL.md cannot be shown.';
  skillTexts.set(textKey(row, scan), text);
  refreshRow(row.name);
}

// The page

function barSegment(cls, width) {
  const part = el('span', cls);
  part.style.width = Math.max(0, Math.min(100, width)) + '%';
  return part;
}
function swatch(cls, text) {
  const item = el('span', 'nowrap');
  add(item, el('i', 'sw ' + cls), document.createTextNode(showable(text)));
  return item;
}
// A listing time as the owner's local date and time.
function whenText(iso) {
  const t = new Date(iso);
  if (!iso || Number.isNaN(t.getTime())) return 'an unknown time';
  const two = (n) => String(n).padStart(2, '0');
  return t.getFullYear() + '-' + two(t.getMonth() + 1) + '-' + two(t.getDate()) + ' ' + two(t.getHours()) + ':' + two(t.getMinutes());
}
function listingBar(line, scale) {
  const bar = el('div', 'bar');
  if (line.state !== 'ok') return bar;
  bar.setAttribute('role', 'img');
  bar.setAttribute('aria-label', line.name + ' skill listing');
  bar.append(barSegment('s1', 100 * line.installed.tokens / scale));
  bar.append(barSegment('s2', 100 * line.shelves.tokens / scale));
  bar.append(barSegment('s3', 100 * line.other.tokens / scale));
  if (line.budget_tokens) {
    const marker = el('div', 'marker');
    marker.style.left = (100 * line.budget_tokens / scale) + '%';
    bar.append(marker);
  }
  return bar;
}
function listingDetail(line) {
  const detail = el('span', 'ldet');
  if (line.state !== 'ok') {
    detail.textContent = showable(line.message || 'no session yet; open it once');
    return detail;
  }
  const part = (cls, label, g) => swatch(cls, label + ' ' + g.entries + ' ' + (g.entries === 1 ? 'skill ' : 'skills ') + tokensText(g.tokens));
  // The same parts for every harness (R24c); one without a budget adds that, no limit.
  add(detail, part('s1', 'installed', line.installed), document.createTextNode(' · '),
    part('s2', 'shelves', line.shelves), document.createTextNode(' · '),
    part('s3', 'not managed by skillm', line.other));
  if (!line.budget_tokens) {
    detail.append(document.createTextNode(' · session ' + whenText(line.time) + ' · no known budget'));
  }
  return detail;
}
function listingFigure(line) {
  const fig = el('span', 'lfig');
  if (line.state !== 'ok') return fig;
  let text = tokensText(line.tokens);
  if (line.budget_tokens) {
    const share = line.chars / (line.budget_tokens * 4);
    text += ' / ' + tokensText(line.budget_tokens) + ' · ' + Math.round(100 * share) + ' %';
    fig.className = 'lfig' + (line.over_budget ? ' over' : line.near_budget ? ' warnings' : '');
  }
  fig.textContent = text;
  return fig;
}
// The line under Claude Code's: the budget warning, the session, the refresh control.
function listingSub(line, say) {
  const sub = el('span', 'lsub');
  if (line.state === 'ok') {
    if (line.near_budget) {
      sub.append(el('span', line.over_budget ? 'over' : 'warnings',
        'at ' + Math.round(100 * line.chars / (line.budget_tokens * 4)) + ' % of the budget; entries past it get cut'));
      sub.append(document.createTextNode(' · '));
    }
    sub.append(document.createTextNode('from the session of ' + whenText(line.time) + ' · ' + line.entries + ' entries · '));
  }
  const refresh = button('Refresh', refreshListing, { cls: 'lk' });
  refresh.id = 'refresh';
  refresh.title = 'Read the newest session log of each app again';
  const said = el('span', 'small', say || '');
  said.id = 'refresh-msg';
  add(sub, refresh, document.createTextNode(' '), said);
  return sub;
}
function listingRow(line, scale, say) {
  const row = el('div', 'lrow');
  add(row, el('span', 'lname', line.name), listingBar(line, scale), listingFigure(line), listingDetail(line));
  if (line.harness === 'claude') row.append(listingSub(line, say));
  return row;
}
function renderListing(listing, say) {
  const box = document.getElementById('listing');
  box.replaceChildren();
  const sizes = listing.lines.map((l) => Math.max(l.tokens || 0, l.budget_tokens || 0));
  const scale = Math.max(1, ...sizes) * 1.1;
  for (const line of listing.lines) box.append(listingRow(line, scale, say));
  if (listing.note) box.append(el('div', 'small warnings', listing.note));
  renderSide();
}
// Read the newest session of each app again, and say whether anything newer came.
async function refreshListing() {
  const res = await api('/api/listing');
  if (!res.ok || !res.json || !data) return;
  const key = (l) => [l.state, l.session, l.time, l.entries, l.chars].join('|');
  const same = res.json.lines.map(key).join(';') === data.listing.lines.map(key).join(';');
  data.listing = res.json;
  renderListing(data.listing, same ? 'read again: no newer session than the ones above' : 'read again: newer sessions read');
  setTimeout(() => { const m = document.getElementById('refresh-msg'); if (m) m.textContent = ''; }, 3500);
}
// The right of the strip: the counts and the scan endpoint in small text (R45a).
function renderSide() {
  const side = document.getElementById('side');
  side.replaceChildren();
  add(side, el('span', 'small', tierCounts.installed + ' installed · ' + tierCounts.shelved + ' shelved'),
    el('span', 'small', 'Model scans started from this page go to ' + data.scan_endpoint + '.'));
  syncHeaderHeight();
}
let tierCounts = { installed: 0, shelved: 0 };
function countTiers(list) {
  return { installed: list.filter((r) => r.tier === 'installed').length, shelved: list.filter((r) => r.tier === 'shelved').length };
}
// The topic shelves as a table above the skill table on Review and Skills: each
// shelf's skills on one line with "+N more", and each form's description length
// out of the limit (R24h, R45a). Every name goes in as text.
const shelfOpen = new Set();
let shelfLines = [];
let shelfFilter = () => '';
let shelfTopics = [];
function skillsCell(t) {
  const cell = el('td', 'skl');
  const names = t.names;
  const more = el('button', 'lk shelf-more');
  more.type = 'button';
  const open = shelfOpen.has(t.topic);
  more.setAttribute('aria-expanded', String(open));
  more.setAttribute('aria-label', (open ? 'show fewer' : 'show all') + ' skills of shelf-' + t.topic);
  more.addEventListener('click', () => {
    if (shelfOpen.has(t.topic)) shelfOpen.delete(t.topic); else shelfOpen.add(t.topic);
    drawShelves(shelfTopics);
  });
  if (open) {
    more.textContent = 'show fewer ▴';
    add(cell, el('span', 'skl-open', names.join(', ')), document.createTextNode(' '), more);
    return cell;
  }
  const line = el('div', 'skl-line');
  const text = el('span', 'skl-text', names.join(', '));
  more.hidden = true;
  add(line, text, more);
  cell.append(line);
  shelfLines.push({ line, text, more, names });
  return cell;
}
// One line per shelf: as many names as fit the cell, then "+N more"; measured after layout.
function fitShelves() {
  for (const { line, text, more, names } of shelfLines) {
    if (!line.clientWidth) continue;
    text.textContent = names.join(', ');
    more.hidden = true;
    if (line.scrollWidth <= line.clientWidth) continue;
    more.hidden = false;
    let k = names.length;
    for (; k > 0; k--) {
      text.textContent = names.slice(0, k).join(', ') + ',';
      more.textContent = '+' + (names.length - k) + ' more ▸';
      if (line.scrollWidth <= line.clientWidth) break;
    }
    if (k === 0) { text.textContent = ''; more.textContent = '+' + names.length + ' more ▸'; }
  }
}
if (typeof window !== 'undefined') window.addEventListener('resize', fitShelves);
function shelvesBox(topics) {
  const box = el('div', 'shelves');
  if (!topics.length) {
    add(box, el('div', 'small', 'No topic shelves yet.'));
    return box;
  }
  const table = el('table');
  const head = el('tr');
  const labels = [['Shelf', ''], ['Skills', ''], ['Description, Claude Code', 'r'], ['Description, Codex and Antigravity', 'r']];
  for (const [label, cls] of labels) head.append(el('th', cls, label));
  const thead = el('thead');
  thead.append(head);
  const body = el('tbody');
  for (const t of topics) {
    const tr = el('tr', shelfFilter() === t.topic ? 'sel' : '');
    tr.append(el('td', 'name', 'shelf-' + t.topic), skillsCell(t));
    for (const form of ['claude', 'shared']) {
      const high = t.lengths[form] > t.limit * SHELF_LIMIT_WARN;
      tr.append(el('td', 'num' + (high ? ' warnings' : ''), t.lengths[form] + ' of ' + t.limit));
    }
    body.append(tr);
  }
  add(table, thead, body);
  add(box, el('div', 'small cap', 'Topic shelves: description length of each shelf, by form, out of the limit.'), table);
  return box;
}
// Fill the shelves box of the open tab again (after a change, or a "+N more" click).
function drawShelves(topics) {
  shelfTopics = topics;
  const holder = document.getElementById('shelves-box');
  if (!holder) return;
  shelfLines = [];
  holder.replaceChildren(shelvesBox(topics));
  fitShelves();
  syncHeaderHeight();
}
function shelfSelect(current, onChange) {
  const select = el('select');
  select.setAttribute('aria-label', 'shelf');
  const add1 = (value, label) => {
    const o = el('option', '', label);
    o.value = value;
    select.append(o);
  };
  add1('', 'Any shelf');
  for (const t of shelfTopics) add1(t.topic, 'shelf-' + t.topic);
  add1('__none', 'not on a shelf');
  select.value = current;
  select.addEventListener('change', () => { onChange(select.value); drawShelves(shelfTopics); });
  return select;
}
// A row's shelf filter: one shelf's topic, or "not on a shelf".
function onShelf(row, wanted) {
  const topic = String(row.shelf || '').replace(/^shelf-/, '');
  return wanted === '__none' ? !topic : topic === wanted;
}
async function refreshSummary() {
  const res = await api('/api/summary');
  if (!res.ok || !res.json) return;
  data.topics = res.json.topics;
  data.listing = res.json.listing;
  tierCounts = countTiers(rows);
  renderListing(data.listing);
  drawShelves(data.topics);
  setCount('review', String(rows.length));
}
// After a change on the Skills or Health tab the header, which every tab shows, is
// redrawn from fresh data, not from the rows of the last Review load (R24c). Only the
// header figures and the shelves are taken; the Review rows are read again when that
// tab opens.
async function refreshHeader() {
  const res = await api('/api/data');
  if (!res.ok || !res.json || !data) return;
  data.topics = res.json.topics;
  data.listing = res.json.listing;
  tierCounts = countTiers(res.json.rows);
  renderListing(data.listing);
  drawShelves(data.topics);
  setCount('review', String(res.json.rows.length));
}

let reviewCount = null;
function filterControls() {
  const bar = el('div', 'filters');
  const text = el('input');
  text.type = 'search';
  text.size = 28;
  text.placeholder = 'filter by text';
  const choice = (key, label, any, values) => {
    const select = el('select');
    select.setAttribute('aria-label', label);
    const first = el('option', '', any);
    first.value = '';
    select.append(first);
    for (const v of values) { const o = el('option', '', v); o.value = v; select.append(o); }
    select.addEventListener('change', () => { filters[key] = select.value; changed(); });
    return select;
  };
  const installers = [...new Set(rows.map((r) => r.installer.name))].sort();
  const differs = el('input');
  differs.type = 'checkbox';
  differs.addEventListener('change', () => { filters.differs = differs.checked; changed(); });
  text.addEventListener('input', () => { filters.text = text.value; changed(); });
  reviewCount = el('span', 'small');
  add(bar, text, choice('tier', 'tier', 'All tiers', ['installed', 'shelved', 'library', 'leftover']),
    choice('state', 'state', 'Any state', ['new', 'active', 'dormant', 'unused']),
    choice('origin', 'origin', 'Any origin', [...new Set(['own', 'third-party', ...rows.map((r) => r.origin)])]),
    choice('installer', 'installer', 'Any installer', installers),
    shelfSelect(filters.shelf, (v) => { filters.shelf = v; changed(); }),
    field('tier differs from the suggestion', differs), el('span', 'spacer'), reviewCount);
  return bar;
}
function changed() {
  pinned.clear();
  renderTable();
}
function tableHead() {
  const cols = [['name', 'Skill', false, 'namecol'], ['tier', 'Tier'], ['suggestion', 'Suggestion'], ['uses', 'Uses', true],
    ['last_used', 'Last used'], ['state', 'State'], ['tokens', 'Tokens', true], ['installed', 'Installed'], ['note', 'Note']];
  const tr = el('tr');
  for (const [key, label, num, cls] of cols) {
    const th = el('th', [num ? 'r' : '', cls || ''].filter(Boolean).join(' '));
    th.scope = 'col';
    th.setAttribute('aria-sort', sortKey === key ? (sortDir < 0 ? 'descending' : 'ascending') : 'none');
    th.append(button(label + (sortKey === key ? (sortDir < 0 ? ' \u25bc' : ' \u25b2') : ''), () => {
      if (sortKey === key) sortDir = -sortDir; else { sortKey = key; sortDir = key === 'tokens' || key === 'uses' || key === 'last_used' ? -1 : 1; }
      buildTable();
    }));
    tr.append(th);
  }
  return tr;
}
function buildTable() {
  const holder = document.getElementById('table');
  holder.replaceChildren();
  const table = el('table');
  const head = el('thead');
  head.append(tableHead());
  const body = el('tbody');
  body.id = 'rows';
  add(table, head, body);
  holder.append(table);
  renderTable();
}

function buildHeader() {
  const meta = document.getElementById('meta');
  meta.textContent = showable(data.usage.text);
  meta.setAttribute('title', showable(data.usage.text));
  const strip = document.getElementById('strip');
  strip.replaceChildren();
  const listing = el('div', 'listings');
  listing.id = 'listing';
  const side = el('div', 'side');
  side.id = 'side';
  add(strip, listing, side);
}

function build() {
  const app = document.getElementById('app');
  app.replaceChildren();
  buildHeader();
  if (data.warnings.length) {
    const list = el('ul', 'plain warnings small');
    for (const w of data.warnings) list.append(el('li', '', w));
    app.append(list);
  }
  if (!data.trash_available) app.append(el('p', 'small warnings', 'No trash-put command: moves that send a real folder to the trash are refused.'));
  const holder = el('div');
  holder.id = 'table';
  const empty = el('p', 'empty', 'No skill matches.');
  empty.id = 'empty';
  empty.hidden = true;
  const shelves = el('div');
  shelves.id = 'shelves-box';
  shelfTopics = data.topics;
  shelfFilter = () => filters.shelf;
  add(app, filterControls(), shelves, holder, empty);
  tierCounts = countTiers(rows);
  renderListing(data.listing);
  drawShelves(data.topics);
  setCount('review', String(rows.length));
  buildTable();
  syncHeaderHeight();
}

async function done() {
  const res = await api('/api/done', {});
  if (res.ok) {
    try { sessionStorage.removeItem('skillm-token'); } catch (_) { /* nothing kept */ }
  }
  const app = document.getElementById('app');
  app.replaceChildren(el('p', '', res.ok ? 'The dashboard has stopped. You can close this tab.' : 'Done failed: ' + ((res.json && res.json.error) || res.status)));
}

// While a tab builds its data the page asks the server what it is doing and says so
// (R45), with the seconds it has waited, so it never sits on a bare "Loading.".
function watchProgress(task) {
  const started = Date.now();
  let stopped = false;
  const tick = async () => {
    const res = await api('/api/progress?task=' + encodeURIComponent(task));
    const box = document.getElementById('loading');
    if (stopped || !box) return;
    const said = res.ok && res.json && res.json.text ? res.json.text : 'Loading';
    const seconds = Math.round((Date.now() - started) / 1000);
    box.textContent = said + (seconds >= 1 ? ' (' + seconds + ' s)' : '');
  };
  const timer = setInterval(tick, 500);
  tick();
  return () => { stopped = true; clearInterval(timer); };
}

async function load() {
  const stop = watchProgress('review');
  const res = await api('/api/data');
  stop();
  if (!res.ok || !res.json) {
    document.getElementById('app').replaceChildren(el('p', 'over', (res.json && res.json.error) || 'The data cannot be read.'));
    return;
  }
  data = res.json;
  rows = data.rows;
  pinned.clear();
  states.clear();
  build();
  if (!countsAsked) { countsAsked = true; loadCounts(); }
}
// The tab counts need every tab's size, so the page asks once, at the start, for the
// two other tabs' data and keeps only their counts; opening a tab still reads it fresh.
let countsAsked = false;
async function loadCounts() {
  const [listed, checked] = await Promise.all([api('/api/skills'), api('/api/health')]);
  if (listed.ok && listed.json && !skillsData) setCount('skills', String(listed.json.skills.length));
  if (checked.ok && checked.json && !healthData) setHealthCount(checked.json);
}


// The Skills and Health tabs (R43 to R45): each reads its data when it is opened
// (R45), every value goes in as text (R24d), and every change comes back as data.

let panelBusy = false;

function outcomeNotes(st) {
  const list = el('ul', 'plain small muted');
  for (const note of st.notes) list.append(el('li', '', note));
  return list;
}
function scanBlock(panel, st, redraw) {
  const p = st.prompt;
  const scan = p.scan || {};
  const id = scan.result_id ? ' (result ' + scan.result_id + ')' : '';
  panel.append(el('p', '', 'Scan: ' + (scan.verdict || scan.scanner || 'refused') + id));
  for (const [lines, cls] of [[scan.findings, 'plain small'], [scan.notes, 'plain small muted']]) {
    if (!lines || !lines.length) continue;
    const list = el('ul', cls);
    for (const line of lines) list.append(el('li', '', line));
    panel.append(list);
  }
  const body = p.payload;
  if (scan.text_id || body.shown_folder) {
    panel.append(button('Show SKILL.md', () => showOutcomeText(st, scan, redraw)));
  }
  if (p.kind === 'flagged' && scan.result_id) {
    const payload = Object.assign({}, body, { result_id: scan.result_id });
    const path = p.path === '/api/change' ? '/api/confirm' : p.path;
    add(panel,
      button('Confirm and go on', () => runChange(st, redraw, path, payload, p.onDone), { primary: true, disabled: panelBusy }),
      button('Cancel', () => closeOutcome(st, redraw)));
  } else if (!p.stored) {
    panel.append(button('Close', () => closeOutcome(st, redraw)));
  }
  if (st.text) panel.append(el('pre', 'skilltext', st.text));
  return panel;
}
async function showOutcomeText(st, scan, redraw) {
  const body = st.prompt.payload;
  const query = scan.text_id ? 'result=' + encodeURIComponent(scan.text_id)
    : 'name=' + encodeURIComponent(body.name) + '&folder=' + encodeURIComponent(body.shown_folder);
  const res = await api('/api/skill-text?' + query);
  const json = res.json || {};
  st.text = json.text !== null && json.text !== undefined ? json.text : json.problem || 'SKILL.md cannot be shown.';
  redraw();
}
function closeOutcome(st, redraw) {
  st.prompt = null;
  st.text = null;
  st.message = '';
  redraw();
}
function replacePanel(panel, st, redraw) {
  const p = st.prompt;
  panel.append(el('p', '', st.message));
  add(panel,
    button('Replace the link', () => runChange(st, redraw, p.path, Object.assign({}, p.payload, { replace_ok: true, replaces: p.replaces }), p.onDone), { primary: true, disabled: panelBusy }),
    button('Cancel', () => closeOutcome(st, redraw)));
  return panel;
}
// One change's outcome beside its control: the question it asks, its message and
// notes, and its undo or the reason it has none (R24f).
function outcome(st, redraw, extra) {
  const box = el('div');
  if (st.prompt) {
    const panel = el('div', 'panel');
    const kind = st.prompt.kind;
    if (kind === 'shelve' && extra && extra.shelvePanel) box.append(extra.shelvePanel(panel));
    else if (kind === 'confirm_replace') box.append(replacePanel(panel, st, redraw));
    else box.append(scanBlock(panel, st, redraw));
  }
  if (st.message) box.append(msgLine(st));
  if (st.notes && st.notes.length) box.append(outcomeNotes(st));
  if (st.undo && extra && extra.undo) box.append(button('undo', () => extra.undo(st.undo), { disabled: panelBusy }));
  if (st.noUndo) box.append(el('div', 'small muted', 'No undo: ' + st.noUndo));
  return box;
}
const ASKING = ['confirm_replace', 'flagged', 'blocked'];
async function runChange(st, redraw, path, body, onDone, scanning) {
  const work = startWork(st, redraw, scanning);
  st.prompt = null;
  st.text = null;
  st.notes = [];
  st.undo = null;
  st.noUndo = null;
  panelBusy = true;
  redraw();
  const res = await api(path, body);
  await endWork(work, res.json && res.json.steps);
  panelBusy = false;
  const result = res.json || {};
  if (!res.ok && !result.status) {
    st.message = result.error || 'The request failed.';
    st.status = 'failed';
  } else {
    st.message = result.message || '';
    st.status = result.status;
    st.notes = result.notes || [];
    if (result.status === 'done' || result.status === 'unchanged') {
      st.undo = result.undo;
      st.noUndo = result.no_undo;
      if (onDone) await onDone(result);
    } else if (ASKING.includes(result.status)) {
      st.prompt = { kind: result.status, scan: result.scan, payload: body, path, onDone, replaces: result.replaces };
    }
  }
  redraw();
  if (result.status === 'done') refreshHeader();
}

// Skills tab

let skillsData = null;
let skillRows = [];
const skillStates = new Map();
const skillEls = new Map();
const skillPinned = new Set();
const skillFilters = { text: '', origin: '', tier: '', scan: '', shelf: '' };
// The default order: installed, shelved, library, then by name (R45a).
let skillSort = 'tier';
let skillDir = 1;
let skillCount = null;
const skillSorters = {
  name: (r) => r.name.toLowerCase(),
  source: (r) => r.source.toLowerCase(),
  tier: (r) => (TIER_ORDER[r.tier] === undefined ? 9 : TIER_ORDER[r.tier]),
  tokens: (r) => r.active_tokens,
  desc: (r) => (r.description || '').toLowerCase(),
  vetted: (r) => (r.vetted ? r.vetted.state : ''),
  scan: (r) => scanResult(r),
};
function skillKey(row) { return row.name + '\u0000' + row.folder; }
function skillState(row) {
  const key = skillKey(row);
  if (!skillStates.has(key)) skillStates.set(key, {});
  return skillStates.get(key);
}
function scanResult(row) { return row.scan ? row.scan.verdict : 'none'; }
function skillVisible(row) {
  if (skillPinned.has(skillKey(row))) return true;
  const f = skillFilters;
  if (f.origin && row.origin !== f.origin) return false;
  if (f.tier && row.tier !== f.tier) return false;
  if (f.scan && scanResult(row) !== f.scan) return false;
  if (f.shelf && !onShelf(row, f.shelf)) return false;
  if (f.text) {
    const hay = [row.name, row.description, row.source, row.folder, row.clone].join(' ').toLowerCase();
    if (!hay.includes(f.text.toLowerCase())) return false;
  }
  return true;
}
function sortedSkills() {
  const key = skillSorters[skillSort];
  return skillRows.filter(skillVisible).sort((a, b) => {
    const x = key(a), y = key(b);
    if (x < y) return -skillDir;
    if (x > y) return skillDir;
    const n = a.name.toLowerCase(), m = b.name.toLowerCase();
    if (n !== m) return n < m ? -1 : 1;
    return skillKey(a) < skillKey(b) ? -1 : 1;
  });
}
function skillRedraw(row) { return () => refreshSkill(row); }
function skillNameCell(row) {
  const cell = el('td');
  const title = el('div', 'name');
  title.append(el('span', '', row.name));
  if (row.shadowed) title.append(el('span', 'badge', 'shadowed'));
  if (row.link === 'clone') title.append(el('span', 'badge', 'linked to its clone'));
  cell.append(title);
  cell.append(el('div', 'small', row.origin));
  return cell;
}
// A library row whose stored scan is `block` shows as blocked from the first load
// (R24e, R43): its findings and the SKILL.md control, and no tier control. The prompt
// it gets has no Close, since nothing would change on reopening. An installed or
// shelved row (a blocked `update`, or `--force`) keeps its control, so it can leave.
function skillStoredBlock(row) {
  if (row.tier !== 'library' || !row.scan || row.scan.verdict !== 'block') return null;
  return { kind: 'blocked', stored: true, scan: row.scan, payload: { name: row.name, shown_folder: row.folder } };
}
function skillSyncStoredBlock(row, st) {
  const stored = skillStoredBlock(row);
  if (stored && !st.prompt && st.status !== 'working') st.prompt = stored;
  else if (!stored && st.prompt && st.prompt.stored) st.prompt = null;
}
// The tier control of both tabs: one segmented group, the shelf and a `change` link
// under it when the skill is shelved (R45a).
function tierControl(row, onPick, disabled) {
  const wrap = el('div');
  const box = el('div', 'tiers');
  for (const tier of TIERS) {
    box.append(button(tier, () => onPick(tier), { disabled, pressed: row.tier === tier, tier }));
  }
  wrap.append(box);
  if (row.shelf) {
    const line = el('div', 'small nw');
    add(line, el('span', '', 'on ' + (String(row.shelf).startsWith('shelf-') ? '' : 'shelf-') + row.shelf + ' \u00b7 '),
      button('change', () => onPick('shelved'), { disabled, cls: 'lk' }));
    wrap.append(line);
  }
  return wrap;
}
function skillTierCell(row) {
  const cell = el('td');
  const st = skillState(row);
  skillSyncStoredBlock(row, st);
  const blocked = st.prompt && st.prompt.kind === 'blocked';
  if (!blocked) cell.append(tierControl(row, (tier) => onSkillTier(row, tier), panelBusy));
  cell.append(outcome(st, skillRedraw(row), {
    shelvePanel: (panel) => skillShelvePanel(panel, row, st),
    undo: (body) => skillChange(row, body, true),
  }));
  return cell;
}
function skillShelvePanel(panel, row, st) {
  const topics = skillsData.topics.map((t) => t.topic);
  const select = el('select');
  select.setAttribute('aria-label', 'topic');
  const preset = row.shelf || lastTopic || topics[0] || '';
  for (const topic of topics) {
    const option = el('option', '', topic);
    option.value = topic;
    if (topic === preset) option.selected = true;
    select.append(option);
  }
  const fresh = el('input');
  fresh.placeholder = 'or a new topic';
  if (preset && !topics.includes(preset)) fresh.value = preset;
  const hint = el('input');
  hint.placeholder = 'optional hint';
  hint.maxLength = 300;
  add(panel, el('p', '', 'Shelve ' + row.name + ' on which topic?'),
    field('Topic', select), field('New topic', fresh), field('Hint', hint));
  add(panel, button('Shelve', () => {
    const topic = (fresh.value.trim() || select.value || '').trim();
    if (!/^[a-z0-9]+(-[a-z0-9]+)*$/.test(topic)) {
      st.message = 'A topic is lowercase letters, digits and hyphens.';
      st.status = 'refused';
      refreshSkill(row);
      return;
    }
    lastTopic = topic;
    const payload = { tier: 'shelved', topic };
    if (hint.value.trim()) payload.hint = hint.value.trim();
    skillChange(row, payload);
  }, { primary: true, disabled: panelBusy }), button('Cancel', () => closeOutcome(st, skillRedraw(row))));
  return panel;
}
function onSkillTier(row, tier) {
  const st = skillState(row);
  st.undo = null;
  st.noUndo = null;
  if (tier === 'shelved') {
    st.prompt = { kind: 'shelve' };
    st.message = '';
    refreshSkill(row);
    return;
  }
  if (tier === row.tier) {
    st.message = row.name + ' is already ' + tier + '.';
    st.status = 'done';
    refreshSkill(row);
    return;
  }
  skillChange(row, { tier });
}
function skillChange(row, payload, isUndo) {
  const body = isUndo ? payload : Object.assign({ name: row.name, shown_tier: row.tier, shown_folder: row.folder, source: row.source }, payload);
  const scanning = row.origin === 'third-party' && body.tier !== 'library';
  return runChange(skillState(row), skillRedraw(row), '/api/change', body, (result) => applySkillRow(row, result), scanning);
}
function applySkillRow(row, result) {
  if (!result.row) return;
  const at = skillRows.findIndex((r) => skillKey(r) === skillKey(row));
  if (at >= 0) skillRows[at] = result.row;
  skillPinned.add(skillKey(result.row));
  const old = skillStates.get(skillKey(row));
  if (old && skillKey(row) !== skillKey(result.row)) skillStates.set(skillKey(result.row), old);
}
function skillSourceCell(row) {
  const cell = el('td', 'mono', row.source);
  const commit = row.vetted && row.vetted.commit ? row.vetted.commit.slice(0, 7) : '';
  if (commit) cell.append(el('div', 'small', 'commit ' + commit));
  return cell;
}
function skillVettedCell(row) {
  const cell = el('td');
  if (!row.clone) {
    cell.append(el('span', 'muted', '-'));
    return cell;
  }
  const v = row.vetted || { state: 'none', commit: null };
  if (v.state === 'ok') cell.append(el('span', 'tag v-pass', 'ok'));
  else if (v.state === 'changed') cell.append(el('span', 'tag v-block', 'changed since copy'));
  else if (v.state === 'missing') cell.append(el('span', 'tag v-block', 'copy missing'));
  else cell.append(el('span', 'small', 'none'));
  cell.append(el('div', 'small', 'clone ' + row.clone));
  if (v.state === 'changed' || v.state === 'missing') {
    cell.append(button('Reinstall', () => skillReinstall(row), { disabled: panelBusy, cls: 'sm rein' }));
  }
  return cell;
}
function skillReinstall(row) {
  const st = skillState(row);
  st.undo = null;
  const body = { name: row.name, source: row.clone };
  return runChange(st, skillRedraw(row), '/api/reinstall', body, (result) => applySkillRow(row, result), true);
}
function skillScanCell(row) {
  const cell = el('td');
  const scan = row.scan;
  if (!scan) {
    cell.append(el('span', 'small', row.clone ? 'not scanned yet' : '-'));
    if (row.rule_scan) cell.append(el('div', 'small', 'rule scan: ' + (row.rule_scan.passed ? 'passed' : 'refused') + ' (' + row.rule_scan.version + ')'));
    return cell;
  }
  const asks = scan.verdict === 'warn' || scan.verdict === 'incomplete';
  const confirmed = scan.confirmed_at ? ' \u00b7 confirmed ' + dateOf(scan.confirmed_at) : (asks ? ' \u00b7 not confirmed' : '');
  const line = el('div');
  add(line, el('span', 'tag v-' + scan.verdict, scan.verdict), el('span', 'small', ' ' + dateOf(scan.time) + confirmed));
  cell.append(line);
  if (scan.incomplete_reason) cell.append(el('div', 'small', 'reason: ' + scan.incomplete_reason));
  const details = el('details');
  details.open = scan.verdict === 'block';
  details.append(el('summary', '', scan.findings.length || scan.notes.length ? 'findings and notes' : 'result'));
  const list = el('ul', 'plain small');
  list.append(el('li', '', 'result ' + scan.result_id));
  if (row.rule_scan) list.append(el('li', '', 'rule scan: ' + (row.rule_scan.passed ? 'passed' : 'refused') + ' (' + row.rule_scan.version + ')'));
  for (const text of scan.findings) list.append(el('li', '', 'finding: ' + text));
  for (const text of scan.notes) list.append(el('li', '', 'note: ' + text));
  details.append(list);
  cell.append(details);
  return cell;
}
function buildSkillRow(row) {
  const tr = el('tr', skillPinned.has(skillKey(row)) ? 'changed' : '');
  const tokens = el('td', 'num', tokensText(row.idle_tokens) + ' / ' + tokensText(row.active_tokens));
  if (row.tokens_approximate) tokens.append(el('div', 'small', 'active from the file size'));
  const desc = el('td', 'desc');
  desc.append(descBlock(row, skillState(row), skillRedraw(row), ''));
  add(tr, skillNameCell(row), skillTierCell(row), skillSourceCell(row), skillScanCell(row),
    skillVettedCell(row), tokens, desc);
  return tr;
}
function refreshSkill(row) {
  const key = skillKey(row);
  const old = skillEls.get(key);
  const current = skillRows.find((r) => skillKey(r) === key);
  if (!old || !current) return;
  const fresh = buildSkillRow(current);
  old.replaceWith(fresh);
  skillEls.set(key, fresh);
}
function refreshAllSkills() { for (const row of skillRows) refreshSkill(row); }
function renderSkillRows() {
  const body = document.getElementById('skill-rows');
  body.replaceChildren();
  skillEls.clear();
  const shown = sortedSkills();
  for (const row of shown) {
    const tr = buildSkillRow(row);
    skillEls.set(skillKey(row), tr);
    body.append(tr);
  }
  document.getElementById('skill-empty').hidden = shown.length > 0;
  if (skillCount) skillCount.textContent = shown.length + ' of ' + skillRows.length;
}
function skillFilterBar() {
  const bar = el('div', 'filters');
  const text = el('input');
  text.type = 'search';
  text.size = 30;
  text.placeholder = 'filter by text';
  text.addEventListener('input', () => { skillFilters.text = text.value; skillFiltersChanged(); });
  const choice = (key, label, any, counts) => {
    const select = el('select');
    select.setAttribute('aria-label', label);
    const first = el('option', '', any);
    first.value = '';
    select.append(first);
    for (const value of Object.keys(counts)) {
      const option = el('option', '', value + ' (' + counts[value] + ')');
      option.value = value;
      select.append(option);
    }
    select.addEventListener('change', () => { skillFilters[key] = select.value; skillFiltersChanged(); });
    return select;
  };
  const f = skillsData.filters;
  skillCount = el('span', 'small');
  add(bar, text, choice('origin', 'origin', 'Any origin', f.origins), choice('tier', 'tier', 'All tiers', f.tiers),
    choice('scan', 'scan result', 'Any scan result', f.scans),
    shelfSelect(skillFilters.shelf, (v) => { skillFilters.shelf = v; skillFiltersChanged(); }),
    el('span', 'spacer'), skillCount);
  return bar;
}
function skillFiltersChanged() {
  skillPinned.clear();
  renderSkillRows();
}
function skillHead() {
  const cols = [['name', 'Skill'], ['tier', 'Tier'], ['source', 'Source'], ['scan', 'Last scan'],
    ['vetted', 'Vetted copy'], ['tokens', 'Tokens idle / active', true], ['desc', 'Description']];
  const tr = el('tr');
  for (const [key, label, num] of cols) {
    const th = el('th', num ? 'r' : '');
    th.scope = 'col';
    th.setAttribute('aria-sort', skillSort === key ? (skillDir < 0 ? 'descending' : 'ascending') : 'none');
    th.append(button(label + (skillSort === key ? (skillDir < 0 ? ' \u25bc' : ' \u25b2') : ''), () => {
      if (skillSort === key) skillDir = -skillDir; else { skillSort = key; skillDir = key === 'tokens' ? -1 : 1; }
      buildSkillTable();
    }));
    tr.append(th);
  }
  return tr;
}
function buildSkillTable() {
  const holder = document.getElementById('skill-table');
  holder.replaceChildren();
  const table = el('table');
  const head = el('thead');
  head.append(skillHead());
  const body = el('tbody');
  body.id = 'skill-rows';
  add(table, head, body);
  holder.append(table);
  renderSkillRows();
}
function buildSkills() {
  const app = document.getElementById('app');
  app.replaceChildren();
  setCount('skills', String(skillRows.length));
  if (skillsData.warnings.length) {
    const list = el('ul', 'plain warnings small');
    for (const w of skillsData.warnings) list.append(el('li', '', w));
    app.append(list);
  }
  const holder = el('div');
  holder.id = 'skill-table';
  const empty = el('p', 'empty', 'No skill matches.');
  empty.id = 'skill-empty';
  empty.hidden = true;
  const shelves = el('div');
  shelves.id = 'shelves-box';
  shelfTopics = skillsData.topics;
  shelfFilter = () => skillFilters.shelf;
  add(app, skillFilterBar(), shelves, holder, empty);
  drawShelves(skillsData.topics);
  buildSkillTable();
}
async function loadSkills() {
  const stop = watchProgress('skills');
  const res = await api('/api/skills');
  stop();
  if (!res.ok || !res.json) {
    document.getElementById('app').replaceChildren(el('p', 'over', (res.json && res.json.error) || 'The skills cannot be read.'));
    return;
  }
  skillsData = res.json;
  skillRows = skillsData.skills;
  skillStates.clear();
  skillPinned.clear();
  buildSkills();
}

// Health tab

let healthData = null;
const healthStates = new Map();
let healthLog = [];
const HEALTH_SHOWN = 5;
const healthExpanded = new Set();
let healthPassOpen = false;
const GROUP_LABELS = {
  state: 'State files', skills: 'Skills', links: 'Links', library: 'Library', shelves: 'Shelves',
  vetted: 'Vetted copies', duplicates: 'Shared names', leftovers: 'Leftovers',
};
function healthState(item) {
  const key = item.code + '|' + (item.folder || '') + '|' + (item.skill || '');
  if (!healthStates.has(key)) healthStates.set(key, {});
  return healthStates.get(key);
}
function healthControlBody(control) {
  return control.kind === 'reinstall'
    ? { name: control.name, source: control.source }
    : { name: control.name, folder: control.folder };
}
async function healthChange(item, control) {
  const st = healthState(item);
  const path = control.kind === 'reinstall' ? '/api/reinstall' : '/api/uninstall';
  const done = async (result) => {
    healthLog.push(result.message);
    await refreshHealth();
  };
  await runChange(st, renderHealth, path, healthControlBody(control), done, control.kind === 'reinstall');
}
function healthItem(item, control, fixText, mixed) {
  const li = el('li');
  const st = healthState(item);
  if (mixed) li.append(el('span', 'pill ' + item.severity, item.severity));
  li.append(el('span', '', (mixed ? ' ' : '') + item.message + ' '));
  if (control) li.append(button(control.kind === 'reinstall' ? 'Reinstall' : 'Uninstall', () => healthChange(item, control), { disabled: panelBusy, cls: 'sm ' + control.kind }));
  if (fixText) li.append(el('div', 'small mono', 'fix: ' + fixText));
  li.append(outcome(st, renderHealth));
  return li;
}
function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
function setHealthCount(d) {
  setCount('health', d.problems ? plural(d.problems, 'problem', 'problems') : 'ok', d.problems > 0);
}
// One group: its badge, its counts, the first five items and `show all N` for the rest.
function healthGroup(g, d) {
  const section = el('div', 'group');
  const kind = g.problems ? 'problem' : 'note';
  const head = el('h3');
  add(head, el('span', 'pill ' + kind, kind), el('span', '', GROUP_LABELS[g.group] || g.group),
    el('span', 'small', plural(g.problems, 'problem', 'problems') + ', ' + plural(g.notes, 'note', 'notes')));
  const list = el('ul');
  const items = [];
  d.checks.forEach((item, at) => { if (item.group === g.group) items.push([item, d.controls[at], d.fix_texts[at]]); });
  const all = healthExpanded.has(g.group) || items.length <= HEALTH_SHOWN;
  for (const [item, control, fixText] of all ? items : items.slice(0, HEALTH_SHOWN)) {
    list.append(healthItem(item, control, fixText, g.problems > 0 && g.notes > 0));
  }
  add(section, head, list);
  if (items.length > HEALTH_SHOWN) {
    const more = el('div', 'more');
    more.append(button(all ? 'show fewer' : 'show all ' + items.length, () => {
      if (all) healthExpanded.delete(g.group); else healthExpanded.add(g.group);
      renderHealth();
    }, { cls: 'lk more-link' }));
    section.append(more);
  }
  return section;
}
// The checks that found nothing, folded into one closed list.
function healthPassing(d) {
  const found = new Set(d.groups.map((g) => g.group));
  const passing = Object.keys(GROUP_LABELS).filter((key) => !found.has(key));
  if (!passing.length) return null;
  const details = el('details', 'group pass');
  details.open = healthPassOpen;
  details.addEventListener('toggle', () => { healthPassOpen = details.open; });
  details.append(el('summary', '', 'Passing checks (' + passing.length + ')'));
  const inner = el('div', 'inner');
  for (const key of passing) {
    const row = el('p', 'small');
    add(row, el('span', 'pill ok', 'ok'), el('span', '', ' ' + GROUP_LABELS[key] + ': nothing to report'));
    inner.append(row);
  }
  details.append(inner);
  return details;
}
function renderHealth() {
  const box = document.getElementById('health');
  if (!box) return;
  box.replaceChildren();
  const d = healthData;
  setHealthCount(d);
  const summary = el('p', 'small', plural(d.problems, 'problem', 'problems') + ', ' + plural(d.notes, 'note', 'notes') + '. Problems make ');
  summary.id = 'health-counts';
  add(summary, el('code', '', 'skillm doctor'), document.createTextNode(' exit 1; notes do not.'));
  box.append(summary);
  if (healthLog.length) {
    const list = el('ul', 'plain small');
    for (const line of healthLog) list.append(el('li', 'msg done', line));
    box.append(list);
  }
  if (!d.checks.length) box.append(el('p', 'muted', 'No problems found.'));
  for (const g of d.groups) box.append(healthGroup(g, d));
  const passing = healthPassing(d);
  if (passing) box.append(passing);
}
async function refreshHealth() {
  const res = await api('/api/health');
  if (res.ok && res.json) {
    healthData = res.json;
    renderHealth();
  }
}
async function loadHealth() {
  const app = document.getElementById('app');
  const stop = watchProgress('health');
  const res = await api('/api/health');
  stop();
  if (!res.ok || !res.json) {
    app.replaceChildren(el('p', 'over', (res.json && res.json.error) || 'The health checks cannot be read.'));
    return;
  }
  healthData = res.json;
  healthStates.clear();
  healthExpanded.clear();
  healthLog = [];
  const holder = el('div');
  holder.id = 'health';
  app.replaceChildren(holder);
  renderHealth();
}

// Tabs

const tabLoaders = { review: load, skills: loadSkills, health: loadHealth };
async function showTab(name) {
  for (const tab of document.querySelectorAll('nav .tab')) {
    if (tab.dataset.tab === name) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  }
  const loading = el('p', '', 'Loading.');
  loading.id = 'loading';
  document.getElementById('app').replaceChildren(loading);
  await tabLoaders[name]();
}
for (const tab of document.querySelectorAll('nav .tab')) {
  tab.addEventListener('click', () => showTab(tab.dataset.tab));
}
// A reload clears the rows' states, so it waits while any row holds something the
// owner would lose: a result, an undo, a question, an open note or description.
const KEPT_STATE = ['message', 'prompt', 'status', 'undo', 'noUndo', 'noteOpen', 'open', 'text'];
function pageAtRest() {
  if (working || panelBusy) return false;
  return [states, skillStates, healthStates].every((m) =>
    [...m.values()].every((st) => KEPT_STATE.every((k) => !st[k])));
}
let returning = false;
document.addEventListener('visibilitychange', async () => {
  if (document.visibilityState !== 'visible' || returning || !pageAtRest()) return;
  const open = [...document.querySelectorAll('nav .tab')].find((t) => t.getAttribute('aria-current') === 'page');
  returning = true;
  try { await tabLoaders[open ? open.dataset.tab : 'review'](); } finally { returning = false; }
});

document.getElementById('done').addEventListener('click', done);
load();
"""
