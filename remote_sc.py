#!/usr/bin/env python3
"""
remote_sc.py - control SoundCloud, Bandcamp and VLC on your Mac from your phone, Spotify-Connect style.

How it works
  A tiny web server on your Mac serves a remote-control page. Two modes:

  Full mode (with the sc_remote.user.js userscript in your browser)
    The userscript talks to SoundCloud's / Bandcamp's own player inside the
    tab, so the phone gets the cover, the queue or album track list (tap a
    track to play it), seeking (tap/drag the progress bar) and, on SoundCloud,
    the like button and search (all of SoundCloud, or your likes, playlists and
    history; play a result now or add it to Next up).

  Basic mode (no userscript, or no SoundCloud tab open)
    Buttons send macOS media-key events (play/pause, next, previous), which
    the browser routes to whatever is playing. "Now playing" (title, artist,
    cover, progress) comes from macOS's system-wide Now Playing info - the
    same data Control Center shows. If that private API ever breaks, it falls
    back to reading the SoundCloud tab title from Chrome/Safari.

  VLC
    Controlled over AppleScript: title, seeking, -10/+10 s, play/pause and
    fullscreen. When both SoundCloud and VLC are open, the phone shows a
    switcher; it also follows whichever player you start on the Mac.

  Volume is always the Mac's system volume.

Setup (once) - use Apple's /usr/bin/python3; cover art needs its Apple signature
  /usr/bin/python3 -m venv ~/.sc-remote
  ~/.sc-remote/bin/pip install pyobjc-framework-Quartz pyobjc-framework-ApplicationServices qrcode

Run
  caffeinate -i ~/.sc-remote/bin/python remote_sc.py
  (caffeinate keeps the Mac from idle-sleeping while the remote runs)

Userscript (once, for full mode)
  1. Install the Violentmonkey add-on in your browser (Tampermonkey works too).
     In Chrome: Tampermonkey, then chrome://extensions > Tampermonkey >
     Details > Allow User Scripts.
  2. With the remote running, open http://127.0.0.1:8765/sc-remote.user.js
     in that browser on the Mac and click Install.
  3. Reload any open SoundCloud / Bandcamp tabs.

Then scan the QR code / open the printed URL on your phone. The link uses the
Mac's Tailscale address if Tailscale is on, else its .local name (same Wi-Fi);
neither changes when the router gives the Mac a new IP address.
Tip: "Add to Home Screen" on the phone for an app-like remote. The access
token is saved in ~/.sc_remote_token so the bookmark keeps working.

Permissions macOS will ask for
  - Accessibility for your terminal app (only for basic mode's media keys):
    System Settings > Privacy & Security > Accessibility. Restart the script after.
    Without it the buttons do nothing in basic mode; the phone will tell you.
  - Automation ("Terminal wants to control VLC"): allow, for VLC support.
  - Firewall "accept incoming connections": allow.
"""

import ctypes
import ipaddress
import itertools
import json
import math
import re
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

try:
    from AppKit import NSEvent
    from Quartz import CGEventPost, kCGHIDEventTap
except ImportError:
    sys.exit("Missing PyObjC. Run: pip install pyobjc-framework-Quartz pyobjc-framework-ApplicationServices")

try:
    from ApplicationServices import AXIsProcessTrusted
except ImportError:
    def AXIsProcessTrusted():
        return True  # can't check; assume OK

DEFAULT_PORT = 8765
PORT = DEFAULT_PORT

# --- access token (persisted so a home-screen bookmark keeps working) --------
TOKEN_FILE = Path.home() / ".sc_remote_token"
TOKEN = TOKEN_FILE.read_text().strip() if TOKEN_FILE.exists() else ""
if not TOKEN:  # first run, or an emptied file: an empty token would let everyone in
    TOKEN = secrets.token_urlsafe(8)
    TOKEN_FILE.write_text(TOKEN)
    TOKEN_FILE.chmod(0o600)

# --- media keys --------------------------------------------------------------
NX_KEYTYPE = {"playpause": 16, "next": 17, "prev": 18}
NS_SYSTEM_DEFINED = 14


def media_key(code: int) -> None:
    """Post a hardware-style media key press (down + up)."""
    for down in (True, False):
        flags = 0xA00 if down else 0xB00
        data1 = (code << 16) | ((0xA if down else 0xB) << 8)
        ev = NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
            NS_SYSTEM_DEFINED, (0, 0), flags, 0, 0, None, 8, data1, -1
        )
        CGEventPost(kCGHIDEventTap, ev.CGEvent())


# --- AppleScript helpers -----------------------------------------------------
def osa(script: str, lang: str = "AppleScript", *args: str) -> str:
    try:
        r = subprocess.run(["osascript", "-l", lang, "-e", script, *args], capture_output=True, text=True, timeout=3)
        return r.stdout.strip()
    except subprocess.TimeoutExpired:
        return ""


def get_volume():
    v = osa("output volume of (get volume settings)")
    return int(v) if v.isdigit() else None


def set_volume(v: int) -> None:
    osa(f"set volume output volume {max(0, min(100, v))}")


