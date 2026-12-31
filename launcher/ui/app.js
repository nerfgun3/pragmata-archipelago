/* Pragmata AP launcher UI. Plain JS, no dependencies. All text goes through textContent (no innerHTML). */
(function () {
  'use strict';

  // ---------------------------------------------------------------- helpers
  const $ = (id) => document.getElementById(id);
  const $$ = (sel) => Array.prototype.slice.call(document.querySelectorAll(sel));
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === false || v == null) continue;
      if (k === 'class') el.className = v;
      else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
      else if (k === 'text') el.textContent = v;
      else if (v === true) el.setAttribute(k, '');
      else el.setAttribute(k, v);
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid == null || kid === false) continue;
      el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }
  function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); return el; }
  function g(obj, path, dflt) {
    let cur = obj;
    for (const k of path.split('.')) {
      if (cur == null || typeof cur !== 'object' || !(k in cur)) return dflt;
      cur = cur[k];
    }
    return cur === undefined ? dflt : cur;
  }
  function firstDefined(obj, paths) {
    for (const p of paths) { const v = g(obj, p, undefined); if (v !== undefined && v !== null) return v; }
    return undefined;
  }
  const PHASE_LABEL = {
    idle: 'Idle', saves_in: 'Preparing saves', runner_start: 'Starting runner', game_launch: 'Launching game',
    playing: 'Playing', game_exited: 'Game closed', runner_stop: 'Stopping runner',
    done: 'Done', needs_user: 'Needs your attention', unknown: 'Unknown'
  };
  const TIMELINE = ['saves_in', 'runner_start', 'game_launch', 'playing', 'game_exited', 'runner_stop', 'done'];
  const ACTIVE_PHASES = ['saves_in', 'runner_start', 'game_launch', 'playing', 'game_exited', 'runner_stop', 'needs_user'];

  // ---------------------------------------------------------------- token + api
  let token = '';
  (function initToken() {
    const m = /(?:^#|&)token=([^&]+)/.exec(location.hash || '');
    if (m) {
      token = decodeURIComponent(m[1]);
      try { sessionStorage.setItem('pragmata_token', token); } catch (e) { /* ignore */ }
      history.replaceState(null, '', location.pathname + location.search);
    } else {
      try { token = sessionStorage.getItem('pragmata_token') || ''; } catch (e) { /* ignore */ }
    }
  })();

  const net = { fails: 0, unauthorized: false };
  async function api(method, path, body) {
    const opts = { method, headers: { 'X-Pragmata-Token': token } };
    if (method === 'POST') { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body || {}); }
    let res;
    try { res = await fetch('/api/' + path, opts); } catch (e) { net.fails++; renderServiceBanner(); return { ok: false, error: 'network', text: 'Launcher service not reachable.' }; }
    net.fails = 0;
    if (res.status === 401) { net.unauthorized = true; renderServiceBanner(); return { ok: false, error: 'unauthorized', text: 'Not authorised.' }; }
    net.unauthorized = false;
    let doc = null;
    try { doc = await res.json(); } catch (e) { doc = { ok: false, error: 'bad_response', text: 'Unreadable response.' }; }
    doc._status = res.status;
    renderServiceBanner();
    return doc;
  }

  // ---------------------------------------------------------------- state
  const S = { overview: null, session: null, profiles: [], selected: null, roomChecks: {}, schema: null, tab: 'overview',
              cursor: 0, feedSeen: new Set(), logLines: [], paused: false, preflight: null, busy: {} };

  // ---------------------------------------------------------------- banners
  function renderServiceBanner() {
    const box = $('banners');
    let el = $('svc-banner');
    const down = net.fails >= 2, unauth = net.unauthorized;
    if (!down && !unauth) { if (el) el.remove(); return; }
    if (!el) { el = h('div', { id: 'svc-banner', class: 'banner error', role: 'alert' }); box.prepend(el); }
    el.textContent = down ? 'Launcher service stopped; reopen Pragmata AP.'
      : 'This window is not authorised for the launcher service; reopen Pragmata AP.';
  }
  function attentionList() {
    const out = [], seen = new Set();
    const add = (list) => (Array.isArray(list) ? list : []).forEach((a) => {
      if (!a || typeof a !== 'object') return;
      const key = (a.code || '') + '|' + (a.text || '');
      if (!seen.has(key)) { seen.add(key); out.push(a); }
    });
    add(g(S.session, 'attention', [])); add(g(S.session, 'status.attention', [])); add(g(S.overview, 'attention', []));
    return out;
  }
  function renderAttention() {
    // Player mode: short calm notes under the status. Dev mode: banners across the top.
    const notes = $('pl-notes');
    if (notes) {
      clear(notes);
      const demo = attentionList().find((a) => a.code === 'demo');
      if (E.demo) { E.demo.textContent = demo ? (demo.text || '') : ''; E.demo.hidden = !demo; }
      attentionList().filter((a) => a.code !== 'needs_user' && a.code !== 'demo').forEach((a) => {
        const lvl = a.level === 'error' || a.level === 'warn' ? a.level : 'info';
        notes.append(h('p', { class: 'note ' + lvl }, a.text || a.code || '', a.action ? h('span', { class: 'note-act', text: ' ' + a.action }) : null));
      });
    }
    const box = $('banners');
    box.querySelectorAll('.banner.att').forEach((n) => n.remove());
    if (!DEV.shown) return;
    attentionList().forEach((a) => {
      const lvl = a.level === 'error' || a.level === 'warn' ? a.level : 'info';
      box.append(h('div', { class: 'banner att ' + lvl, role: lvl === 'error' ? 'alert' : null },
        h('strong', { text: lvl === 'error' ? 'Problem:' : lvl === 'warn' ? 'Heads up:' : 'Note:' }),
        h('span', { text: a.text || a.code || '' }), a.action ? h('span', { class: 'act', text: a.action }) : null));
    });
  }

  // ---------------------------------------------------------------- tabs
  const TABS = ['overview', 'install', 'yaml', 'play', 'saves', 'console', 'report', 'guide'];
  function showTab(name) {
    S.tab = name;
    TABS.forEach((t) => {
      const sel = t === name;
      const b = $('tab-' + t);
      b.setAttribute('aria-selected', String(sel)); b.tabIndex = sel ? 0 : -1;
      $('p-' + t).hidden = !sel;
    });
    if (name === 'saves') refreshSavesTab();
    if (name === 'console') pollConsole();
    if (name === 'play') loadProfiles();
  }
  $('tabs').addEventListener('click', (e) => { const b = e.target.closest('[data-tab]'); if (b) showTab(b.dataset.tab); });
  $('tabs').addEventListener('keydown', (e) => {
    const i = TABS.indexOf(S.tab);
    let n = -1;
    if (e.key === 'ArrowRight') n = (i + 1) % TABS.length; else if (e.key === 'ArrowLeft') n = (i + TABS.length - 1) % TABS.length;
    else if (e.key === 'Home') n = 0; else if (e.key === 'End') n = TABS.length - 1;
    if (n >= 0) { e.preventDefault(); showTab(TABS[n]); $('tab-' + TABS[n]).focus(); }
  });

  // ---------------------------------------------------------------- generic UI bits
  function resultBox() { return h('pre', { class: 'out', hidden: true, tabindex: '0' }); }
  function showResult(box, doc) {
    box.hidden = false;
    const head = doc.ok === false ? 'FAILED: ' + (doc.text || doc.error || '') : (doc.text || 'OK');
    const rest = Object.assign({}, doc); delete rest._status; delete rest.text;
    box.textContent = head + '\n\n' + JSON.stringify(rest, null, 2);
  }
  function actionButton(label, path, box, opts) {
    opts = opts || {};
    const btn = h('button', { type: 'button', class: opts.cls || '' , text: label });
    btn.addEventListener('click', async () => {
      if (opts.confirm && !window.confirm(opts.confirm)) return;
      btn.disabled = true; const old = btn.textContent; btn.textContent = 'Working...';
      const doc = await api('POST', path, {});
      btn.disabled = false; btn.textContent = old;
      showResult(box, doc);
      if (opts.after) opts.after(doc);
      pollOverview();
    });
    return btn;
  }
  function field(label, input, help, id) {
    return h('div', { class: 'field' }, h('label', { for: id, text: label }), input, help ? h('div', { class: 'help', id: id + '-help', text: help }) : null);
  }

  // ---------------------------------------------------------------- Overview
  function checklist() {
    const ov = S.overview;
    const ext = g(ov, 'checklist', null);
    if (Array.isArray(ext)) return ext.map((c) => ({ key: c.code || c.key, label: c.label || c.code, state: c.state || (c.ok ? 'ok' : 'err'), text: c.text || '', fix: c.fix || c.action || '' }));
    const tri = (v) => (v === undefined ? 'warn' : v ? 'ok' : 'err');
    const need = (state, okText, badText, fix) => ({ state, text: state === 'ok' ? okText : state === 'warn' && !ov ? 'Waiting for the launcher service...' : badText, fix });
    const savesState = g(ov, 'saves.state', undefined);
    const savesSt = savesState === undefined ? 'warn' : savesState === 'idle' ? 'ok' : savesState === 'active' ? 'warn' : 'err';
    const room = S.selected ? S.roomChecks[S.selected] : null;
    const bool = (paths) => { const v = firstDefined(ov, paths); return v === undefined ? undefined : !!v; };
    return [
      Object.assign({ label: 'Steam found' }, need(tri(bool(['steam.ok', 'steam.found', 'layout.steam_found', 'steam_found'])), 'Steam is installed.', 'Steam was not found.', 'Install and sign in to Steam, then reopen this window.')),
      Object.assign({ label: 'Game found' }, need(tri(bool(['game.ok', 'game.found', 'layout.game_found', 'game_found'])), 'PRAGMATA is installed.', 'PRAGMATA was not found.', 'Install PRAGMATA through Steam and start it once.')),
      Object.assign({ label: 'Game version pinned' }, need(tri(bool(['install.exe_pinned', 'install.game_pinned', 'pins.exe', 'game.pinned'])), 'The game version matches what the mod supports.', 'The game was updated; the mod needs an update.', 'Do not start a session until the mod is updated. Item grants refuse on a different game version.')),
      Object.assign({ label: 'REFramework pinned' }, need(tri(bool(['install.loader_pinned', 'install.reframework_pinned', 'pins.loader', 'reframework.pinned'])), 'REFramework loader matches the pinned build.', 'REFramework differs from the pinned build.', 'Use Install to put the pinned REFramework build in place.')),
      Object.assign({ label: 'Mod installed' }, need(tri(bool(['install.ok', 'install.verified', 'install.installed'])), 'The mod is installed and verified.', 'The mod is not installed or does not verify.', 'Open Install and press Install, then Verify.')),
      Object.assign({ label: 'Steam Cloud off' }, need(tri(bool(['cloud.ok', 'cloud.confirmed_off', 'cloud.off'])), 'Steam Cloud is confirmed off for PRAGMATA.', 'Steam Cloud is not confirmed off.', 'Steam > PRAGMATA > Properties > General > untick "Keep game saves in the Steam Cloud", then confirm in Connect & Play.')),
      Object.assign({ label: 'Saves state' }, need(savesSt, 'Your real saves are in place.', savesState === 'active' ? 'A session is using AP saves right now.' : 'Saves need recovery.', savesState === 'active' ? 'Quit the game, then Stop & restore saves.' : 'Open Saves and press Recover.')),
      Object.assign({ label: 'Room reachable' }, need(!room ? 'warn' : room.ok ? 'ok' : 'err', 'The room answered.', room && !room.ok ? 'The room did not answer.' : 'No room has been checked yet.', 'Open Connect & Play, select a profile and press Check room.'))
    ];
  }
  function renderOverview() {
    const root = $('p-overview');
    const items = checklist();
    const allGreen = items.every((i) => i.state === 'ok');
    const phase = g(S.session, 'phase', 'idle');
    const active = ACTIVE_PHASES.includes(phase);
    clear(root).append(
      h('div', { class: 'card hero' },
        h('h2', { text: active ? 'A session is running' : allGreen ? 'Ready to play' : 'Almost there' }),
        h('p', { text: active ? 'Open Connect & Play for live status, or stop and restore your saves.' : allGreen ? 'Everything is set up. Your real saves stay safe and are restored when you quit.' : 'Fix the amber and red items below, then start playing.' }),
        h('div', { class: 'row', style: null }, h('button', { type: 'button', class: 'primary big', id: 'start-playing', disabled: !allGreen && !active, text: active ? 'Show session' : 'Start playing', onclick: () => { showTab('play'); if (!active) beginStart(); } }))),
      h('div', { class: 'card' }, h('h2', { text: 'Setup checklist' }),
        h('ul', { class: 'checks' }, items.map((i) => h('li', {},
          h('span', {}, h('span', { class: 'dot ' + i.state, 'aria-hidden': 'true' }), h('span', { class: 'state-label', text: i.state === 'ok' ? 'OK' : i.state === 'warn' ? 'Needs attention' : 'Problem' })),
          h('strong', { text: i.label }),
          h('span', {}, h('span', { text: i.text }), i.state !== 'ok' && i.fix ? h('div', { class: 'help fix', text: 'Fix: ' + i.fix }) : null))))));
    const v = g(S.overview, 'versions', null);
    $('versions').textContent = v ? ['world ' + (v.world || '?'), 'catalog ' + (v.catalog || '?'), 'launcher ' + (v.launcher || '?')].join(' | ') : '';
  }
  async function pollOverview() {
    const d = await api('GET', 'overview');
    if (d && d.ok !== false) { S.overview = d; if (S.tab === 'overview') renderOverview(); renderAttention(); if (S.tab === 'saves') renderSaves(); }
    else if (!S.overview && S.tab === 'overview') renderOverview();
  }

  // ---------------------------------------------------------------- Install
  function buildInstall() {
    const out = resultBox();
    $('p-install').append(
      h('div', { class: 'card' }, h('h2', { text: 'Mod install' }),
        h('p', { text: 'Installs the Pragmata AP mod (REFramework plus the Lua mod) into your game folder. Every file is hashed, and the launcher refuses to touch files it does not recognise.' }),
        h('p', { class: 'muted', text: 'Uninstall restores your original files exactly as they were before the first install. Close the game first; the launcher never closes it for you.' }),
        h('div', { class: 'row' },
          actionButton('Install', 'install', out, { cls: 'primary' }),
          actionButton('Verify', 'verify', out),
          actionButton('Uninstall', 'uninstall', out, { cls: 'danger', confirm: 'Uninstall the mod and restore your original files?' })),
        out));
  }

  // ---------------------------------------------------------------- Game & YAML
  const Y = { values: {}, name: '', timer: null };
  async function buildYaml() {
    const root = $('p-yaml');
    root.append(h('div', { class: 'card' }, h('p', { text: 'Loading options...' })));
    const sch = await api('GET', 'yaml/schema');
    if (sch.ok === false || !sch.options) { clear(root).append(h('div', { class: 'card' }, h('p', { class: 'err-text', text: 'Could not load the option schema.' }))); return; }
    S.schema = sch;
    try { Y.values = JSON.parse(localStorage.getItem('pragmata_yaml_values') || '{}'); Y.name = localStorage.getItem('pragmata_yaml_name') || ''; } catch (e) { Y.values = {}; }
    Y.values = Object.assign({}, sch.defaults, Y.values);
    const form = h('div', { class: 'card' }, h('h2', { text: 'Your options' }));
    const nameIn = h('input', { id: 'y-name', type: 'text', value: Y.name, autocomplete: 'off', spellcheck: 'false', 'aria-describedby': 'y-name-help' });
    nameIn.addEventListener('input', () => { Y.name = nameIn.value; yamlChanged(); });
    form.append(field('Player name', nameIn, 'Up to 16 characters. This is your slot name in the multiworld.', 'y-name'));
    sch.options.forEach((o) => form.append(optionField(o, Y.values, yamlChanged)));
    const pre = h('textarea', { id: 'y-preview', readonly: true, rows: '14', 'aria-label': 'YAML preview', spellcheck: 'false' });
    const msg = h('div', { class: 'err-text', id: 'y-err', role: 'alert' });
    const res = h('div', { class: 'small muted', id: 'y-res' });
    const save = h('button', { type: 'button', class: 'primary', id: 'y-save', text: 'Save YAML' });
    const copy = h('button', { type: 'button', id: 'y-copy', text: 'Copy' });
    save.addEventListener('click', async () => {
      const d = await api('POST', 'yaml/save', { name: Y.name, values: Y.values });
      res.textContent = d.ok ? 'Saved to ' + d.path : 'Not saved: ' + (d.text || d.error);
    });
    copy.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(pre.value); res.textContent = 'Copied.'; }
      catch (e) { pre.select(); res.textContent = document.execCommand && document.execCommand('copy') ? 'Copied.' : 'Select the text and copy it manually.'; }
    });
    root.replaceChildren(
      h('div', { class: 'grid2' }, form,
        h('div', {}, h('div', { class: 'card' }, h('h2', { text: 'YAML preview' }), pre, msg,
          h('div', { class: 'row' }, save, copy), res),
          h('div', { class: 'card small' }, h('h3', { text: 'Playing a multiworld' }),
            h('p', { text: 'Send this YAML file to the person hosting the multiworld. The host needs pragmata.apworld installed in their Archipelago to generate with your game.' }),
            h('p', { class: 'muted', text: 'Solo on this PC: you can host a local game yourself; the Guide tab explains how.' })))));
    window.__yamlRefs = { pre, msg };
    yamlChanged(true);
  }
  function optionField(o, vals, onch) {
    vals = vals || vals; onch = onch || yamlChanged;
    const id = 'y-' + o.key;
    let input;
    if (o.type === 'choice') {
      input = h('select', { id, 'aria-describedby': id + '-help' }, o.choices.map(([v, l]) => h('option', { value: v, selected: vals[o.key] === v, text: l })));
      input.addEventListener('change', () => { vals[o.key] = input.value; onch(); });
    } else if (o.type === 'toggle') {
      input = h('input', { id, type: 'checkbox', checked: !!vals[o.key], 'aria-describedby': id + '-help' });
      input.addEventListener('change', () => { vals[o.key] = input.checked; onch(); });
      return h('div', { class: 'field' }, h('label', { for: id }, input, ' ' + o.label), h('div', { class: 'help', id: id + '-help', text: o.help }));
    } else {
      const out = h('output', { for: id, text: String(vals[o.key]) });
      input = h('input', { id, type: 'range', min: String(o.min), max: String(o.max), value: String(vals[o.key]), 'aria-describedby': id + '-help' });
      input.addEventListener('input', () => { vals[o.key] = parseInt(input.value, 10); out.textContent = input.value; onch(); });
      return h('div', { class: 'field' }, h('label', { for: id }, o.label + ': ', out), input, h('div', { class: 'help', id: id + '-help', text: o.help }));
    }
    return field(o.label, input, o.help, id);
  }
  function yamlChanged(now) {
    try { localStorage.setItem('pragmata_yaml_values', JSON.stringify(Y.values)); localStorage.setItem('pragmata_yaml_name', Y.name); } catch (e) { /* ignore */ }
    clearTimeout(Y.timer);
    Y.timer = setTimeout(async () => {
      const refs = window.__yamlRefs; if (!refs) return;
      if (!Y.name) { refs.pre.value = ''; refs.msg.textContent = 'Enter a player name to see the YAML.'; return; }
      const d = await api('POST', 'yaml/render', { name: Y.name, values: Y.values });
      if (d.ok) { refs.pre.value = d.yaml; refs.msg.textContent = ''; } else { refs.pre.value = ''; refs.msg.textContent = d.text || d.error || 'Invalid options.'; }
    }, now ? 0 : 200);
  }

  // ---------------------------------------------------------------- Connect & Play
  function parseAddress(text) {
    let t = (text || '').trim();
    if (!t) throw new Error('Enter a host:port or an archipelago:// link.');
    let slot = null, password = null;
    if (/^[a-z]+:\/\//i.test(t)) {
      if (!/^archipelago:\/\//i.test(t)) throw new Error('Only archipelago:// links are supported.');
      t = t.slice('archipelago://'.length);
    }
    const at = t.lastIndexOf('@');
    if (at >= 0) {
      const cred = t.slice(0, at); t = t.slice(at + 1);
      const c = cred.indexOf(':');
      slot = decodeURIComponent(c >= 0 ? cred.slice(0, c) : cred) || null;
      password = c >= 0 ? decodeURIComponent(cred.slice(c + 1)) || null : null;
    }
    t = t.replace(/\/.*$/, '');
    let host = t, port = 38281;
    const m = /^(.*):(\d{1,5})$/.exec(t);
    if (m) { host = m[1]; port = parseInt(m[2], 10); }
    if (!host || port < 1 || port > 65535) throw new Error('Invalid host or port.');
    return { host: host.toLowerCase(), port, slot, password };
  }
  const P = { editing: null };
  function buildPlay() {
    const root = $('p-play');
    const list = h('div', { class: 'profiles', id: 'profile-list', role: 'group', 'aria-label': 'Profiles' });
    const f = {
      label: h('input', { id: 'pf-label', type: 'text', autocomplete: 'off' }),
      address: h('input', { id: 'pf-address', type: 'text', placeholder: 'archipelago.gg:38281 or archipelago://Slot@host:port', autocomplete: 'off', spellcheck: 'false' }),
      slot: h('input', { id: 'pf-slot', type: 'text', autocomplete: 'off' }),
      seed: h('input', { id: 'pf-seed', type: 'text', autocomplete: 'off', spellcheck: 'false' }),
      password: h('input', { id: 'pf-password', type: 'password', autocomplete: 'new-password', spellcheck: 'false' })
    };
    P.f = f;
    const roomOut = h('div', { id: 'room-out', class: 'small', role: 'status' });
    const editMsg = h('div', { class: 'small', id: 'edit-msg', role: 'status' });
    const checkBtn = h('button', { type: 'button', text: 'Check room', id: 'check-room' });
    checkBtn.addEventListener('click', async () => {
      let a; try { a = readAddress(); } catch (e) { roomOut.textContent = e.message; return; }
      checkBtn.disabled = true; roomOut.textContent = 'Asking the room...';
      const d = await api('POST', 'roominfo', { host: a.host, port: a.port });
      checkBtn.disabled = false;
      const key = P.editing ? P.editing.id : '_new';
      S.roomChecks[key] = d;
      if (d.ok === false) { roomOut.textContent = 'Room did not answer: ' + (d.text || d.error); return; }
      if (!f.seed.value && d.seed_name) f.seed.value = d.seed_name;
      const same = !f.seed.value || f.seed.value === d.seed_name;
      roomOut.textContent = 'Room OK. Seed: ' + d.seed_name + ' | Archipelago ' + (d.version || '?') + ' | ' + (d.password ? 'password required' : 'no password') + (same ? '' : ' | WARNING: differs from the profile seed (' + f.seed.value + '); this is a different multiworld, create a new profile.');
      if (S.tab === 'overview') renderOverview();
    });
    const saveBtn = h('button', { type: 'button', text: 'Save profile', id: 'save-profile' });
    saveBtn.addEventListener('click', saveProfile);
    f.address.addEventListener('change', () => { try { const a = parseAddress(f.address.value); f.address.value = a.host + ':' + a.port; if (a.slot && !f.slot.value) f.slot.value = a.slot; if (a.password) { f.password.value = a.password; editMsg.textContent = 'The password from the link was put in the password field (kept in memory only).'; } } catch (e) { editMsg.textContent = e.message; } });
    const newBtn = h('button', { type: 'button', text: 'New profile', onclick: () => editProfile(null) });
    const editor = h('div', { class: 'card' }, h('h2', { text: 'Profile' }),
      field('Name', f.label, 'Any label, for example "Friends run".', 'pf-label'),
      field('Room address', f.address, 'Paste host:port or an archipelago:// link. Rooms change port when they wake, so edit it any time.', 'pf-address'),
      field('Slot name', f.slot, 'Your player name in the multiworld.', 'pf-slot'),
      field('Seed name', f.seed, 'Filled in by Check room. It identifies the multiworld; a different seed needs a new profile.', 'pf-seed'),
      h('div', { class: 'row' }, checkBtn, saveBtn), roomOut, editMsg);
    const live = h('div', { id: 'live' });
    const startBtn = h('button', { type: 'button', class: 'primary big', id: 'start-btn', text: 'Start' });
    startBtn.addEventListener('click', beginStart);
    const stopOut = h('div', { class: 'small', id: 'stop-out', role: 'status' });
    const stopBtn = h('button', { type: 'button', class: 'danger', id: 'stop-btn', text: 'Stop & restore saves' });
    stopBtn.addEventListener('click', async () => {
      stopBtn.disabled = true;
      const d = await api('POST', 'session/stop', {});
      stopBtn.disabled = false;
      stopOut.textContent = d.ok === false ? (d.text || d.error) : (d.text || 'Stop requested. If the game is still running, quit it now; the launcher never closes your game.');
    });
    P.startBtn = startBtn; P.stopBtn = stopBtn; P.stopOut = stopOut; P.live = live;
    root.append(
      h('div', { class: 'grid2' },
        h('div', {}, h('div', { class: 'card' }, h('div', { class: 'row' }, h('h2', { text: 'Profiles' }), newBtn), list), editor),
        h('div', {}, h('div', { class: 'card' }, h('h2', { text: 'Start a session' }),
          field('Room password (if any)', f.password, 'Never saved. Sent once when you press Start, then cleared.', 'pf-password'),
          h('div', { class: 'row' }, startBtn, stopBtn), h('div', { id: 'start-msg', class: 'small', role: 'status' }), stopOut), live)));
  }
  function readAddress() { return parseAddress(P.f.address.value); }
  function editProfile(p) {
    P.editing = p;
    const f = P.f;
    f.label.value = p ? p.label : ''; f.address.value = p ? p.host + ':' + p.port : ''; f.slot.value = p ? p.slot : ''; f.seed.value = p ? p.seed_name : '';
    $('edit-msg').textContent = ''; $('room-out').textContent = '';
    renderProfiles();
  }
  function slug(s) { return (s || '').toLowerCase().replace(/[^a-z0-9._-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40); }
  async function saveProfile() {
    const f = P.f, msg = $('edit-msg');
    let a; try { a = readAddress(); } catch (e) { msg.textContent = e.message; return; }
    const base = P.editing || {};
    const label = f.label.value.trim() || f.slot.value.trim();
    const id = base.id || (slug(label) + '-' + slug(f.seed.value)).replace(/^-+|-+$/g, '') || 'profile';
    const data = Object.assign({ yaml_name: '', save_source: '', created_utc: '', notes: '' }, base, { id, label, slot: f.slot.value.trim(), seed_name: f.seed.value.trim(), host: a.host, port: a.port });
    const d = await api('POST', 'profiles', data);
    if (d.ok === false) { msg.textContent = 'Not saved: ' + (d.text || d.error); return; }
    msg.textContent = 'Profile saved.';
    S.selected = id; await loadProfiles(); const saved = S.profiles.find((x) => x.id === id); if (saved) P.editing = saved; renderProfiles();
  }
  async function loadProfiles() {
    const d = await api('GET', 'profiles');
    S.profiles = Array.isArray(d) ? d : (d.profiles || []);
    if (!S.selected && S.profiles.length) S.selected = S.profiles[0].id;
    if (!P.editing && S.selected) { const p = S.profiles.find((x) => x.id === S.selected); if (p) editProfile(p); }
    renderProfiles();
  }
  function renderProfiles() {
    const list = $('profile-list'); if (!list) return;
    clear(list);
    if (!S.profiles.length) list.append(h('p', { class: 'muted', text: 'No profiles yet. Fill in the form on the right and save one.' }));
    S.profiles.forEach((p) => list.append(h('button', { type: 'button', class: 'profile', 'aria-pressed': String(S.selected === p.id), onclick: () => { S.selected = p.id; editProfile(p); if (S.tab === 'overview') renderOverview(); } },
      h('strong', { text: p.label || p.id }), h('div', { class: 'small muted', text: p.slot + ' @ ' + p.host + ':' + p.port + '  |  seed ' + p.seed_name }))));
  }

  async function beginStart() {
    const msg = $('start-msg');
    if (!S.selected) { msg.textContent = 'Select or save a profile first.'; return; }
    P.startBtn.disabled = true; msg.textContent = 'Running preflight checks...';
    const d = await api('POST', 'session/preflight', { pid: S.selected });
    P.startBtn.disabled = false;
    S.preflight = d;
    const checks = Array.isArray(d.checks) ? d.checks : [];
    clear(msg);
    checks.filter((c) => DEV.shown || !c.ok).forEach((c) => msg.append(h('div', { class: c.ok ? 'yes' : 'err-text', text: (c.ok ? 'OK: ' : 'Problem: ') + (c.text || c.code) })));
    if (d.ok === false && !checks.length) { msg.textContent = d.text || d.error || 'Preflight failed.'; return; }
    if (!d.ok) return;
    openScopeDialog(d.scope || {});
  }
  function scopeRows(scope) {
    const rows = [['Seed', scope.seed], ['Slot', scope.slot], ['Save generation', scope.save_gen], ['Grants', scope.grants], ['Families', Array.isArray(scope.families) ? scope.families.join(', ') : scope.families]];
    const known = ['seed', 'slot', 'save_gen', 'grants', 'families'];
    Object.keys(scope).filter((k) => !known.includes(k)).forEach((k) => rows.push([k, typeof scope[k] === 'object' ? JSON.stringify(scope[k]) : scope[k]]));
    return rows;
  }
  function openScopeDialog(scope) {
    const dlg = $('scope-dialog');
    const cancel = h('button', { type: 'button', text: 'Cancel', onclick: () => dlg.close() });
    const go = h('button', { type: 'button', class: 'primary', text: 'Start', id: 'confirm-start' });
    go.addEventListener('click', async () => {
      go.disabled = true;
      const pw = P.f.password.value;
      const d = await api('POST', 'session/start', { pid: S.selected, password: pw || null, confirm_scope: scope });
      P.f.password.value = '';  // cleared from the DOM after start, success or not
      dlg.close();
      const msg = $('start-msg');
      msg.textContent = d.ok === false ? 'Could not start: ' + (d.text || d.error) : 'Starting...';
      pollSession();
    });
    clear(dlg).append(h('h2', { id: 'scope-title', text: 'Confirm session scope' }),
      h('dl', { class: 'scope' }, scopeRows(scope).map(([k, v]) => [h('dt', { text: k }), h('dd', { text: v == null ? '-' : String(v) })])),
      h('p', { text: "Pressing Start confirms this session's scope." }),
      h('p', { class: 'small muted', text: 'Your real saves are parked and restored when the session ends. The launcher never closes your game.' }),
      h('div', { class: 'row end' }, cancel, go));
    dlg.showModal(); go.focus();
  }

  function num(v) { return typeof v === 'number' ? v : (v == null ? '-' : v); }
  function renderLive() {
    const live = P.live; if (!live) return;
    const s = S.session || {};
    const phase = s.phase || 'idle';
    const st = s.status || s.snapshot || s;
    const act = ACTIVE_PHASES.includes(phase);
    P.startBtn.disabled = act; P.stopBtn.disabled = !(act || phase === 'done');
    const idx = TIMELINE.indexOf(phase);
    const tl = h('ol', { class: 'timeline', 'aria-label': 'Session phases' }, TIMELINE.map((p, i) => h('li', { class: phase === 'needs_user' ? '' : i < idx || phase === 'done' ? 'done' : i === idx ? 'cur' : '', 'aria-current': i === idx ? 'step' : null, text: PHASE_LABEL[p] })));
    if (phase === 'needs_user') tl.append(h('li', { class: 'bad', text: PHASE_LABEL.needs_user }));
    const connected = g(st, 'connection.connected', g(st, 'connected', null));
    const gates = g(st, 'gates', {});
    const gateNames = [['lim_eraser', 'Lim Eraser'], ['cleanse', 'Cleanse'], ['deletion_protocol', 'Deletion Protocol']];
    const yn = (v) => h('span', { class: v ? 'yes' : 'no', text: v ? 'yes' : (v === false || v === null ? 'no' : '-') });
    const gameRunning = s.game_running === true || g(S.overview, 'game_running', false) === true;
    clear(live).append(h('div', { class: 'card' }, h('h2', { text: 'Live status' }), tl,
      phase === 'idle' ? h('p', { class: 'muted', text: 'No session running.' }) : null,
      gameRunning && (phase === 'runner_stop' || phase === 'game_exited' || phase === 'needs_user') ? h('p', { class: 'err-text', text: 'Quit the game first; the launcher never closes your game. Waiting...' }) : null,
      h('div', { class: 'stats' },
        stat(connected === null ? '-' : connected ? 'Connected' : 'Disconnected', 'Archipelago server'),
        stat(num(g(st, 'checks.sent_distinct')) + ' / ' + num(g(st, 'checks.confirmed')), 'Checks sent / confirmed'),
        stat(num(g(st, 'items.receipts_journalled')) + ' / ' + num(g(st, 'items.grant_clean')), 'Items received / delivered'),
        stat(g(st, 'goal.goal_triggered', false) ? 'Reached' : g(st, 'goal.goal_sent', false) ? 'Sent' : 'Not yet', 'Goal')),
      h('h3', { text: 'Gates' }),
      h('table', {}, h('thead', {}, h('tr', {}, ['Ability', 'Received', 'Delivered', 'Owned'].map((x) => h('th', { text: x })))),
        h('tbody', {}, gateNames.map(([k, label]) => { const gt = gates[k] || {}; return h('tr', {}, h('td', { text: label }), h('td', {}, yn(gt.received)), h('td', {}, yn(gt.delivered)), h('td', {}, yn(gt.owned))); })))));
  }
  function stat(n, l) { return h('div', { class: 'stat' }, h('div', { class: 'n', text: String(n) }), h('div', { class: 'l', text: l })); }

  // ---------------------------------------------------------------- Saves
  function buildSaves() { $('p-saves').append(h('div', { id: 'saves-body' })); }
  function renderSaves() {
    const body = $('saves-body'); if (!body) return;
    const sv = g(S.overview, 'saves', null);
    const gens = sv && sv.gens ? sv.gens : {};
    clear(body).append(
      h('div', { class: 'card' }, h('h2', { text: 'Save status' }),
        h('p', { class: 'help', text: 'The game plays on a separate AP save folder. Your real saves are never touched.' })),
      h('div', { class: 'card' }, h('h2', { text: 'AP save generations per profile' }),
        Object.keys(gens).length ? h('table', {}, h('thead', {}, h('tr', {}, h('th', { text: 'Profile' }), h('th', { text: 'Generations' }))),
          h('tbody', {}, Object.entries(gens).map(([p, l]) => h('tr', {}, h('td', { text: p }), h('td', { class: 'mono', text: Array.isArray(l) ? l.map((x) => (typeof x === 'string' ? x : x.name || JSON.stringify(x))).join(', ') || '-' : String(l) })))))
          : h('p', { class: 'muted', text: 'No AP saves yet. They are created when a session ends.' }),
        h('p', { class: 'small muted', text: 'Do not switch saves in the middle of a seed. Steam Cloud must stay off.' })));
  }
  function refreshSavesTab() { pollOverview().then(renderSaves); }

  // ---------------------------------------------------------------- Console
  function buildConsole() {
    const feed = h('div', { class: 'feed', id: 'feed', tabindex: '0', role: 'log', 'aria-label': 'Item feed' });
    const log = h('div', { class: 'logtail', id: 'logtail', tabindex: '0', role: 'log', 'aria-label': 'Runner log' });
    const pause = h('button', { type: 'button', id: 'pause', text: 'Pause', 'aria-pressed': 'false' });
    pause.addEventListener('click', () => { S.paused = !S.paused; pause.textContent = S.paused ? 'Resume' : 'Pause'; pause.setAttribute('aria-pressed', String(S.paused)); });
    $('p-console').append(
      h('div', { class: 'card' }, h('div', { class: 'row' }, h('h2', { text: 'Feed' }), pause), feed,
        h('div', { class: 'row', style: null }, h('input', { type: 'text', disabled: true, 'aria-label': 'Send chat / !hint (coming soon)', placeholder: 'Send chat / !hint (coming soon)' }), h('button', { type: 'button', disabled: true, text: 'Send' })),
        h('div', { class: 'help', text: 'Send chat / !hint (coming soon)' })),
      h('div', { class: 'card' }, h('h2', { text: 'Runner log' }), log));
  }
  function appendLines(box, nodes) {
    if (!nodes.length) return;
    const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
    nodes.forEach((n) => box.append(n));
    while (box.childNodes.length > 500) box.removeChild(box.firstChild);
    if (stick && !S.paused) box.scrollTop = box.scrollHeight;
  }
  async function pollConsole() {
    if (S.tab !== 'console' && !ACTIVE_PHASES.includes(g(S.session, 'phase', 'idle'))) return;
    if (S.paused) return;
    const d = await api('GET', 'console?since=' + S.cursor);
    if (d.ok === false) return;
    const feed = Array.isArray(d.feed) ? d.feed : [], log = Array.isArray(d.log) ? d.log : [];
    const next = firstDefined(d, ['next', 'cursor']); if (typeof next === 'number') S.cursor = next;
    const fnodes = [];
    feed.forEach((e) => {
      const key = e.seq != null ? 'f' + e.seq : null;
      if (key && S.feedSeen.has(key)) return;
      if (key) S.feedSeen.add(key);
      const kind = ['sent', 'received', 'found'].includes(e.kind) ? e.kind : 'message';
      fnodes.push(h('div', { class: kind }, h('span', { class: 'tag', text: kind }), e.text || ''));
    });
    appendLines($('feed'), fnodes);
    appendLines($('logtail'), log.map((l) => h('div', { text: typeof l === 'string' ? l : (l.text || JSON.stringify(l)) })));
  }

  // ---------------------------------------------------------------- Report
  function buildReport() {
    const out = h('div', { class: 'small', role: 'status' });
    const btn = h('button', { type: 'button', class: 'primary', text: 'Collect logs for a bug report' });
    btn.addEventListener('click', async () => {
      const d = await api('POST', 'report', {});
      out.textContent = d._status === 501 ? 'Bug reports are coming soon.' : d.ok === false ? (d.text || d.error) : (d.text || JSON.stringify(d));
    });
    $('p-report').append(h('div', { class: 'card' }, h('h2', { text: 'Report a bug' }),
      h('p', { text: 'This will bundle the logs and state needed to diagnose a problem, with your user name, Steam id and room password removed. Nothing is uploaded; you choose where to send it.' }), btn, out));
  }

  // ---------------------------------------------------------------- Guide
  function buildGuide() {
    $('p-guide').append(h('div', { class: 'card guide' },
      h('h2', { text: 'Player guide' }),
      h('ol', {},
        h('li', {}, h('strong', { text: 'Install. ' }), 'Overview should show Steam and the game as green. Open Install and press Install, then Verify.'),
        h('li', {}, h('strong', { text: 'YAML. ' }), 'Game & YAML: pick your options, save the YAML and send it to the multiworld host.'),
        h('li', {}, h('strong', { text: 'Connect. ' }), 'Connect & Play: paste the room address, press Check room, save the profile. Type the room password if there is one.'),
        h('li', {}, h('strong', { text: 'Play. ' }), 'Press Start, confirm the scope, and the launcher points the game at your AP save folder and starts it through Steam. Pick the AP save in the game.'),
        h('li', {}, h('strong', { text: 'Stop. ' }), 'Quit the game normally. Your real saves come back automatically. Use Stop & restore saves if you want to end the session first.')),
      h('h3', { text: 'Success looks like' }),
      h('ul', {}, h('li', { text: 'Overview checklist all green; the pill at the top says Playing.' }), h('li', { text: 'Connect & Play shows Connected and the checks and items counters moving.' }), h('li', { text: 'After you quit, Saves says your real saves are in place.' })),
      h('h3', { text: 'Three hazards' }),
      h('div', { class: 'hazard' }, h('strong', { text: 'Steam Cloud. ' }), 'Keep it off for PRAGMATA, or Steam may overwrite saves. The launcher will not start without your confirmation.'),
      h('div', { class: 'hazard' }, h('strong', { text: 'Do not switch saves mid-seed. ' }), 'Always use the AP save for this profile; loading another save blocks item grants.'),
      h('div', { class: 'hazard' }, h('strong', { text: 'Game updates. ' }), 'If PRAGMATA updates, the mod stops granting items until it is updated. The checklist turns red.')));
  }

  // ---------------------------------------------------------------- polling
  async function pollSession() {
    const d = await api('GET', 'session');
    if (d && d.ok !== false) {
      S.session = d;
      const phase = d.phase || 'idle';
      const pill = $('phase-pill');
      pill.textContent = PHASE_LABEL[phase] || phase;
      pill.className = 'pill ' + (phase === 'playing' ? 'ok' : phase === 'needs_user' ? 'err' : ACTIVE_PHASES.includes(phase) ? 'warn' : '');
      renderLive(); renderPlayer(); renderAttention();
      if (DEV.built && S.tab === 'overview') renderOverview();
      if (DEV.built && ACTIVE_PHASES.includes(phase) && S.tab === 'console') pollConsole();
    } else if (net.fails >= 2) { $('phase-pill').textContent = 'Service stopped'; $('phase-pill').className = 'pill err'; }
  }
  function loop(fn, ms) { const run = async () => { try { await fn(); } catch (e) { /* keep polling */ } setTimeout(run, ms); }; run(); }

  // ---------------------------------------------------------------- player mode
  // Session line parts and the real phases that drive them.
  const PARTS = ['Prepare', 'Connect', 'Start', 'Play', 'Finish'];
  const PART_OF = { saves_in: 0, runner_start: 1, game_launch: 2, playing: 3, game_exited: 4, runner_stop: 4 };
  const PL = { starting: false, err: null, stopMsg: '', lastIdx: 0, reportMsg: '', panel: 'play', bgUrl: null, bgDone: false, wasConnected: false, back: false, room: '' };
  const E = {};

  function showPanel(name) {
    PL.panel = name;
    ['play', 'tracker', 'options', 'guide'].forEach((p) => { $('ppanel-' + p).hidden = p !== name; });
    if (name === 'tracker') refreshTracker();
    ['play', 'tracker', 'options'].forEach((p) => {
      const t = $('ptab-' + p), on = p === name;
      t.setAttribute('aria-selected', String(on)); t.tabIndex = on ? 0 : -1;
    });
    $('guide-link').setAttribute('aria-current', name === 'guide' ? 'page' : 'false');
  }

  function buildPlayer() {
    ['play', 'tracker', 'options'].forEach((p, i, arr) => {
      const t = $('ptab-' + p);
      t.addEventListener('click', () => showPanel(p));
      t.addEventListener('keydown', (e) => {
        if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
        const n = arr[(i + 1) % arr.length];
        showPanel(n); $('ptab-' + n).focus();
      });
    });
    $('guide-link').addEventListener('click', (e) => { e.preventDefault(); showPanel(PL.panel === 'guide' ? 'play' : 'guide'); });
    Object.assign(E, {
      fields: $('pl-fields'), address: $('pl-address'), slot: $('pl-slot'), password: $('pl-password'), play: $('pl-play'),
      status: $('pl-status'), seqEl: $('pl-seq'), seq: $$('#pl-seq li'), headline: $('pl-headline'), detail: $('pl-detail'), demo: $('pl-demo'),
      stop: $('pl-stop'), releaseHold: $('pl-release-hold'), forceStop: $('pl-force-stop'), stopMsg: $('pl-stopmsg'), errExtra: $('pl-err-extra'),
      report: $('pl-report'), back: $('pl-back'), room: $('pl-room'), form: $('session-form'),
      ferr: $('pl-ferr'), ferrText: $('pl-ferr-text'), ferrExtra: $('pl-ferr-extra'), freport: $('pl-freport'), freportMsg: $('pl-freport-msg')
    });
    E.address.addEventListener('change', () => {
      try { const a = parseAddress(E.address.value); if (a.slot && !E.slot.value) E.slot.value = a.slot; if (a.password && !E.password.value) E.password.value = a.password; } catch (e) { /* checked on Play */ }
    });
    E.play.addEventListener('click', doPlay);
    $('session-form').addEventListener('submit', (e) => { e.preventDefault(); doPlay(); });
    E.stop.addEventListener('click', async () => {
      E.stop.disabled = true;
      const d = await api('POST', 'session/stop', {});
      E.stop.disabled = false;
      PL.stopMsg = d.text || (d.ok === false ? d.error || '' : '');
      renderPlayer();
    });
    E.releaseHold.addEventListener('click', async () => {
      if (!window.confirm('Only do this when the intro is clearly over and the game is in the Shelter. Held items will then be delivered. Release them now?')) return;
      E.releaseHold.disabled = true;
      const d = await api('POST', 'session/release_hold', {});
      E.releaseHold.disabled = false;
      PL.stopMsg = d.text || (d.ok === false ? d.error || '' : '');
      renderPlayer();
    });
    E.forceStop.addEventListener('click', async () => {
      if (!window.confirm('The runner did not stop by itself. If you force-stop it, the last item delivery may be lost. Force-stop it now?')) return;
      E.forceStop.disabled = true;
      const d = await api('POST', 'session/force_stop', { confirmed: true });
      E.forceStop.disabled = false;
      PL.stopMsg = d.text || (d.ok === false ? d.error || '' : '');
      renderPlayer();
    });
    E.back.addEventListener('click', () => { PL.back = true; E.password.value = ''; renderPlayer(); E.address.focus(); });
    [E.report, E.freport].forEach((btn) => btn.addEventListener('click', async () => {
      btn.disabled = true; PL.reportMsg = 'Saving...'; renderPlayer();
      const d = await api('POST', 'report', {});
      btn.disabled = false;
      PL.reportMsg = d._status === 501 ? 'Bug reports are not available yet.'
        : [d.text, d.path].filter(Boolean).join(' ') || (d.ok === false ? (d.error || 'failed') : 'Saved.');
      renderPlayer();
    }));
    api('GET', 'last_play').then((d) => {
      if (d && d.ok !== false) {
        if (d.address && !E.address.value) E.address.value = d.address;
        if (d.slot && !E.slot.value) E.slot.value = d.slot;
        if (d.slot && OV.nameIn && !OV.nameIn.value) { OV.nameIn.value = d.slot; OV.name = d.slot; }
      }
    });
    buildGuide2();
  }

  async function doPlay() {
    if (PL.starting) return;
    PL.err = null; PL.stopMsg = ''; PL.reportMsg = ''; PL.back = false; PL.note = '';
    let a;
    try { a = parseAddress(E.address.value); } catch (e) { PL.err = { text: e.message }; renderPlayer(); return; }
    const slot = (E.slot.value.trim() || a.slot || '');
    if (!slot) { PL.err = { text: 'Enter your slot name.' }; renderPlayer(); return; }
    const pw = E.password.value || a.password || null;
    PL.starting = true; renderPlayer();
    const inputs = { address: E.address.value.trim(), slot, password: pw };
    PL.room = a.host + ':' + a.port + ' \u00b7 ' + slot;
    const d = await api('POST', 'play', inputs);
    E.password.value = '';  // never kept in the DOM
    if (d.ok === false && d.error === 'steam_restart_needed') {
      PL.starting = false; PL.err = null; renderPlayer();
      await steamRestartFlow(d, inputs);  // inputs (and the password) live only in this closure until the flow ends
      return;
    }
    PL.starting = false;
    PL.err = d.ok === false ? d : null;
    PL.note = (d.ok !== false && typeof d.note === 'string') ? d.note : '';  // e.g. an older seed was stored to make room
    renderPlayer();
    pollSession();
  }

  // One-click "restart Steam for me". The password stays in a closure variable only.
  function steamRestartFlow(first, inputs) {
    return new Promise((resolve) => {
      // Layout: one short reason, one line on what the button does, equal buttons right-aligned (Not now | Restart
      // Steam, like the Start dialog), a status line with a spinner while Steam restarts, and the title focused on
      // open so no button shows a focus ring.
      const dlg = h('dialog', { id: 'steam-dialog', 'aria-labelledby': 'steam-title', 'aria-describedby': 'steam-body' });
      const title = h('h2', { id: 'steam-title', tabindex: '-1', text: 'Restart Steam once' });
      const body = h('p', { id: 'steam-body', text: first.text || 'Steam has to restart once before the game can see your AP save.' });
      const ask = h('p', { class: 'hint', text: 'The launcher closes Steam, opens it again and starts the game. This takes about a minute.' });
      const prog = h('p', { id: 'steam-progress', class: 'progress', role: 'status', 'aria-live': 'polite', hidden: true });
      const yes = h('button', { type: 'button', class: 'primary', id: 'steam-yes', text: 'Restart Steam' });
      const no = h('button', { type: 'button', class: 'secondary', id: 'steam-no', text: 'Not now' });
      const row = h('div', { class: 'dlg-actions' }, no, yes);
      const self = h('p', { class: 'hint self', text: 'Prefer to do it yourself? Choose Not now, quit Steam (Steam menu > Exit), start it again and press Play.' });
      dlg.append(title, body, ask, prog, row, self);
      document.body.append(dlg);
      const step = (text, kind) => { prog.hidden = false; prog.textContent = text; prog.className = 'progress ' + (kind || 'busy'); };
      let busy = false, closed = false;
      const finish = () => {
        if (closed) return;
        closed = true;
        inputs = null;  // drop the password
        try { dlg.close(); } catch (e) { /* not open */ }
        dlg.remove();
        if (E.play) E.play.focus();
        resolve();
      };
      dlg.addEventListener('cancel', (e) => { if (busy) e.preventDefault(); else finish(); });
      no.addEventListener('click', finish);
      const failed = (text) => {
        busy = false; step(text, 'err'); yes.hidden = true;
        no.disabled = false; no.textContent = 'Close'; no.focus();
      };
      yes.addEventListener('click', async () => {
        busy = true; yes.disabled = true; no.disabled = true; ask.hidden = true; self.hidden = true;
        step('Closing Steam\u2026');
        const r = await api('POST', 'steam/restart', { confirmed: true });
        if (r.ok === false) { failed(r.text || r.error || 'Could not restart Steam.'); return; }
        for (;;) {
          await new Promise((res) => setTimeout(res, 1000));
          const s = await api('GET', 'steam/restart');
          if (s.state === 'closing') step('Closing Steam\u2026');
          else if (s.state === 'starting') step('Starting Steam\u2026');
          else if (s.state === 'done') { step('Steam is back. Starting the game\u2026'); break; }
          else if (s.state === 'failed') { failed(s.text || 'The Steam restart failed.'); return; }
          else if (s.ok === false && s.error === 'unauthorized') { busy = false; no.disabled = false; no.focus(); return; }
        }
        const again = inputs;
        busy = false;
        finish();
        if (!again) return;
        PL.starting = true; renderPlayer();
        const d2 = await api('POST', 'play', again);
        PL.starting = false;
        PL.err = d2.ok === false ? d2 : null;
        renderPlayer();
        pollSession();
      });
      dlg.addEventListener('close', () => { if (!busy) finish(); });
      dlg.showModal();
      // Focus the title, not a button: Edge ignores { focusVisible: false } and would draw the ring on open, which
      // makes the primary button look larger and offset. Tab still reaches Not now, then Restart Steam.
      title.focus();
    });
  }

  // ---------------------------------------------------------------- tracker tab (GET tracker; polled while the tab is open)
  const TK = { doc: null, filter: 'open', open: new Set(), busy: false };
  const TK_DOT = { done: 'Done', logic: 'In logic', locked: 'Not yet in logic', unknown: 'Unknown' };
  async function refreshTracker() {
    if (TK.busy) return;
    TK.busy = true;
    try { TK.doc = await api('GET', 'tracker'); } finally { TK.busy = false; }
    if (PL.panel === 'tracker') renderTracker();
  }
  function trkBar(t) {
    const pct = (n) => (t.total ? (100 * n / t.total).toFixed(2) + '%' : '0%');
    return h('span', { class: 'bar', 'aria-hidden': 'true' },
      h('i', { class: 'd', style: 'width:' + pct(t.done) }), h('i', { class: 'l', style: 'width:' + pct(t.logic) }));
  }
  function trkCounts(t) {
    return h('span', { class: 'cnt' }, `${t.done}/${t.total}`,
      t.logic ? h('span', { class: 'lg', text: ` ${t.logic} in logic` }) : null);
  }
  function trkCheck(c) {
    const hint = [c.needs && c.needs.length ? 'needs ' + c.needs.slice(0, 2).join(' or ') + (c.needs.length > 2 ? ' ...' : '') : '',
      c.unlocks_in ? 'opens in ' + c.unlocks_in : ''].filter(Boolean).join(' - ');
    return h('li', { class: 'chk', 'data-s': c.status },
      h('span', { class: 'dot', title: TK_DOT[c.status] || c.status }, h('span', { class: 'sr', text: TK_DOT[c.status] || c.status })),
      h('span', { class: 'nm', text: c.name }),
      hint ? h('span', { class: 'need', text: hint }) : null);
  }
  function renderTracker() {
    const root = clear($('trk-body'));
    const d = TK.doc;
    if (!d) { root.append(h('p', { class: 'hint', text: 'Loading...' })); return; }
    if (d.ok === false) {
      root.append(h('p', { class: 'trk-msg', text: d.text || d.error || 'The tracker is not available.' }));
      return;
    }
    const t = d.totals;
    const left = t.total - t.done;
    root.append(
      h('div', { class: 'trk-head' },
        h('p', { class: 'trk-sum' }, h('strong', { text: `${t.done} of ${t.total}` }), ' checks done'),
        trkBar(t),
        h('p', { class: 'hint', text: `${t.logic} reachable now, ${t.locked} not yet in logic` + (left === 0 ? '.' : '') }),
        d.logic && d.logic.ok === false ? h('p', { class: 'hint warm', text: (d.logic.text || 'Logic tracking is unavailable right now; done checks are still shown.') }) : null,
        h('div', { class: 'seg trk-filter', role: 'group', 'aria-label': 'Show' },
          ['open', 'all'].map((f) => h('label', {},
            h('input', { type: 'radio', name: 'trk-filter', value: f, checked: TK.filter === f, onchange: () => { TK.filter = f; renderTracker(); } }),
            h('span', { text: f === 'open' ? 'Missing' : 'All' }))))));
    d.sectors.forEach((s) => {
      const shown = (c) => TK.filter === 'all' || c.status !== 'done';
      const det = h('details', { class: 'sec', open: TK.open.has(s.key) },
        h('summary', {}, h('span', { class: 'sn', text: s.name }), trkCounts(s), trkBar(s)));
      det.addEventListener('toggle', () => { if (det.open) TK.open.add(s.key); else TK.open.delete(s.key); });
      s.areas.forEach((a) => {
        const checks = a.checks.filter(shown);
        if (!checks.length) return;
        det.append(h('div', { class: 'area' },
          h('h3', {}, h('span', { text: a.name }), trkCounts(a)),
          h('ul', {}, checks.map(trkCheck))));
      });
      if (!det.querySelector('.area')) det.append(h('p', { class: 'hint', text: 'Nothing missing here.' }));
      root.append(det);
    });
    const prog = d.received && d.received.progression;
    if (prog && Object.keys(prog).length) {
      root.append(h('p', { class: 'hint trk-got', text: 'Key items received: ' + Object.entries(prog).map(([k, v]) => (v > 1 ? `${k} x${v}` : k)).join(', ') }));
    }
  }

  function seqModel() {
    const s = S.session || {};
    const phase = s.phase || 'idle';
    const states = PARTS.map(() => 'todo');
    let state = 'ready', failIdx = -1, activeIdx = -1;
    if (phase in PART_OF) PL.lastIdx = PART_OF[phase];
    if (PL.err) {
      failIdx = Array.isArray(PL.err.checks) && PL.err.checks.some((c) => c && c.ok === false && c.code === 'room') ? 1 : 0;
    } else if (phase === 'needs_user') {
      failIdx = s.needs === 'runner' ? 4 : PL.lastIdx;
    } else if (phase === 'done') {
      states.fill('done'); state = 'done';
    } else if (phase in PART_OF) {
      activeIdx = PART_OF[phase];
    } else if (PL.starting) {
      activeIdx = 0;
    }
    if (failIdx >= 0) { states.forEach((_, i) => { states[i] = i < failIdx ? 'done' : i === failIdx ? 'fail' : 'todo'; }); state = 'error'; }
    else if (activeIdx >= 0) { states.forEach((_, i) => { states[i] = i < activeIdx ? 'done' : i === activeIdx ? 'active' : 'todo'; }); state = phase === 'playing' ? 'playing' : 'busy'; }
    return { states, state, phase };
  }

  function renderPlayer() {
    if (!E.play) return;
    const s = S.session || {};
    const m = seqModel();
    const active = ACTIVE_PHASES.includes(m.phase);
    const busy = PL.starting || (active && m.phase !== 'needs_user');
    E.play.disabled = PL.starting || active;
    E.play.textContent = PL.starting ? 'Working...' : 'Play';
    E.fields.disabled = PL.starting || active;
    const isDone = m.phase === 'done' && m.state !== 'error';
    if (m.phase !== 'done') PL.back = false;
    const sessionView = !PL.err && !PL.starting && (active || (m.phase === 'done' && !PL.back));
    E.form.hidden = sessionView;
    E.status.hidden = !sessionView;
    E.status.setAttribute('data-state', isDone ? 'done' : m.state);
    // form view: a pre-session error sits under Play
    const ferr = !sessionView && !!PL.err;
    E.ferr.hidden = !ferr;
    clear(E.ferrExtra);
    if (ferr) {
      E.ferrText.textContent = PL.err.text || PL.err.error || 'Something went wrong.';
      (Array.isArray(PL.err.checks) ? PL.err.checks.filter((c) => c && c.ok === false && c.text && c.text !== E.ferrText.textContent) : [])
        .forEach((c) => E.ferrExtra.append(h('p', { class: 'hint', text: c.text })));
      E.freport.hidden = !PL.err.error || ['bad_request', 'preflight'].includes(PL.err.error);
      E.freportMsg.textContent = PL.reportMsg; E.freportMsg.hidden = !PL.reportMsg;
    }
    if (!sessionView) { E.stopMsg.hidden = true; return busy; }
    // session view
    E.room.textContent = PL.room || (g(s, 'scope.host', '') ? g(s, 'scope.host', '') + ':' + g(s, 'scope.port', '') + ' \u00b7 ' + g(s, 'scope.slot', '') : (E.address.value.trim() + ' \u00b7 ' + E.slot.value.trim()));
    E.seq.forEach((li, i) => {
      li.setAttribute('data-s', m.states[i]);
      if (m.states[i] === 'active') li.setAttribute('aria-current', 'step'); else li.removeAttribute('aria-current');
    });
    const showSeq = active && !isDone;
    E.seqEl.hidden = !showSeq;
    if (showSeq) {
      let n = m.states.indexOf('active'); if (n < 0) n = m.states.indexOf('fail'); if (n < 0) n = 0;
      E.seqEl.setAttribute('aria-label', 'Step ' + (n + 1) + ' of ' + PARTS.length + ': ' + PARTS[n]);
    }
    E.headline.textContent = s.headline || 'Working...';
    const isErr = m.state === 'error';
    clear(E.errExtra);
    if (isErr && PL.reportMsg) E.errExtra.append(h('p', { class: 'hint', id: 'pl-report-msg', text: PL.reportMsg }));
    E.errExtra.hidden = !E.errExtra.childNodes.length;
    E.report.hidden = !isErr;
    let detail = '', warm = false;
    if (isErr && m.phase === 'needs_user') {
      const na = attentionList().find((x) => x.code === 'needs_user');
      detail = (na && (na.action || na.text)) || ''; warm = true;
    }
    if (m.phase === 'playing' && !isErr) {
      const st = s.status || {};
      const connected = g(st, 'connection.connected', false) === true;
      const feed = Array.isArray(st.feed) ? st.feed : [];
      const last = feed.length ? feed[feed.length - 1] : null;
      if (connected) PL.wasConnected = true;
      if (connected) detail = 'Connected' + (last && last.text ? ' \u00b7 ' + last.text : '');
      else if (PL.wasConnected) { detail = 'Not connected, reconnecting\u2026'; warm = true; }
      else detail = 'Connecting\u2026';
    }
    if (!detail && PL.note && active && !isDone) detail = PL.note;
    E.detail.textContent = detail;
    E.detail.className = 'val' + (warm ? ' warm' : '');
    E.detail.hidden = !detail;
    $('pl-conn-row').hidden = !detail;
    E.stop.hidden = !active || isDone;
    E.back.hidden = !isDone;
    E.releaseHold.hidden = !(active && !isDone && g(S.session, 'status.tutorial.hold', 'off') === 'waiting_for_intro_end');
    E.forceStop.hidden = !(active && !isDone && s.needs === 'runner');
    E.stopMsg.textContent = PL.stopMsg;
    E.stopMsg.hidden = !PL.stopMsg;
    if (m.phase === 'done' && !PL.bgDone) { PL.bgDone = true; loadBackground(); }
    if (m.phase !== 'done') PL.bgDone = false;
    if (m.phase !== 'playing') PL.wasConnected = false;
    return busy;
  }

  // ---------------------------------------------------------------- guide (inline, reachable from the header link)
  function buildGuide2() {
    const item = (lead, text) => h('li', null, lead ? h('strong', { text: lead + ' ' }) : null, text);
    $('ppanel-guide').append(h('div', { class: 'col wide' },
      h('h2', { text: 'Guide' }),
      h('ol', { class: 'steps' },
        item('', 'Paste the room address (or the archipelago:// link), your slot name and the password if there is one.'),
        item('', 'Press Play. The launcher connects and starts PRAGMATA with a fresh AP save. Start a New Game and play the intro; your items arrive once it ends.'),
        item('', 'Quit the game when you are done. The session ends by itself; your AP save stays in its own folder and your normal saves are never touched.'),
        item('', 'Options: pick your settings and save the YAML. Send it to the person hosting the multiworld.'),
        item('', 'Hints and chat: use the Archipelago Text Client from the Archipelago Launcher.')),
      h('h3', { text: 'Worth knowing' }),
      h('ul', { class: 'plain' },
        item('Do not start PRAGMATA from Steam', 'during an AP session; use Play. Keep Steam Cloud off for PRAGMATA.'),
        item('Game updates.', 'A game update means waiting for a mod update; item grants refuse on a different game version.')),
      h('h3', { text: 'If something goes wrong' }),
      h('ul', { class: 'plain' },
        item('', 'If Play stops with a red message, it names one thing to fix. Fix that, then press Play again.'),
        item('', 'After a crash, start the launcher again; it tidies up by itself and tells you what it did.'),
        item('', 'Still stuck? Press "Save a report". It makes a zip with the launcher and game logs and the mod\'s status, with your Windows user name, Steam ID, room password and local network addresses removed. It is saved in the launcher\'s reports folder (the report tells you where); open it yourself before you send it to the host.'))));
  }

  // ---------------------------------------------------------------- options (generated from GET yaml/schema)
  const GROUPS = [['Player', []], ['Logic', ['progression_balancing', 'accessibility', 'early_abilities']],
    ['World', ['scan_upgrades', 'stamp_club_checks', 'training_sim_checks', 'data_log_checks']], ['More', null]];
  function groupOf(key) {
    for (const [name, keys] of GROUPS) if (keys && keys.includes(key)) return name;
    return 'More';
  }
  const OV = { values: {}, name: '', sch: null, nameIn: null, timer: null, open: false, pre: null, res: null, showBtn: null };
  function firstSentence(t) {
    const m = /^(.*?[.!?])(\s|$)/.exec(t || '');
    const s = (m ? m[1] : (t || '')).trim();
    return s.length > 150 ? s.slice(0, 147) + '...' : s;
  }
  function optRow(label, hint, control, labelFor, labelId) {
    const lab = labelFor ? h('label', { for: labelFor, text: label }) : h('span', { class: 'l', id: labelId, text: label });
    return h('div', { class: 'row' }, h('div', { class: 'rl' }, lab, hint ? h('p', { class: 'hint', text: hint }) : null), control);
  }
  function optionRow(o) {
    const key = o.key, id = 'o-' + key, vals = OV.values;
    const hint = firstSentence(o.help);
    if (o.type === 'choice') {
      if (o.choices.length === 1) {
        vals[key] = o.choices[0][0];
        return optRow(o.label, hint, h('p', { class: 'fixed' }, o.choices[0][1], h('span', { class: 'fixed-tag', text: 'fixed' })), null, id + '-l');
      }
      if (o.choices.length <= 3) {
        const seg = h('div', { class: 'seg', role: 'radiogroup', 'aria-labelledby': id + '-l' }, o.choices.map(([v, l]) => {
          const r = h('input', { type: 'radio', name: id, value: v, checked: vals[key] === v });
          r.addEventListener('change', () => { if (r.checked) { vals[key] = v; optChanged(); } });
          return h('label', {}, r, h('span', { text: l }));
        }));
        return optRow(o.label, hint, seg, null, id + '-l');
      }
      const sel = h('select', { id, class: 'w-lg' }, o.choices.map(([v, l]) => h('option', { value: v, selected: vals[key] === v, text: l })));
      sel.addEventListener('change', () => { vals[key] = sel.value; optChanged(); });
      return optRow(o.label, hint, sel, id);
    }
    if (o.type === 'multi') {
      // one checkbox per choice; the checked values are collected in choice order into an array (never free text)
      const cur = Array.isArray(vals[key]) ? vals[key] : [];
      const boxes = o.choices.map(([v, l]) => {
        const cb = h('input', { type: 'checkbox', value: v, checked: cur.includes(v) });
        cb.addEventListener('change', () => {
          vals[key] = boxes.filter((b) => b.checked).map((b) => b.value);
          optChanged();
        });
        cb.labelText = l;
        return cb;
      });
      const grp = h('div', { class: 'multi', role: 'group', 'aria-labelledby': id + '-l' },
        boxes.map((cb) => h('label', { class: 'multi-item' }, cb, h('span', { text: ' ' + cb.labelText }))));
      return optRow(o.label, hint, grp, null, id + '-l');
    }
    if (o.type === 'toggle') {
      const cb = h('input', { id, type: 'checkbox', role: 'switch', checked: !!vals[key] });
      const t = h('span', { class: 'sw-t', text: vals[key] ? 'On' : 'Off' });
      cb.addEventListener('change', () => { vals[key] = cb.checked; t.textContent = cb.checked ? 'On' : 'Off'; optChanged(); });
      return optRow(o.label, hint, h('label', { class: 'sw' }, cb, h('span', { class: 'track' }, h('span', { class: 'knob' })), t), id);
    }
    const out = h('output', { for: id, text: String(vals[key]) });
    const rg = h('input', { id, type: 'range', min: String(o.min), max: String(o.max), value: String(vals[key]) });
    rg.addEventListener('input', () => { vals[key] = parseInt(rg.value, 10); out.textContent = rg.value; optChanged(); });
    return optRow(o.label, hint, h('div', { class: 'range' }, rg, out), id);
  }
  function optChanged() {
    try { localStorage.setItem('pragmata_yaml_values', JSON.stringify(OV.values)); localStorage.setItem('pragmata_yaml_name', OV.name); } catch (e) { /* ignore */ }
    if (OV.open) { clearTimeout(OV.timer); OV.timer = setTimeout(renderYamlPreview, 200); }
  }
  async function renderYamlPreview() {
    const d = await api('POST', 'yaml/render', { name: OV.name, values: OV.values });
    OV.pre.textContent = d.ok ? d.yaml : '';
    if (!d.ok) OV.res.textContent = 'Not valid: ' + (d.text || d.error || 'check the options.');
    else if (OV.res.dataset.kind === 'err') OV.res.textContent = '';
    return d;
  }
  async function buildOptions() {
    const form = $('opts-form');
    const sch = await api('GET', 'yaml/schema');
    if (sch.ok === false || !sch.options) { form.append(h('p', { class: 'note warn', text: 'Could not load the options.' })); return; }
    OV.sch = sch;
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem('pragmata_yaml_values') || '{}'); OV.name = localStorage.getItem('pragmata_yaml_name') || ''; } catch (e) { saved = {}; }
    OV.values = Object.assign({}, sch.defaults);
    Object.keys(saved).forEach((k) => {
      if (!(k in sch.defaults)) return;
      const o = sch.options.find((x) => x.key === k);
      if (o && o.type === 'multi') {
        const ok = o.choices.map((c) => c[0]);
        if (Array.isArray(saved[k])) OV.values[k] = ok.filter((v) => saved[k].includes(v));
      } else if (typeof saved[k] === typeof sch.defaults[k]) OV.values[k] = saved[k];
    });
    if (!OV.name && E.slot && E.slot.value) OV.name = E.slot.value.trim();
    OV.nameIn = h('input', { id: 'o-name', class: 'mono w-md', type: 'text', spellcheck: 'false', value: OV.name });
    OV.nameIn.addEventListener('input', () => { OV.name = OV.nameIn.value; optChanged(); });
    const rows = { Player: [optRow('Player name', 'Up to ' + (sch.name_max || 16) + ' characters.', OV.nameIn, 'o-name')], Logic: [], World: [], More: [] };
    sch.options.forEach((o) => rows[groupOf(o.key)].push(optionRow(o)));
    GROUPS.forEach(([name]) => {
      if (!rows[name].length) return;
      form.append(h('fieldset', { class: 'grp' }, h('legend', { text: name }), rows[name]));
    });
    OV.pre = h('pre', { id: 'o-yaml', class: 'yaml mono', tabindex: '0', hidden: true });
    form.append(OV.pre);
    OV.res = h('p', { class: 'hint save-res', id: 'o-res', role: 'status' });
    OV.showBtn = $('show-yaml');
    $('save-yaml').after(OV.res);
    $('save-yaml').addEventListener('click', async () => {
      const b = $('save-yaml'); b.disabled = true;
      OV.res.dataset.kind = '';
      let d = await api('POST', 'yaml/render', { name: OV.name, values: OV.values });
      if (d.ok) d = await api('POST', 'yaml/save', { name: OV.name, values: OV.values });
      b.disabled = false;
      OV.res.dataset.kind = d.ok ? 'ok' : 'err';
      OV.res.textContent = d.ok ? 'Saved to ' + d.path + '. Send it to the person hosting the multiworld.' : 'Not saved: ' + (d.text || d.error);
    });
    OV.showBtn.addEventListener('click', async () => {
      OV.open = !OV.open;
      OV.pre.hidden = !OV.open;
      OV.showBtn.textContent = OV.open ? 'Hide YAML' : 'Show YAML';
      OV.showBtn.setAttribute('aria-expanded', String(OV.open));
      if (OV.open) { OV.res.dataset.kind = 'err'; await renderYamlPreview(); if (OV.res.dataset.kind === 'err' && OV.pre.textContent) OV.res.textContent = ''; }
    });
  }

  // ---------------------------------------------------------------- background image slot (latest Steam screenshot)
  // blob: object URL (CSP img-src 'self' blob:) rather than a data: URL: no base64 inflation of up to 15 MiB in a JS string.
  // Default (no screenshot yet): backdrop.svg, original art (no game assets).
  function showDefaultBackdrop() {
    const img = $('bg-img');
    img.onload = () => { $('win').setAttribute('data-bg', 'photo'); };
    img.onerror = () => { $('win').setAttribute('data-bg', 'plain'); };
    img.src = 'backdrop.svg';
  }
  async function loadBackground() {
    const info = await api('GET', 'background/info');
    if (!info || info.available !== true) { showDefaultBackdrop(); return; }
    try {
      const res = await fetch('/api/background', { headers: { 'X-Pragmata-Token': token } });
      if (!res.ok) { showDefaultBackdrop(); return; }
      const url = URL.createObjectURL(await res.blob());
      const img = $('bg-img');
      img.onload = () => { $('win').setAttribute('data-bg', 'photo'); };
      img.onerror = () => { showDefaultBackdrop(); };
      img.src = url;
      if (PL.bgUrl) URL.revokeObjectURL(PL.bgUrl);
      PL.bgUrl = url;
    } catch (e) { showDefaultBackdrop(); }
  }

  // ---------------------------------------------------------------- mode + init
  const DEV = { on: false, built: false, shown: false };
  function setDevView(show) {
    DEV.shown = show;
    $('dev').hidden = !show; $('player').hidden = show;
    const b = $('dev-toggle'); b.setAttribute('aria-pressed', String(show)); b.textContent = show ? 'Player view' : 'Dev view';
    if (show && !DEV.built) {
      DEV.built = true;
      buildInstall(); buildPlay(); buildSaves(); buildConsole(); buildReport(); buildGuide(); buildYaml();
      renderOverview(); renderSaves(); renderLive();
      loadProfiles(); pollOverview();
      loop(() => (DEV.shown && S.tab === 'console' ? pollConsole() : null), 1000);
      loop(() => (DEV.shown ? pollOverview() : null), 5000);
    }
    renderAttention();
  }
  async function init() {
    buildPlayer(); renderPlayer();
    buildOptions();
    loadBackground();
    loop(pollSession, 1000);
    loop(() => (PL.panel === 'tracker' ? refreshTracker() : null), 10000);
    loop(() => api('POST', 'ping', {}), 30000);
    const m = await api('GET', 'mode');
    if (m && m.dev === true) {
      DEV.on = true;
      $('devbar').hidden = false;
      $('dev-toggle').addEventListener('click', () => setDevView(!DEV.shown));
    }
  }
  init();
})();
