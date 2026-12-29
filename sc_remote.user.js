// ==UserScript==
// @name         SC Remote bridge
// @namespace    sc-remote.local
// @version      2.5
// @description  Lets remote_sc.py show SoundCloud and Bandcamp on your phone, control playback and search SoundCloud.
// @match        https://soundcloud.com/*
// @match        https://w.soundcloud.com/player/*
// @match        https://bandcamp.com/*
// @match        https://*.bandcamp.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM.xmlHttpRequest
// @connect      127.0.0.1
// @updateURL    http://127.0.0.1:__PORT__/sc-remote.user.js
// @downloadURL  http://127.0.0.1:__PORT__/sc-remote.user.js
// ==/UserScript==

/*
 * Three parts:
 *  - pageMain() runs inside the SoundCloud page itself (injected <script>), where it
 *    can reach SoundCloud's internal play manager. It reports state and runs commands.
 *    It also covers SoundCloud's embedded player (w.soundcloud.com iframes on other
 *    sites), which has a simpler play manager of its own.
 *  - bandcampMain() does the same on Bandcamp, where the page's own DOM (player
 *    buttons, track list, <audio>) is all it needs.
 *  - The rest runs in the userscript sandbox and relays between the page and the
 *    local remote_sc.py server (GM_xmlhttpRequest isn't subject to the page's CORS).
 * They only exchange JSON strings via DOM events, which works the same in
 * Violentmonkey, Tampermonkey and Greasemonkey, in Firefox and Chrome. The event
 * names carry the server's port, so a test copy of the script talking to another
 * port can run in the same tab without the two answering each other's events.
 */