# --- now playing -------------------------------------------------------------
# Reads macOS's Now Playing info via the private MediaRemote framework. Since
# macOS 15.4 only Apple-signed processes may read it; osascript is one, so we
# run this as JXA. Needs no permissions. Also returns the system volume so a
# status poll costs a single osascript call.
NOW_PLAYING_JXA = r"""
ObjC.import('AppKit');
function run() {
  const out = {};
  const sa = Application.currentApplication();
  sa.includeStandardAdditions = true;
  try { out.volume = sa.getVolumeSettings().outputVolume; } catch (e) {}
  $.NSBundle.bundleWithPath('/System/Library/PrivateFrameworks/MediaRemote.framework/').load;
  const R = $.NSClassFromString('MRNowPlayingRequest');
  if (R.isNil()) return JSON.stringify(out);
  out.ok = true;
  const info = R.localNowPlayingItem.nowPlayingInfo;
  if (info.isNil()) return JSON.stringify(out);
  const get = k => { const v = info.valueForKey('kMRMediaRemoteNowPlayingInfo' + k); return v.isNil() ? null : v.js; };
  out.title = get('Title') || '';
  out.artist = get('Artist') || '';
  out.duration = get('Duration');
  out.art = get('ArtworkIdentifier');
  out.playing = !!R.localIsPlaying;
  const elapsed = get('ElapsedTime'), rate = get('PlaybackRate');
  const ts = info.valueForKey('kMRMediaRemoteNowPlayingInfoTimestamp');
  if (elapsed != null) {
    // elapsed is a snapshot taken at ts; extrapolate to now
    const since = ts.isNil() ? 0 : Date.now() / 1000 - ts.timeIntervalSince1970;
    out.position = elapsed + (out.playing ? (rate || 1) * since : 0);
  }
  try {
    const client = R.localNowPlayingPlayerPath.client;
    const url = $.NSWorkspace.sharedWorkspace.URLForApplicationWithBundleIdentifier(client.bundleIdentifier);
    if (!url.isNil()) out.app = $.NSFileManager.defaultManager.displayNameAtPath(url.path).js.replace(/\.app$/, '');
  } catch (e) {}
  return JSON.stringify(out);
}
"""

# Fallback: browsers whose SoundCloud tab title we can read. (app name, title property)
# Triggers an Automation permission prompt per browser.
BROWSERS = [
    ("Google Chrome", "title"),
    ("Arc", "title"),
    ("Brave Browser", "title"),
    ("Microsoft Edge", "title"),
    ("Safari", "name"),
]
INSTALLED = [(a, p) for a, p in BROWSERS if Path(f"/Applications/{a}.app").exists()]


def tab_title() -> str:
    for app, prop in INSTALLED:
        title = osa(f'''
if application "{app}" is running then
  tell application "{app}"
    repeat with w in windows
      repeat with t in tabs of w
        if (URL of t as text) contains "soundcloud.com" then return {prop} of t
      end repeat
    end repeat
  end tell
end if
return ""''')
        if title:
            title = re.sub(r"^[▶►\s]+", "", title)       # leading play glyph
            title = re.sub(r"\s*\|\s*[^|]*SoundCloud.*$", "", title)  # site suffix
            return title
    return ""


# Artwork has to be requested asynchronously, which JXA can't do, so it's
# fetched in-process. That only passes macOS's check because Apple's own
# /usr/bin/python3 is Apple-signed - with Homebrew/pyenv Python the remote
# works, just without cover art.
try:
    import objc
    from Foundation import NSBundle

    NSBundle.bundleWithPath_("/System/Library/PrivateFrameworks/MediaRemote.framework").load()
    MRNowPlayingRequest = objc.lookUpClass("MRNowPlayingRequest")
    objc.registerMetaDataForSelector(
        b"MRNowPlayingRequest", b"requestNowPlayingItemArtworkWithCompletion:",
        {"arguments": {2: {"callable": {"retval": {"type": b"v"},
                                        "arguments": {0: {"type": b"^v"}, 1: {"type": b"@"}, 2: {"type": b"@"}}}}}},
    )
except Exception:
    MRNowPlayingRequest = None


def artwork():
    """Return (jpeg/png bytes, mime type) of the current track's cover, or None."""
    if MRNowPlayingRequest is None:
        return None
    done, res = threading.Event(), []

    def cb(art, _err):
        if art is not None and art.imageData():
            res.append(bytes(art.imageData()))
        done.set()

    try:
        MRNowPlayingRequest.alloc().init().requestNowPlayingItemArtworkWithCompletion_(cb)
    except Exception:
        return None
    if not done.wait(2) or not res:
        return None
    data = res[0]
    return data, "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"


def system_status() -> dict:
    try:
        s = json.loads(osa(NOW_PLAYING_JXA, "JavaScript"))
    except ValueError:
        s = {}
    if not s.pop("ok", False):
        s["title"] = tab_title()
    if not isinstance(s.get("volume"), int):
        s["volume"] = None
    if s.get("art"):
        s["art"] = "/api/art?id=" + quote(s["art"])
    return s


# --- browser bridge (sc_remote.user.js): SoundCloud and Bandcamp ---------------
# With the userscript installed in the browser, each SoundCloud/Bandcamp tab
# reports its player state here about once a second; we hold each reply until a
# command for it arrives (or a second passes), so taps act at once. That
# adds the queue, seeking and liking, and needs no Accessibility permission.
# Without it (or if the tab goes quiet) everything falls back to media keys +
# Now Playing.
USERSCRIPT = Path(__file__).with_name("sc_remote.user.js")
BRIDGE_STALE = 8          # seconds without a report before a tab counts as gone
TITLE_LINGER = 6          # seconds a tab's old title still counts as that tab's
SITE_CMDS = {"soundcloud": ("playpause", "next", "prev", "seek", "play", "like"),
             "bandcamp": ("playpause", "next", "prev", "seek", "play")}
BRIDGE_SITES = tuple(SITE_CMDS)
BRIDGE_CMDS = tuple({c for cmds in SITE_CMDS.values() for c in cmds})
# The phone's search sheet. These run in a soundcloud.com tab and answer with
# data (results, or whether the track started), which comes back with the tab's
# next report.
ASK_CMDS = ("search", "open", "playnow", "playnext")
SEARCH_SCOPES = ("all", "likes", "playlists", "history")
ITEM_KINDS = ("track", "playlist", "system-playlist", "user")
SYSTEM_URN = re.compile(r"soundcloud:system-playlists:[\w.:-]{1,200}")
tabs = {}                 # tab id -> {"state", "seen", "since", "played", "acked", "replies"}
pending = {}              # tab id -> [command, ...] waiting to be fetched
bridge = threading.Condition()
seq = itertools.count(1)


def site_of(state: dict) -> str:
    return state.get("site") if state.get("site") in BRIDGE_SITES else "soundcloud"  # v1 scripts: SoundCloud only


def bridge_report(tab: str, state: dict) -> None:
    now = time.time()
    with bridge:
        t = tabs.setdefault(tab, {"since": now, "played": 0, "acked": 0, "replies": {}})
        if state.get("error") and state["error"] != t.get("error"):  # the userscript hit a problem in this tab
            print(f"!  A {site_of(state)} tab can't read its player: {state['error']}", flush=True)
        replies = state.pop("replies", None)
        for r in replies if isinstance(replies, list) else ():
            if isinstance(r, dict) and isinstance(r.get("seq"), int) and isinstance(r.get("data"), dict):
                t["replies"][r["seq"]] = r["data"]
        while len(t["replies"]) > 20:  # answers nobody waited for (the phone gave up)
            del t["replies"][min(t["replies"])]
        was = t.setdefault("was", {})  # titles it just left: Now Playing can still show them for a moment
        for x in (t.get("state", {}).get(k) for k in ("title", "doc")):
            if x and x not in (state.get("title"), state.get("doc")):
                was[x] = now
        for x in [x for x, at in was.items() if now - at > TITLE_LINGER]:
            del was[x]
        t["state"], t["seen"], t["error"] = state, now, state.get("error")
        if state.get("playing"):
            t["played"] = now
        elif isinstance(state.get("playedAt"), (int, float)):  # played before we (re)started
            t["played"] = max(t["played"], min(now, state["playedAt"]))
        if isinstance(state.get("ack"), int):
            t["acked"] = max(t["acked"], state["ack"])
        for k in [k for k, v in tabs.items() if now - v["seen"] > 60]:
            tabs.pop(k)
            pending.pop(k, None)
        for site in BRIDGE_SITES:
            note_playing(site, any(v["state"].get("playing") for v in tabs.values()
                                   if now - v["seen"] < BRIDGE_STALE and site_of(v["state"]) == site))
        bridge.notify_all()


def active_tab(site: str = "soundcloud"):
    """The site's tab to show and control: the one that played most recently.
    Call with `bridge` held."""
    now = time.time()
    live = [(v["played"], bool(v["state"].get("title")), v["since"], k) for k, v in tabs.items()
            if now - v["seen"] < BRIDGE_STALE and v["state"].get("ready") and site_of(v["state"]) == site]
    return max(live)[-1] if live else None


def search_tab():
    """The soundcloud.com tab to search in: the one used last. Embedded players
    can't search (they aren't signed in), nor can Bandcamp. Call with `bridge` held."""
    now = time.time()
    live = [(v["played"], bool(v["state"].get("signedIn")), v["since"], k) for k, v in tabs.items()
            if now - v["seen"] < BRIDGE_STALE and v["state"].get("search")]
    return max(live)[-1] if live else None


def bridge_debug() -> list:
    """What every connected tab last said (curl -H 'X-SC-Remote: 1' 127.0.0.1:8765/bridge/debug)."""
    now = time.time()
    with bridge:
        return [{"tab": k, "site": site_of(v["state"]), "ready": v["state"].get("ready"), "error": v["state"].get("error"),
                 "title": v["state"].get("title"), "doc": v["state"].get("doc"), "playing": v["state"].get("playing"),
                 "current": v["state"].get("current"), "queueLength": v["state"].get("queueLength"),
                 "search": v["state"].get("search"), "signedIn": v["state"].get("signedIn"),
                 "seen_ago": round(now - v["seen"], 1), "played_ago": round(now - v["played"], 1) if v["played"] else None,
                 "connected_for": round(now - v["since"])} for k, v in tabs.items()]


def bridge_command(tab: str, cmd: dict, wait: bool = True) -> None:
    """Hand a command to a tab and (unless told not to) wait briefly until it
    reports the result."""
    cmd["seq"] = n = next(seq)
    cmd["at"] = time.time()
    with bridge:
        pending.setdefault(tab, []).append(cmd)
        bridge.notify_all()
        if wait:
            bridge.wait_for(lambda: tab not in tabs or tabs[tab]["acked"] >= n, timeout=2)


def pause_command(tab: str) -> dict:
    """Pause a tab's player. Userscript 2.4+ has a real "pause"; older ones only
    toggle, which resumes a player that has just stopped by itself. Call with `bridge` held."""
    return {"cmd": "pause" if tabs[tab]["state"].get("canPause") else "playpause"}


def bridge_ask(tab: str, cmd: dict, timeout: float = 15) -> dict:
    """Hand a command to a tab and wait for its answer (search results, ...)."""
    cmd["seq"] = n = next(seq)
    cmd["at"] = time.time()
    with bridge:
        pending.setdefault(tab, []).append(cmd)
        bridge.notify_all()
        bridge.wait_for(lambda: tab not in tabs or n in tabs[tab]["replies"], timeout=timeout)
        reply = tabs[tab]["replies"].pop(n, None) if tab in tabs else None
    return reply if reply is not None else {"error": "The SoundCloud tab didn't answer. Reload it?"}