function pageMain() {
  'use strict';
  const EV = 'scremote__PORT__';
  let req = null, pm = null;
  const WIDGET = location.hostname === 'w.soundcloud.com';  // the embedded player
  const isMain = e => typeof e.toggleCurrent === 'function' && typeof e.getQueue === 'function'
    && typeof e.setCurrentItem === 'function' && typeof e.getCurrentSound === 'function';
  const isWidget = e => typeof e.getSounds === 'function' && typeof e.getCurrentSound === 'function'
    && typeof e.toggle === 'function' && typeof e.playNext === 'function';

  // SoundCloud is a webpack app; borrow its module require to find the play manager.
  function playManager() {
    if (pm) return pm;
    const wj = window.webpackJsonp;
    if (!req && wj && wj.push) {
      const id = 'scRemote' + Math.random().toString(36).slice(2);
      try { wj.push([[id], { [id]: (m, e, r) => { req = r; } }, [[id]]]); } catch (e) { /* not ready */ }
    }
    if (!req || !req.c) return null;
    for (const m of Object.values(req.c)) {
      for (const e of [m && m.exports, m && m.exports && m.exports.default]) {
        if (e && (WIDGET ? isWidget(e) : isMain(e))) return (pm = e);
      }
    }
    return null;
  }

  function artwork(a, size) {
    const url = a.artwork_url || (a.user && a.user.avatar_url) || '';
    return url.replace(/-(large|t\d+x\d+|crop|original)\.(jpg|png)/, '-' + size + '.$2');
  }

  function track(sound) {
    const a = sound.attributes || {};
    let artist = '';
    try { artist = sound.getDisplayArtist(); } catch (e) { /* older build */ }
    return {
      id: a.id || sound.id,
      title: a.title || '',
      artist: artist || (a.user && a.user.username) || '',
      art: artwork(a, 't120x120'),
      duration: (a.duration || 0) / 1000,
    };
  }

  const autoplay = () => (navigator.getAutoplayPolicy ? navigator.getAutoplayPolicy('mediaelement') : null);
  const soundId = x => (x.attributes || {}).id || x.id;

  // The embedded player: one track or playlist, no "Next up" beyond it, and no
  // likes (it isn't signed in to SoundCloud).
  function widgetState(p) {
    const sounds = Array.from(p.getSounds() || []), sound = p.getCurrentSound();
    const current = sounds.indexOf(sound), start = Math.max(0, current - 3);
    const s = {
      ready: true,
      playing: !!p.isPlaying(),
      autoplay: autoplay(),
      current,
      queueLength: sounds.length,
      queue: sounds.slice(start, start + 60).map((it, k) => Object.assign(track(it), { index: start + k })),
      liked: null,
    };
    if (sound) Object.assign(s, track(sound), { art: artwork(sound.attributes || {}, 't500x500'), position: sound.currentTime() / 1000 });
    return s;
  }

  function widgetRun(p, c) {
    const opts = { userAction: true };
    const sounds = Array.from(p.getSounds() || []), sound = p.getCurrentSound();
    if (c.cmd === 'playpause') p.toggle(sound, opts);
    else if (c.cmd === 'pause') { if (sound && p.isPlaying()) p.toggle(sound, opts); }
    else if (c.cmd === 'next') p.playNext();
    else if (c.cmd === 'prev') {
      // a single mix has nothing before it: back to the start, like SoundCloud's own button
      if (sound && (sounds.indexOf(sound) <= 0 || sound.currentTime() > 3000)) sound.seek(0);
      else p.playPrev();
    } else if (c.cmd === 'seek') { if (sound) sound.seek(Math.max(0, c.pos * 1000)); }
    else if (c.cmd === 'play') {
      let item = sounds[c.index];
      if (!item || (c.id && soundId(item) !== c.id)) item = sounds.find(x => soundId(x) === c.id);
      if (item) p.play(item, opts);
    }
  }

  function state() {
    const p = playManager();
    if (!p) return { ready: false };
    if (WIDGET) return widgetState(p);
    const models = (p.getQueue() || {}).models || [];
    const current = models.indexOf(p.getCurrentQueueItem());
    const start = Math.max(0, current - 3);
    const s = {
      ready: true,
      playing: p.isPlaying(),
      // "allowed" once the tab was clicked or autoplay is permitted for the site;
      // otherwise the browser refuses to start audio from our commands
      autoplay: autoplay(),
      current,
      queueLength: models.length,
      queue: models.slice(start, start + 60).map((it, k) => Object.assign(track(it.sound), { index: start + k },
                                                                         it.explicit ? { next: true } : {})),  // added with "Next up"
    };
    const sound = p.getCurrentSound();
    if (sound) {
      const like = document.querySelector('.playbackSoundBadge__like');
      Object.assign(s, track(sound), {
        art: artwork(sound.attributes || {}, 't500x500'),
        position: sound.currentTime() / 1000,
        liked: like ? like.classList.contains('sc-button-selected') : null,
      });
    }
    return s;
  }

  function run(c) {
    const p = playManager();
    if (!p) return;
    if (WIDGET) return widgetRun(p, c);
    const opts = { userInitiated: true };
    if (c.cmd === 'playpause') p.toggleCurrent(opts);
    else if (c.cmd === 'pause') { if (p.isPlaying()) p.pauseCurrent(opts); }  // never a toggle: safe to send twice
    else if (c.cmd === 'next') p.playNext(opts);
    else if (c.cmd === 'prev') p.playPrev(opts);
    else if (c.cmd === 'seek') { const ms = Math.max(0, c.pos * 1000); p.seekCurrentTo(() => ms); }
    else if (c.cmd === 'play') {
      const models = p.getQueue().models;
      let item = models[c.index];
      if (!item || (c.id && item.sound.id !== c.id)) item = models.find(m => m.sound.id === c.id);  // queue shifted
      if (item) p.setCurrentItem(item, opts);
    } else if (c.cmd === 'like') {
      const b = document.querySelector('.playbackSoundBadge__like');
      if (b) b.click();
      if (lists.likes) lists.likes.stale = true;  // reload the likes at the next search
    }
  }

  // --- search & library: the phone's search sheet (main site only) -----------
  // Results come from SoundCloud's API (api-v2), asked the way the site asks it:
  // its client id, plus the signed-in user's token. Tracks are then handed to the
  // play manager as SoundCloud's own models, exactly as its play / "Add to Next up"
  // buttons do. Model modules are found by their shape, as the play manager is.
  let mods = null;
  function modules() {
    if (mods) return mods;
    if (WIDGET || !playManager() || !req) return null;
    const f = {};
    const get = (e, k) => { try { return e.get(k); } catch (err) { return null; } };
    for (const m of Object.values(req.c)) {
      for (const e of [m && m.exports, m && m.exports && m.exports.default]) {
        if (!e) continue;
        if (typeof e === 'function' && e.prototype) {
          const t = e.prototype.resource_type;
          if (t === 'sound' && !f.Sound) f.Sound = e;
          else if (t === 'playlist' && !f.Playlist) f.Playlist = e;
          else if (t === 'system-playlist' && !f.SystemPlaylist) f.SystemPlaylist = e;
        } else if (typeof e === 'object') {
          if (!f.auth && typeof e.isLoggedIn === 'function' && typeof e.getAuthToken === 'function'
              && typeof e.currentUserId === 'function') f.auth = e;
          else if (!f.config && typeof e.get === 'function' && typeof e.set === 'function'
                   && /^https:\/\/api-v2\./.test(get(e, 'api_v2_host')) && typeof get(e, 'client_id') === 'string') f.config = e;
        }
      }
    }
    if (f.Sound && f.Playlist && f.auth && f.config) mods = f;
    return mods;
  }

  async function api(path, params) {
    const m = modules();
    const base = new URL(m.config.get('api_v2_host'));
    const u = new URL(path, base);  // `path` may be a next_href: a full api-v2 URL
    if (u.origin !== base.origin) throw new Error('unexpected API address');
    for (const [k, v] of Object.entries(params || {})) u.searchParams.set(k, v);
    u.searchParams.set('client_id', m.config.get('client_id'));
    const headers = { Accept: 'application/json' };
    if (m.auth.isLoggedIn()) headers.Authorization = 'OAuth ' + m.auth.getAuthToken();
    const r = await fetch(u, { headers, signal: AbortSignal.timeout(12000) });  // the server stops waiting after 15s
    if (!r.ok) throw new Error('SoundCloud answered ' + r.status);
    return r.json();
  }

  const raw = new Map();  // 'track:123' -> API object, so a play needn't ask again
  function keep(kind, o) {
    raw.delete(kind + ':' + o.id);
    raw.set(kind + ':' + o.id, o);
    if (raw.size > 6000) raw.delete(raw.keys().next().value);
    return o;
  }
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const playableJson = t => t.policy !== 'SNIP' && t.policy !== 'BLOCK';
  const playable = s => !s.isSnippetized() && !s.isBlocked();  // SoundCloud's own sound filter
  const plural = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');
  const SET_TYPES = { album: 'Album', ep: 'EP', single: 'Single', compilation: 'Compilation' };

  function trackItem(t) {
    keep('track', t);
    return {
      kind: 'track', id: t.id, title: t.title || '',
      artist: (t.publisher_metadata && t.publisher_metadata.artist) || (t.user && t.user.username) || '',
      art: artwork(t, 't120x120'), duration: (t.full_duration || t.duration || 0) / 1000, playable: playableJson(t),
      note: t.policy === 'SNIP' ? 'Preview only' : t.policy === 'BLOCK' ? 'Not available' : '',
    };
  }
  function setItem(p, kind) {  // playlists, albums and SoundCloud's own mixes
    keep(kind, p);
    const n = p.track_count != null ? p.track_count : (p.tracks || []).length;
    const type = kind === 'system-playlist' ? 'Mix' : SET_TYPES[p.set_type] || (p.is_album ? 'Album' : 'Playlist');
    return {
      kind, id: p.id, title: p.title || p.short_title || '', artist: (p.user && p.user.username) || p.made_for_username || '',
      art: artwork({ artwork_url: p.artwork_url || p.calculated_artwork_url, user: p.user }, 't120x120'),
      note: type + (n ? ' · ' + plural(n, 'track') : ''),
    };
  }
  function userItem(u) {
    keep('user', u);
    return {
      kind: 'user', id: u.id, title: u.username || '', artist: [u.city, u.country_code].filter(Boolean).join(', '),
      art: artwork({ artwork_url: u.avatar_url }, 't120x120'),
      note: u.track_count != null ? 'Artist · ' + plural(u.track_count, 'track') : 'Artist',
    };
  }
  function item(o) {
    if (o.kind === 'track') return trackItem(o);
    if (o.kind === 'playlist') return setItem(o, 'playlist');
    if (o.kind === 'system-playlist') return setItem(o, 'system-playlist');
    if (o.kind === 'user') return userItem(o);
    return null;
  }

  // The signed-in user's likes, playlists and history: fetched whole, then
  // filtered here as you type (SoundCloud's own likes filter works the same
  // way). The first load answers after a few seconds with what it has so far
  // ("partial"); later ones show the last copy while it is refreshed.
  const lists = {};  // scope -> {items, at, loading}
  const LIST_TTL = 5 * 60 * 1000;
  const PAGES = {
    likes: uid => ['users/' + uid + '/track_likes', o => o.track],
    playlists: () => ['me/library/all', o => o.playlist || o.system_playlist],
    history: () => ['me/play-history/tracks', o => o.track],
  };
  async function loadList(scope, into) {
    const [path, pick] = PAGES[scope](modules().auth.currentUserId());
    let url = path, params = { limit: 200, linked_partitioning: 1 };
    for (let page = 0; url && page < 40; page++) {  // 8000 likes at most
      const j = await api(url, params);
      params = {};
      for (const o of j.collection || []) { const x = pick(o); if (x && x.id != null) into.push(x); }
      url = j.next_href;
    }
  }
  async function library(scope) {
    if (!modules().auth.isLoggedIn()) throw new Error('Sign in to SoundCloud in the browser to see your ' + scope);
    const l = lists[scope] = lists[scope] || { items: [], ready: false, stale: false, at: 0, loading: null };
    if (!l.loading && (!l.ready || l.stale || Date.now() - l.at > LIST_TTL)) {
      const fresh = [];
      if (!l.ready) l.items = fresh;  // the first load fills in place, to show what has arrived
      l.stale = false;
      l.loading = loadList(scope, fresh)
        .then(() => Object.assign(l, { items: fresh, ready: true, at: Date.now() }))
        .finally(() => { l.loading = null; });
      l.loading.catch(() => {});  // a refresh failing in the background just keeps the last copy
    }
    if (!l.ready) await Promise.race([l.loading, wait(3500)]);  // throws if the first load failed
    return { items: l.items, partial: !l.ready };
  }

  const fold = s => (s || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
  function matches(o, words) {
    const text = fold([o.title, o.short_title, o.user && o.user.username, o.publisher_metadata && o.publisher_metadata.artist,
                       o.made_for_username].join(' '));
    return words.every(w => text.includes(w));
  }

  const PER_PAGE = 30;
  async function search(c) {
    const q = String(c.q || '').trim(), offset = Math.max(0, c.offset | 0);
    if (c.scope === 'all') {
      if (!q) return { items: [] };
      const j = await api('search', { q, limit: PER_PAGE, offset });
      const items = (j.collection || []).map(item).filter(Boolean);
      return { items, more: !!j.next_href && (j.collection || []).length === PER_PAGE };
    }
    if (!PAGES[c.scope]) throw new Error('unknown list');
    const { items, partial } = await library(c.scope);
    const words = fold(q).split(/\s+/).filter(Boolean), seen = new Set(), hits = [];
    for (const o of items) {
      const key = (o.kind || 'track') + ':' + o.id;
      if (seen.has(key) || !matches(o, words)) continue;  // history lists a track once per play
      seen.add(key);
      hits.push(o);
    }
    const page = hits.slice(offset, offset + 100).map(o => item(Object.assign({ kind: 'track' }, o))).filter(Boolean);
    return { items: page, more: hits.length > offset + 100, partial, total: hits.length, loaded: items.length };
  }

  // A playlist (or mix) with all its tracks: the API sends only the first few in
  // full, the rest as bare ids to look up 50 at a time.
  async function fullSet(kind, id) {
    const p = await api(kind === 'system-playlist' ? 'system-playlists/' + encodeURIComponent(id) : 'playlists/' + id, { representation: 'full' });
    const tracks = (p.tracks || []).slice(0, 1000);
    const bare = tracks.filter(t => !t.title).map(t => t.id), got = new Map();
    for (let i = 0; i < bare.length; i += 50) {
      for (const t of await api('tracks', { ids: bare.slice(i, i + 50).join(',') })) got.set(t.id, t);
    }
    p.tracks = tracks.map(t => (t.title ? t : got.get(t.id))).filter(Boolean);  // deleted tracks never come back
    p.track_count = p.tracks.length;
    return keep(kind, p);
  }

  async function open(c) {
    if (c.kind === 'user') {
      const u = raw.get('user:' + c.id) || await api('users/' + c.id);
      const tracks = [];
      let url = 'users/' + c.id + '/tracks', params = { limit: 100, linked_partitioning: 1 };
      for (let page = 0; url && page < 3 && tracks.length < 300; page++) {
        const j = await api(url, params);
        params = {};
        tracks.push(...(j.collection || []).filter(t => t.kind === 'track'));
        url = j.next_href;
      }
      return Object.assign(userItem(u), { items: tracks.map(trackItem) });
    }
    const p = await fullSet(c.kind, c.id);
    return Object.assign(setItem(p, c.kind), { items: p.tracks.map(trackItem) });
  }

  // SoundCloud keeps one model per id: `new Sound(json)` hands back the model the
  // page already has (with the queue, likes, ...) or makes it from our data.
  async function soundModel(id) {
    let t = raw.get('track:' + id);
    if (!t || !t.title) t = keep('track', await api('tracks/' + id));
    return new (modules().Sound)(t);
  }
  async function setModel(kind, id) {
    const m = modules();
    const p = await fullSet(kind, id);
    for (const t of p.tracks) new m.Sound(t).release();  // fill in tracks the page knew only by id
    const Model = kind === 'system-playlist' ? m.SystemPlaylist : m.Playlist;
    if (!Model) throw new Error("This SoundCloud version can't play mixes from the remote");
    return new Model(p);
  }
  const context = () => ({ restoreUrl: location.pathname, sourceInfo: {}, layoutInfo: {} });
  const NOT_PLAYABLE = 'SoundCloud only has a preview of that here';

  async function playNow(c) {
    const p = playManager();
    let source, target;
    if (c.kind === 'track') {
      target = await soundModel(c.id);
      // tapped inside a playlist: play the playlist from there, as soundcloud.com does
      source = c.inKind ? await setModel(c.inKind, c.in) : target;
      if (source !== target) target = source.getSounds().find(s => s.id === c.id) || target;
    } else {
      source = await setModel(c.kind, c.id);
      target = source.getSounds().find(playable);
    }
    if (!target || !playable(target)) throw new Error(NOT_PLAYABLE);
    p.playSource(source, target, context(), { userInitiated: true });
    if (p.getCurrentSound() !== target) throw new Error("SoundCloud didn't switch to it");
    // answer once it really plays, so the phone shows the right state at once
    for (let i = 0; i < 20 && !p.isPlaying(); i++) await wait(100);
    if (!p.isPlaying() && autoplay() && autoplay() !== 'allowed') {
      throw new Error('The browser is blocking playback: click the SoundCloud tab once, or allow autoplay for soundcloud.com');
    }
    return { ok: true };
  }

  async function playNext(c) {
    const p = playManager();
    const source = c.kind === 'track' ? await soundModel(c.id) : await setModel(c.kind, c.id);
    const add = source.getSounds().filter(playable);
    if (!add.length) throw new Error(NOT_PLAYABLE);
    // each goes in after the Next up items already waiting, so a playlist keeps its order
    for (const s of add) p.injectExplicitQueueItem(p.createExplicitQueueItem(source, s, context()));
    const what = c.kind === 'track' ? (source.get('title') || 'Track') : plural(add.length, 'track');
    return { ok: true, notice: what + ' added to Next up' };
  }

  const problem = err => (err && err.name === 'TimeoutError' ? 'SoundCloud took too long to answer' : String((err && err.message) || err));
  const ASYNC = { search, open, playnow: playNow, playnext: playNext };  // commands that answer with data
  const replies = [];  // their answers, sent with the next report
  // Searches may overlap, but plays and "Next up" additions run one by one, in the
  // order they were tapped, however long SoundCloud takes over each.
  let turn = Promise.resolve();
  function inTurn(job) {
    const asked = Date.now();
    const mine = turn.then(() => {
      if (Date.now() - asked > 14000) throw new Error('SoundCloud took too long');  // the phone has given up on it
      return job();
    });
    turn = mine.catch(() => {});
    return mine;
  }

  let done = 0;  // last command finished, reported back as "ack"
  function report() {
    let s;
    try { s = state(); } catch (e) { s = { ready: false, error: String(e) }; }
    s.ack = done;
    s.canPause = true;  // knows "pause" (older versions only toggle)
    if (!WIDGET) {
      try { s.search = !!modules(); s.signedIn = s.search && mods.auth.isLoggedIn(); } catch (e) { s.search = false; }
    }
    if (replies.length) s.replies = replies.splice(0);
    document.dispatchEvent(new CustomEvent(EV + '-state', { detail: JSON.stringify(s) }));
  }
  document.addEventListener(EV + '-poke', report);  // the relay asks; we answer right away

  const liked = () => {
    const b = document.querySelector('.playbackSoundBadge__like');
    return b ? b.classList.contains('sc-button-selected') : null;
  };

  document.addEventListener(EV + '-cmd', e => {
    let c;
    try { c = JSON.parse(e.detail); } catch (err) { return; }
    if (Object.prototype.hasOwnProperty.call(ASYNC, c.cmd)) {
      const answer = data => {
        replies.push({ seq: c.seq, data });
        document.dispatchEvent(new CustomEvent(EV + '-reply'));
      };
      (async () => {
        if (!modules()) throw new Error(WIDGET ? "An embedded player can't search" : "Couldn't find SoundCloud's player in this tab");
        const job = () => ASYNC[c.cmd](c);
        return c.cmd === 'playnow' || c.cmd === 'playnext' ? inTurn(job) : job();
      })().then(answer, err => { console.warn('[sc-remote]', err); answer({ error: problem(err) }); });
      return;
    }
    const before = liked();
    try { run(c); } catch (err) { console.warn('[sc-remote]', err); }
    if (c.cmd === 'like') {
      // the heart only flips once SoundCloud's server confirms; wait for it
      const t0 = Date.now();
      const wait = () => (liked() !== before || Date.now() - t0 > 1800) ? (done = c.seq) : setTimeout(wait, 100);
      wait();
    } else {
      done = c.seq;
    }
  });
}

function bandcampMain() {
  'use strict';
  const q = (s, root) => (root || document).querySelector(s);
  const qa = (s, root) => [...(root || document).querySelectorAll(s)];
  const text = e => (e ? e.textContent.trim().replace(/\s+/g, ' ') : '');
  const secs = t => { const p = (t || '').trim().split(':').map(Number); return p.length && !p.some(isNaN) ? p.reduce((s, x) => s * 60 + x, 0) : 0; };
  const cover = u => (u || '').replace(/_\d+\.(jpg|png)$/, '_5.$1');  // _5 = 700px
  const audio = () => qa('audio').find(a => a.currentSrc) || null;
  let tralbum = null;  // album/track data Bandcamp embeds in the page
  try { const el = q('[data-tralbum]'); if (el) tralbum = JSON.parse(el.dataset.tralbum); } catch (e) { /* none */ }
  let blocked = false;  // the browser refused to start audio we asked for

  // album/track pages have the inline player; fan/collection pages the bottom one
  const kind = () => (q('.inline_player') ? 'inline' : q('.carousel-player') ? 'carousel' : null);
  const buttons = () => (kind() === 'inline'
    ? { pp: '.inline_player .playbutton', next: '.inline_player .nextbutton', prev: '.inline_player .prevbutton' }
    : { pp: '.carousel-player .playpause', next: '.carousel-player .next', prev: '.carousel-player .prev' });
  const rows = () => qa('#track_table .track_row_view');

  // "Blu Boi, KARENINA - Vow" by "Blu Boi, KARENINA" -> "Vow"
  const tidy = (title, artist) => (artist && title.startsWith(artist + ' - ') ? title.slice(artist.length + 3) : title);

  function current() {
    const info = (tralbum && tralbum.trackinfo) || [];
    const i = rows().findIndex(r => r.classList.contains('current_track'));
    if (i >= 0) return i;
    const shown = text(q('.inline_player .title'));  // before anything played: the featured track
    const j = info.findIndex(t => t.title === shown);
    return j >= 0 ? j : (info.length === 1 ? 0 : -1);
  }

  function state() {
    const k = kind();
    if (!k) return { ready: false };
    const a = audio();
    const playing = !!a && !a.paused && !a.ended;
    if (playing) blocked = false;
    const s = { ready: true, playing, position: a ? a.currentTime : 0, autoplay: blocked ? 'disallowed' : 'allowed', queue: [], current: -1, queueLength: 0 };
    const dur = a && isFinite(a.duration) && a.duration > 0 ? a.duration : 0;
    if (k === 'inline') {
      const info = (tralbum && tralbum.trackinfo) || [];
      const albumArtist = (tralbum && tralbum.artist) || text(q('#name-section h3 span a'));
      const i = current(), t = info[i] || {};
      const artist = t.artist || albumArtist;
      Object.assign(s, {
        title: tidy(t.title || text(q('.inline_player .title')), artist),
        artist,
        album: (tralbum && tralbum.current && tralbum.current.title) || text(q('#name-section .trackTitle')),
        art: cover((q('#tralbumArt img') || {}).src || (q('meta[property="og:image"]') || {}).content),
        duration: dur || t.duration || secs(text(q('.inline_player .time_total'))),
        current: i,
        queueLength: rows().length,
        queue: rows().slice(0, 100).map((r, n) => {
          const ti = info[n] || {};
          const ar = ti.artist && ti.artist !== albumArtist ? ti.artist : '';
          return { index: n, num: n + 1, id: ti.id || null, art: '', artist: ar,
                   title: tidy(ti.title || text(q('.track-title', r)), ti.artist || ''),
                   duration: ti.duration || secs(text(q('.time', r))) };
        }),
      });
    } else {
      Object.assign(s, {
        title: (text(q('.carousel-player .info-progress .title')) || text(q('.carousel-player .now-playing .title'))).replace(/^\d+\.\s+/, ''),  // "2. Vow" -> "Vow"
        artist: text(q('.carousel-player .now-playing .artist span')),
        album: text(q('.carousel-player .now-playing .info .title')),
        art: cover((q('.carousel-player .now-playing img') || {}).src),
        duration: dur,
      });
    }
    return s;
  }

  function click(sel) { const el = q(sel); if (el) el.click(); }
  function checkStarted() {  // a paused <audio> a second after "play" = the browser blocked it
    setTimeout(() => { const a = audio(); if (!a || a.paused) blocked = true; }, 1200);
  }

  function run(c) {
    const a = audio(), b = buttons();
    if (c.cmd === 'playpause') {
      const starting = !a || a.paused, pp = q(b.pp);
      if (starting && a && pp && pp.classList.contains('busy')) {
        a.play().catch(() => { blocked = true; });  // Bandcamp's button sticks on "busy" after a refused start
      } else click(b.pp);
      if (starting) checkStarted();
    } else if (c.cmd === 'next') click(b.next);
    else if (c.cmd === 'prev') click(b.prev);
    else if (c.cmd === 'seek') {
      // just after a track change <audio> may not know its length yet; use the album data's
      const d = a && isFinite(a.duration) && a.duration > 0 ? a.duration : ((((tralbum && tralbum.trackinfo) || [])[current()]) || {}).duration;
      if (!a || !d) return;
      const go = () => { a.currentTime = Math.max(0, Math.min(c.pos, d - 1)); };
      // while a track is still loading, Bandcamp would overwrite the position; seek once it can play
      if (a.readyState >= 2) go(); else a.addEventListener('canplay', go, { once: true });
    }
    else if (c.cmd === 'play') {
      const info = (tralbum && tralbum.trackinfo) || [];
      let i = c.index;
      if (c.id && (info[i] || {}).id !== c.id) i = info.findIndex(t => t.id === c.id);  // list changed
      const row = rows()[i];
      if (!row) return;
      if (i === current()) { if (!a || a.paused) { click(b.pp); checkStarted(); } return; }  // clicking it again would pause
      const ps = q('.play_status', row);
      if (ps) { ps.click(); checkStarted(); }
    }
  }

  const EV = 'scremote__PORT__';
  let done = 0;  // last command finished, reported back as "ack"
  function report() {
    let s;
    try { s = state(); } catch (e) { s = { ready: false, error: String(e) }; }
    s.ack = done;
    document.dispatchEvent(new CustomEvent(EV + '-state', { detail: JSON.stringify(s) }));
  }
  document.addEventListener(EV + '-poke', report);  // the relay asks; we answer right away

  document.addEventListener(EV + '-cmd', e => {
    let c;
    try { c = JSON.parse(e.detail); } catch (err) { return; }
    try { run(c); } catch (err) { console.warn('[sc-remote]', err); }
    done = c.seq;
  });
}

(function () {
  'use strict';
  const WIDGET = location.hostname === 'w.soundcloud.com';  // SoundCloud's player embedded in another site
  if (window.top !== window && !WIDGET) return;  // only the main page, never ad/login iframes
  const SITE = /(^|\.)bandcamp\.com$/.test(location.hostname) ? 'bandcamp' : 'soundcloud';
  const SERVER = 'http://127.0.0.1:__PORT__';
  const EV = 'scremote__PORT__';
  const TAB = Math.random().toString(36).slice(2, 10);
  const gmRequest = typeof GM_xmlhttpRequest === 'function' ? GM_xmlhttpRequest
    : (typeof GM !== 'undefined' && GM.xmlHttpRequest);
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  function http(method, path, body, timeout) {
    return new Promise(resolve => {
      gmRequest({
        method, url: SERVER + path, data: body, timeout: timeout || 5000,
        headers: Object.assign({ 'X-SC-Remote': '1' }, body ? { 'Content-Type': 'application/json' } : {}),
        onload: r => resolve(r.status === 200 ? r.responseText : null),
        onerror: () => resolve(null),
        ontimeout: () => resolve(null),
      });
    });
  }

  function runAll(cmds) {
    for (const c of cmds || []) {
      if (ASKS.includes(c.cmd)) { asking++; askingUntil = Date.now() + 15000; }
      document.dispatchEvent(new CustomEvent(EV + '-cmd', { detail: JSON.stringify(c) }));
    }
  }
  const ASKS = ['search', 'open', 'playnow', 'playnext'];  // answered with data once SoundCloud has replied
  // While SoundCloud works on those we keep reporting, just with shorter holds: the
  // answer then goes out within moments, and other taps still get through meanwhile.
  let asking = 0, askingUntil = 0;
  document.addEventListener(EV + '-reply', () => { asking = Math.max(0, asking - 1); });
  function holdTime() {
    if (Date.now() > askingUntil) asking = 0;  // the server has given up on them
    return asking ? 0.15 : 1;
  }
  const parse = r => { try { return JSON.parse(r); } catch (e) { return null; } };
  let playedAt = 0;  // when this page last played, so a restarted server knows which tab was in use

  // Ask the site module for its state right now (DOM events run synchronously,
  // even between the page and the userscript sandbox).
  function snapshot() {
    let st = null;
    const grab = e => { st = e.detail; };
    document.addEventListener(EV + '-state', grab);
    document.dispatchEvent(new CustomEvent(EV + '-poke'));
    document.removeEventListener(EV + '-state', grab);
    const s = parse(st) || { ready: false };  // module not loaded yet
    if (s.playing) playedAt = Date.now() / 1000;
    s.playedAt = playedAt;
    s.site = SITE;
    s.doc = document.title.replace(/^[▶►︎️\s]+/, '');  // lets the server spot this tab in macOS Now Playing
    return JSON.stringify(s);
  }

  // One request at a time: send our state; the server holds the reply for up to
  // a second (less during a search), or answers at once with a command from the
  // phone; repeat. Paced by network replies rather than timers, so it keeps going in background tabs
  // (whose timers Chrome slows to once a minute), and it never has two requests
  // open (Tampermonkey in Chrome runs a script's requests one after another).
  async function loop() {
    for (;;) {
      const t0 = Date.now(), hold = holdTime();
      const r = parse(await http('POST', '/bridge/state?hold=' + hold + '&tab=' + TAB, snapshot(), 10000));
      if (!r) { await sleep(3000); continue; }  // server not running (yet)
      if (r.cmds && r.cmds.length) {
        runAll(r.cmds);
        // let the player settle, then report back (that confirms the command)
        if (r.cmds.some(c => !ASKS.includes(c.cmd))) await sleep(350);
      } else if (Date.now() - t0 < hold * 500) {
        await sleep(1000);  // an older server answers at once; don't spin
      }
    }
  }

  if (SITE === 'bandcamp') {
    bandcampMain();  // Bandcamp's DOM is enough; no need to enter the page itself
  } else {
    const s = document.createElement('script');
    s.textContent = '(' + pageMain + ')();';
    (document.head || document.documentElement).appendChild(s);
    s.remove();
  }
  if (WIDGET) {
    // a page can embed dozens of players; only one that has played joins the remote
    (async () => { while (!parse(snapshot()).playing) await sleep(1000); loop(); })();
  } else {
    loop();
  }
})();