def bridge_take(tab: str, wait: float = 0) -> list:
    """Return the tab's queued commands, optionally waiting (long poll) for some."""
    with bridge:
        if wait:
            bridge.wait_for(lambda: pending.get(tab), timeout=wait)
        cmds = pending.pop(tab, [])
    # a tab that was frozen shouldn't replay old taps (e.g. three "next"s) later;
    # a search is still wanted as long as bridge_ask waits for it
    return [c for c in cmds if time.time() - c.pop("at") < (15 if c["cmd"] in ASK_CMDS else 5)]


def bridge_status(tab: str) -> dict:
    with bridge:
        t = tabs[tab]
        s, seen = dict(t["state"]), t["seen"]
    if s.get("playing") and s.get("position") is not None:
        s["position"] = min(s.get("duration") or 1e9, s["position"] + time.time() - seen)
    for k in ("ack", "ready", "error", "doc", "site", "playedAt", "search", "signedIn", "canPause"):
        s.pop(k, None)
    s.setdefault("title", "")  # nothing loaded yet
    s["app"] = SOURCE_NAMES[site_of(t["state"])]
    return s


# --- VLC -----------------------------------------------------------------------
# VLC is scripted over Apple Events (macOS asks once to let the terminal control
# VLC). Every call first checks VLC is running, so we never launch it.
VLC_CMDS = ("playpause", "next", "prev", "seek", "skip", "fullscreen")
VLC_JXA = r"""
function run(argv) {
  const out = {};
  const sa = Application.currentApplication();  // the Mac's volume rides along, saving a call
  sa.includeStandardAdditions = true;
  try { out.volume = sa.getVolumeSettings().outputVolume; } catch (e) {}
  let v;
  try { v = Application('org.videolan.vlc'); if (!v.running()) return JSON.stringify(out); } catch (e) { return JSON.stringify(out); }
  const [cmd, arg] = argv;
  try {
    if (cmd === 'playpause') v.play();                       // VLC's "play" toggles
    else if (cmd === 'pause') { if (v.playing()) v.play(); }
    else if (cmd === 'seek') v.currentTime = Math.round(+arg);
    else if (cmd === 'skip') v.currentTime = Math.max(0, v.currentTime() + Math.round(+arg));
    else if (cmd === 'fullscreen') v.fullscreen();
    else if (cmd === 'next') v.next();
    else if (cmd === 'prev') v.previous();
  } catch (e) {}
  if (cmd) delay(0.15);  // let VLC settle before reading its state back
  out.running = true;
  try {
    const name = v.nameOfCurrentItem();
    if (name) Object.assign(out, {name, position: v.currentTime(), duration: v.durationOfCurrentItem(),
                                  playing: v.playing(), fullscreen: v.fullscreenMode()});
  } catch (e) {}
  return JSON.stringify(out);
}
"""
FILE_TAGS = re.compile(
    r"(\d{3,4}p|4k|uhd|hdr\d*|web(rip|-?dl)?|blu-?ray|br-?rip|bd-?rip|dvd-?rip|hdtv|hd-?rip|x26[45]|h\.?26[45]"
    r"|hevc|xvid|aac\d*|ac3|dts|ddp?[\d.]*|10bit|remux|proper|repack|extended|unrated)", re.I)


def movie_title(filename: str) -> str:
    """'Big.Buck.Bunny.2008.1080p.WEBRip.x264.AAC-[GROUP].mp4' -> 'Big Buck Bunny (2008)'."""
    stem = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", filename)
    stem = re.sub(r"\[[^\]]*\]", " ", stem)                 # [release group]
    words = [w for w in re.split(r"[._\s]+", stem) if w]
    is_year = lambda w: re.fullmatch(r"(19|20)\d\d", w.strip("()"))
    out = []
    for i, w in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if out and is_year(w) and not is_year(nxt):  # "Blade.Runner.2049.2017" keeps 2049
            return f"{' '.join(out)} ({w.strip('()')})"
        if FILE_TAGS.fullmatch(w.strip("-")):
            break
        out.append(w)
    return " ".join(out).strip(" -") or filename


def vlc(cmd: str = "", arg: str = "") -> dict:
    """Run an optional command, then return VLC's state (no "name" if VLC isn't
    running or has nothing loaded) plus the Mac's volume."""
    try:
        return json.loads(osa(VLC_JXA, "JavaScript", cmd, arg) or "{}")
    except ValueError:
        return {}


def vlc_status(v: dict) -> dict:
    return {"title": movie_title(v["name"]), "artist": "", "app": "VLC", "art": None,
            "duration": v.get("duration") or 0, "position": v.get("position") or 0,
            "playing": bool(v.get("playing")), "fullscreen": bool(v.get("fullscreen"))}


# --- sources: SoundCloud (userscript), VLC, or whatever macOS says is playing --
SOURCE_NAMES = {"soundcloud": "SoundCloud", "bandcamp": "Bandcamp", "vlc": "VLC"}
focus: dict = {"src": None}  # source shown on the phone; guarded by `bridge`
was_playing = {}             # source -> playing at last look, to spot (re)starts


def note_playing(src: str, playing) -> None:
    """The phone follows whatever starts playing. Call with `bridge` held."""
    if playing and not was_playing.get(src):
        focus["src"] = src
    was_playing[src] = bool(playing)


def same_title(t) -> str:
    return re.sub(r"^[\u25B6\u25BA\uFE0E\uFE0F\s]+", "", t or "").strip().lower()  # Chrome prefixes "▶︎" while playing


# VLC and Now Playing cost an osascript call each, about 0.4s together, which no
# tap should have to wait for. Requests use the last answers and refresh them in
# the background, so nothing runs while the phone isn't asking.
SLOW_FRESH = 2.5          # refresh answers older than this in the background...
SLOW_MAX = 10             # ...but wait for new ones past this: the phone was away
slow = {"at": 0, "touched": 0, "vlc": {}, "vlc_at": 0, "system": {}, "system_at": 0}
slow_data = threading.Lock()  # guards `slow`
slow_busy = threading.Lock()  # one refresh at a time
volume_lock = threading.Lock()  # keeps quick volume taps in order


def refresh_slow() -> None:
    """Ask VLC and Now Playing right now. Call with slow_busy held."""
    t0 = time.time()
    got = {}
    th = threading.Thread(target=lambda: got.update(vlc=vlc()))
    th.start()
    sysst = system_status()
    th.join()
    t1 = time.time()
    mid = (t0 + t1) / 2
    with slow_data:
        if slow["touched"] < t0:  # otherwise a command got in between; this answer may predate it
            slow.update(at=t1, vlc=got.get("vlc", {}), vlc_at=mid, system=sysst, system_at=mid)


def refresh_in_background() -> None:
    try:
        refresh_slow()
    finally:
        slow_busy.release()


def slow_sources(fresh: bool = False) -> tuple:
    """(VLC's state, Now Playing's state), both moved on to the present."""
    with slow_data:
        age = time.time() - slow["at"]
    if fresh or age > SLOW_MAX:
        with slow_busy:
            with slow_data:
                age = time.time() - slow["at"]
            if fresh or age > SLOW_MAX:  # someone else may have just done it
                refresh_slow()
    elif age > SLOW_FRESH and slow_busy.acquire(blocking=False):
        threading.Thread(target=refresh_in_background, daemon=True).start()
    now = time.time()
    out = []
    with slow_data:
        for name in ("vlc", "system"):
            x = dict(slow[name])
            if x.get("playing") and x.get("position") is not None:
                x["position"] = min(x.get("duration") or 1e9, x["position"] + now - slow[name + "_at"])
            out.append(x)
    return tuple(out)


def remember_vlc(v: dict) -> None:
    """A VLC command returned its new state."""
    now = time.time()
    with slow_data:
        slow.update(vlc=v, vlc_at=now, touched=now)


def remember_volume(volume: int) -> None:
    with slow_data:
        slow["touched"] = time.time()
        for name in ("vlc", "system"):
            slow[name] = dict(slow[name], volume=volume)


def gather(fresh: bool = False) -> dict:
    """Look at every source once: {"tabs", "vlc", "system", "avail": [...], ...}.
    Fresh waits for new answers from VLC and Now Playing, for when they must be current."""
    v, sysst = slow_sources(fresh)
    now = time.time()
    with bridge:
        site_tabs = {site: active_tab(site) for site in BRIDGE_SITES}
        site_playing = {site: bool(t) and bool(tabs[t]["state"].get("playing")) for site, t in site_tabs.items()}
        finder = search_tab()
        signed_in = bool(finder) and bool(tabs[finder]["state"].get("signedIn"))
        # what the userscript tabs show, to recognise them again in macOS Now Playing
        known = {same_title(x) for v in tabs.values() if now - v["seen"] < BRIDGE_STALE
                 for x in (v["state"].get("title"), v["state"].get("doc"), *v.get("was", ())) if x}
    has_vlc = bool(v.get("name"))
    volume = v.get("volume") if isinstance(v.get("volume"), int) else sysst.get("volume")
    raw = sysst  # anything else that's playing (or SoundCloud without the userscript)
    if sysst.get("app") == "VLC" or not sysst.get("title") or same_title(sysst["title"]) in known:
        sysst = None  # already covered by VLC's or a userscript tab's own entry
    avail = [s for s in BRIDGE_SITES if site_tabs[s]]
    avail += [s for s, ok in (("vlc", has_vlc), ("system", sysst)) if ok]
    with bridge:
        if has_vlc:
            note_playing("vlc", v.get("playing"))
        if sysst:
            note_playing("system", sysst.get("playing"))
    return {"tab": site_tabs["soundcloud"], "tabs": site_tabs, "vlc": v, "system": sysst, "raw": raw, "avail": avail,
            "volume": volume, "playing": dict(site_playing, vlc=bool(v.get("playing")),
                                              system=bool(sysst and sysst.get("playing"))),
            "search": finder, "signedIn": signed_in}


def chosen_source(g: dict):
    with bridge:
        f = focus["src"]
    if f in g["avail"]:
        return f
    playing = [s for s in g["avail"] if g["playing"][s]]
    return (playing or g["avail"] or [None])[0]


def status(g=None) -> dict:
    g = g or gather()
    src = chosen_source(g)
    if src in BRIDGE_SITES:
        s = bridge_status(g["tabs"][src])
    elif src == "vlc":
        s = vlc_status(g["vlc"])
    else:
        s = g["system"] or g["raw"]
        src = "system"
    s["volume"] = g["volume"]
    s["source"] = src
    s["search"] = bool(g["search"])  # a soundcloud.com tab is there to search in
    s["signedIn"] = g["signedIn"]
    other = re.sub(r"^(Google|Microsoft) ", "", (g["system"] or {}).get("app") or "Now Playing")  # short pill: "Chrome"
    s["sources"] = [{"id": x, "playing": g["playing"][x], "name": SOURCE_NAMES.get(x) or other}
                    for x in g["avail"]]
    return s


# --- web page ----------------------------------------------------------------
PAGE = Path(__file__).with_name("phone.html").read_text(encoding="utf-8")


# --- HTTP server -------------------------------------------------------------
stopping = threading.Event()  # set by the phone's "Stop remote"


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # a phone that vanishes mid-request (or connects and says nothing) mustn't hold a thread forever

    def _authorized(self) -> bool:
        t = parse_qs(urlparse(self.path).query).get("t", [""])[0]
        return secrets.compare_digest(t.encode(), TOKEN.encode())  # as bytes: str must be ASCII

    def _send(self, code: int, body, ctype: str = "application/json") -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _local(self) -> bool:
        # From this Mac, and addressed to it by its own name. A web page can point a
        # domain of its own at 127.0.0.1 ("DNS rebinding") to talk to us as if it were
        # same-origin, but its requests still carry that domain in the Host header.
        host = (self.headers.get("Host") or "").lower()
        if not host.endswith("]"):  # "[::1]" has colons of its own
            host = host.rsplit(":", 1)[0]
        return self.client_address[0] in ("127.0.0.1", "::1") and host in ("127.0.0.1", "localhost", "[::1]")

    def _from_userscript(self) -> bool:
        # Bridge routes are for the browser on this Mac only. The custom header
        # can't be sent cross-origin without a CORS preflight (which we never
        # answer), so random web pages can't poke at the bridge either.
        return self._local() and self.headers.get("X-SC-Remote") == "1"

    def _query(self, name: str, default=None):
        return parse_qs(urlparse(self.path).query).get(name, [default])[0]

    def _number(self, name: str) -> float:
        n = float(self._query(name))
        if not math.isfinite(n):  # float() also takes "nan" and "inf"
            raise ValueError(n)
        return n

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/sc-remote.user.js":
            if not self._local():
                return self._send(403, "open this on the Mac itself", "text/plain")
            script = USERSCRIPT.read_text().replace("__PORT__", str(PORT))
            if PORT != DEFAULT_PORT:  # a test server's script installs beside the normal one
                script = re.sub(r"(// @name +.*)", rf"\1 (port {PORT})", script, count=1)
            return self._send(200, script, "text/javascript; charset=utf-8")
        if path == "/bridge/commands":
            if not self._from_userscript():
                return self._send(403, "forbidden", "text/plain")
            return self._send(200, json.dumps(bridge_take(self._query("tab", ""), wait=20)))
        if path == "/bridge/debug":
            if not self._from_userscript():
                return self._send(403, "forbidden", "text/plain")
            return self._send(200, json.dumps(bridge_debug(), indent=1))
        if not self._authorized():
            return self._send(403, "forbidden", "text/plain")
        if path == "/":
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/status":
            return self._send(200, json.dumps(status()))
        if path == "/api/art":
            art = artwork()
            return self._send(200, *art) if art else self._send(404, "no artwork", "text/plain")
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/bridge/state":
            if not self._from_userscript():
                return self._send(403, "forbidden", "text/plain")
            try:
                length = int(self.headers.get("Content-Length", 0))
                state = json.loads(self.rfile.read(length)) if 0 < length < 1_000_000 else None
            except ValueError:
                state = None
            if not isinstance(state, dict):
                return self._send(400, "bad state", "text/plain")
            tab = self._query("tab", "")
            bridge_report(tab, state)
            with bridge:
                active = active_tab(site_of(state)) == tab
            # Userscript 2.1+ asks us to hold the reply (up to 1s, or until a command
            # arrives) and then reports again at once: one request per tab, paced
            # by us rather than by the browser's (throttled) timers. Older
            # versions get an immediate reply; their active tab long-polls instead.
            # 2.5+ asks for shorter holds during a search, to send its answer promptly.
            try:
                hold = max(0.0, min(1.0, float(self._query("hold", "0"))))
            except ValueError:
                hold = 1.0
            return self._send(200, json.dumps({"active": active, "cmds": bridge_take(tab, wait=hold)}))
        if not self._authorized():
            return self._send(403, "forbidden", "text/plain")
        cmd = path.removeprefix("/api/")
        if cmd == "shutdown":
            return self._shutdown()
        if cmd in ASK_CMDS:
            return self._ask(cmd)
        if cmd in ("volup", "voldown"):
            with volume_lock:
                v = gather()["volume"]
                if v is None:
                    v = get_volume()
                if v is not None:
                    v = max(0, min(100, v + (6 if cmd == "volup" else -6)))
                    set_volume(v)
                    remember_volume(v)
            return self._send(200, json.dumps(status()))
        g = gather()
        if cmd == "select":  # the phone's player switcher
            src = self._query("src")
            if src not in g["avail"]:
                return self._send(409, json.dumps({"error": "That player isn't available right now"}))
            with bridge:
                focus["src"] = src
            return self._send(200, json.dumps(status(g)))
        src = self._query("src") or chosen_source(g)  # the player the phone is showing
        try:
            tab = g["tabs"].get(src)
            if tab and cmd in SITE_CMDS[src]:
                c = {"cmd": cmd}
                if cmd == "seek":
                    c["pos"] = self._number("pos")
                elif cmd == "play":
                    c["index"] = int(self._query("index"))
                    if self._query("id"):
                        c["id"] = int(self._query("id"))
                bridge_command(tab, c)
            elif src == "vlc" and cmd in VLC_CMDS:
                if not g["vlc"].get("name"):
                    return self._send(409, json.dumps({"error": "VLC isn't playing anything"}))
                arg = ""
                if cmd == "seek":
                    end = max(0, (g["vlc"].get("duration") or 0) - 1)  # seeking past the end stops VLC
                    arg = str(round(min(max(0.0, self._number("pos")), end)))
                elif cmd == "skip":
                    arg = str(round(max(-600.0, min(600.0, self._number("by")))))
                v = vlc(cmd, arg)  # returns VLC's new state; no need to look again
                if v.get("name"):
                    remember_vlc(v)
                    g["vlc"], g["playing"]["vlc"] = v, bool(v.get("playing"))
                    with bridge:
                        note_playing("vlc", v.get("playing"))
                    return self._send(200, json.dumps(status(g)))
            elif cmd in NX_KEYTYPE and src != "vlc":  # basic mode: media keys
                if not AXIsProcessTrusted():
                    return self._send(200, json.dumps({"error": "Mac terminal needs Accessibility permission"}))
                media_key(NX_KEYTYPE[cmd])
                time.sleep(0.4)  # let the browser update Now Playing before we report it
            elif cmd in BRIDGE_CMDS or cmd in VLC_CMDS:
                name = SOURCE_NAMES.get(src, "this player")
                return self._send(409, json.dumps({"error": f"That isn't available for {name}"}))
            else:
                return self._send(404, "unknown command", "text/plain")
        except (TypeError, ValueError):
            return self._send(400, json.dumps({"error": "bad parameters"}))
        self._send(200, json.dumps(status(gather(fresh=not tab))))  # a userscript tab has already reported back

    def _item(self, kind_param: str, id_param: str) -> dict:
        """A search result the phone points at: {"kind", "id"}. Raises ValueError."""
        kind = self._query(kind_param, "")
        if kind not in ITEM_KINDS:
            raise ValueError(kind)
        ident = self._query(id_param, "")
        if kind == "system-playlist":  # SoundCloud's own mixes go by URN
            if not SYSTEM_URN.fullmatch(ident):
                raise ValueError(ident)
            return {"kind": kind, "id": ident}
        if not ident.isdigit():
            raise ValueError(ident)
        return {"kind": kind, "id": int(ident)}

    ASK_KINDS = {"open": ("playlist", "system-playlist", "user"),
                 "playnow": ("track", "playlist", "system-playlist"),
                 "playnext": ("track", "playlist", "system-playlist")}

    def _ask_command(self, cmd: str) -> dict:
        if cmd == "search":
            scope = self._query("scope", "all")
            if scope not in SEARCH_SCOPES:
                raise ValueError(scope)
            return {"cmd": cmd, "scope": scope, "q": self._query("q", "")[:200],
                    "offset": max(0, min(10000, int(self._query("offset", "0"))))}
        c = dict(self._item("kind", "id"), cmd=cmd)
        if c["kind"] not in self.ASK_KINDS[cmd]:
            raise ValueError(c["kind"])
        if cmd == "playnow" and self._query("inKind", ""):  # a track tapped inside a playlist
            within = self._item("inKind", "in")
            if c["kind"] != "track" or within["kind"] not in ("playlist", "system-playlist"):
                raise ValueError(within["kind"])
            c.update({"inKind": within["kind"], "in": within["id"]})
        return c

    def _ask(self, cmd: str):
        """The search sheet: search, open a playlist or artist, play a result now or next."""
        try:
            c = self._ask_command(cmd)
        except (TypeError, ValueError):
            return self._send(400, json.dumps({"error": "bad parameters"}))
        with bridge:
            tab = search_tab()
        if not tab:
            return self._send(409, json.dumps({"error": "Open soundcloud.com in the browser to search"}))
        reply = bridge_ask(tab, c)
        if cmd in ("search", "open"):
            return self._send(200, json.dumps(reply))
        if cmd == "playnow" and not reply.get("error"):
            # The phone shows this tab from now on (even if the browser blocks the
            # start), and no embedded SoundCloud player keeps playing over it.
            # Other soundcloud.com tabs stop by themselves (SoundCloud plays in one
            # tab at a time), but their reports can still say "playing" for a
            # moment, so only ever send a real "pause", never a toggle: a toggle
            # would restart them, and SoundCloud would then stop this one.
            now = time.time()
            with bridge:
                if tab in tabs:
                    tabs[tab]["played"] = now
                focus["src"] = "soundcloud"
                others = [k for k, v in tabs.items() if k != tab and now - v["seen"] < BRIDGE_STALE
                          and site_of(v["state"]) == "soundcloud" and v["state"].get("playing")
                          and v["state"].get("canPause")]
            for k in others:
                bridge_command(k, {"cmd": "pause"}, wait=False)
        s = status()
        for k in ("error", "notice"):
            if reply.get(k):
                s[k] = str(reply[k])
        return self._send(200, json.dumps(s))

    def _shutdown(self):
        """The phone's "Stop remote": pause whatever plays (a Mac playing audio
        won't sleep), reply, then let main() finish - same as Ctrl+C."""
        g = gather(fresh=True)
        for site in BRIDGE_SITES:
            if g["playing"][site]:
                with bridge:
                    c = pause_command(g["tabs"][site]) if g["tabs"][site] in tabs else {"cmd": "playpause"}
                bridge_command(g["tabs"][site], c)
        if g["playing"]["vlc"]:
            vlc("pause")
        if g["playing"]["system"] and AXIsProcessTrusted():
            media_key(NX_KEYTYPE["playpause"])
        self._send(200, json.dumps({"stopped": True}))
        print("\nStopped from the phone.", flush=True)
        stopping.set()

    def log_message(self, *args):
        pass  # keep the terminal quiet


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer would look up this Mac's name via reverse DNS here, which can
        # hang for ~30s when offline or just after waking. We never use the name.
        socketserver.TCPServer.server_bind(self)
        host, self.server_port = self.server_address[:2]
        self.server_name = str(host)

    def handle_error(self, request, client_address):
        # A phone locking its screen, a tab closing, or the Mac sleeping mid-request
        # just drops the connection. That's normal, not worth a traceback.
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError, socket.timeout)):
            return
        super().handle_error(request, client_address)


def lan_ip() -> str:
    """This Mac's address on the home network. Ask the Wi-Fi/Ethernet ports (en0,
    en1, ...) directly: with a VPN on, the default route goes through the tunnel,
    whose address the phone can't reach."""
    for i in range(8):
        try:
            ip = subprocess.run(["ipconfig", "getifaddr", f"en{i}"],
                                capture_output=True, text=True, timeout=2).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            ip = ""
        if ip and not ip.startswith("169.254."):  # skip self-assigned addresses
            return ip
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def tailscale_ip() -> str:
    """This Mac's Tailscale address, or "". It stays the same on every network."""
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    # other VPNs use utun interfaces too; 100.64.0.0/10 on one is Tailscale's
    for ip in re.findall(r"^\s+inet (\S+) -->", out, re.M):
        if ipaddress.ip_address(ip) in ipaddress.ip_network("100.64.0.0/10"):
            return ip
    return ""


def bonjour_name() -> str:
    """This Mac's name on the local network ("Janes-MacBook.local"), or ""."""
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return name and name + ".local"


def advertise() -> bool:
    """Register the remote with Bonjour. macOS only answers for the Mac's .local
    name while some service is registered, so without this the name may not
    resolve. The registration ends with this process."""
    try:
        register = ctypes.CDLL("/usr/lib/libSystem.B.dylib").DNSServiceRegister
        register.restype = ctypes.c_int32
        register.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32, ctypes.c_uint32, *[ctypes.c_char_p] * 4,
                             ctypes.c_uint16, ctypes.c_uint16, *[ctypes.c_void_p] * 3]
        return register(ctypes.byref(ctypes.c_void_p()), 0, 0, b"SC Remote", b"_sc-remote._tcp", None, None,
                        socket.htons(PORT), 0, None, None, None) == 0
    except (OSError, AttributeError):
        return False


def link_hosts(named: bool) -> list:
    """[(address, what to know about it), ...] for the phone's link, the most
    lasting first. The plain IP comes last: it changes with the network."""
    hosts = [(tailscale_ip(), "needs Tailscale on on the phone; never changes, works on any network"),
             (named and bonjour_name(), "same Wi-Fi; stays the same when the Mac's IP address changes"),
             (lan_ip(), "same Wi-Fi; stops working when the Mac's IP address changes")]
    return [(h, note) for h, note in hosts if h]


def print_links(hosts: list) -> None:
    url = "http://{}:%d/?t=%s" % (PORT, TOKEN)
    print(f"  Open on your phone:  {url.format(hosts[0][0])}\n    ({hosts[0][1]})\n")
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(url.format(hosts[0][0]))
        qr.print_ascii(invert=True)
    except ImportError:
        pass
    if hosts[1:]:
        print("  If that doesn't open:")
        for host, note in hosts[1:]:
            print(f"    {url.format(host)}\n      ({note})")
        print()


def watch_links(named: bool, last: list) -> None:
    """Print new links when the one in the QR code changes (Tailscale switched on
    or off, the Mac renamed, or a new IP address when that's all we have)."""
    while True:
        time.sleep(15)
        hosts = link_hosts(named)
        if hosts[-1][0] == "127.0.0.1":  # offline / asleep: wait for the network
            continue
        if hosts[0][0] != last[0][0]:
            print("\nThe link for your phone changed:", flush=True)
            print_links(hosts)
        elif hosts[-1][0] != last[-1][0]:
            print(f"\nThis Mac's IP address changed ({last[-1][0]} -> {hosts[-1][0]}). "
                  f"The link with {hosts[0][0]} still works.")
        sys.stdout.flush()
        last = hosts


def main():
    if not AXIsProcessTrusted():
        print("!  Your terminal lacks Accessibility permission - media keys (basic mode) won't work.\n"
              "   System Settings > Privacy & Security > Accessibility, enable it, then restart.\n")

    # Also listen on 127.0.0.1 by name. macOS lets another program take just that
    # address while we hold 0.0.0.0, and the userscript would then talk to it instead.
    servers = []
    for host in ("127.0.0.1", "0.0.0.0"):
        try:
            servers.append(Server((host, PORT), Handler))
        except OSError as e:
            sys.exit(f"Can't listen on port {PORT} ({e.strerror}). Is the remote, or another program, already using it?\n"
                     f"See which:  lsof -nP -iTCP:{PORT} -sTCP:LISTEN")
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()

    named = advertise()
    hosts = link_hosts(named)
    print("SoundCloud remote running.\n")
    print_links(hosts)
    print(f"  Userscript for full mode (open in your browser on this Mac):\n"
          f"    http://127.0.0.1:{PORT}/sc-remote.user.js\n")
    print('Ctrl+C (or "Stop remote" on the phone) to stop.', flush=True)
    threading.Thread(target=watch_links, args=(named, hosts), daemon=True).start()

    try:
        stopping.wait()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
