"""
Tests for remote_sc.py: who may talk to it, and what each command does.

    python3 -m unittest        (any Python 3.9+, nothing to install)

They run the real HTTP server on a free port, with pretend browser tabs, VLC and
Now Playing. PyObjC and osascript are replaced and the token file lives in a
temporary folder, so your players, volume and phone link are never touched, and
the tests can run while the remote is in use.
"""

import http.client
import importlib.util
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

SCRIPT = Path(__file__).with_name("remote_sc.py")
KEYS = []  # media keys "pressed"

FAKE_MODULES = {
    "AppKit": types.SimpleNamespace(NSEvent=None),
    "Quartz": types.SimpleNamespace(CGEventPost=None, kCGHIDEventTap=0),
    "ApplicationServices": types.SimpleNamespace(AXIsProcessTrusted=lambda: True),
    "objc": None,  # "not installed": no cover art from macOS
}


def load(home: str):
    """Import a fresh copy of remote_sc.py that keeps its token in `home`."""
    spec = importlib.util.spec_from_file_location("remote_sc_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, FAKE_MODULES), mock.patch.dict(os.environ, HOME=home):
        spec.loader.exec_module(module)
    module.osa = no_osascript
    module.media_key = KEYS.append
    module.print = lambda *args, **kwargs: None  # keep the test output clean
    return module


def no_osascript(*args):
    raise AssertionError("a test tried to run osascript on the real Mac")


with tempfile.TemporaryDirectory() as _home:
    r = load(_home)
GOOD = object()  # stands for the right token


class LanServer(r.Server):
    """Every connection seems to come from another device on the network."""

    def finish_request(self, request, client_address):
        super().finish_request(request, ("192.168.1.50", client_address[1]))


class FakeTab:
    """A browser tab with the userscript: reports its state, collects commands."""

    def __init__(self, test, name, answer=None, **state):
        self.name, self.answer, self.got = name, answer or {}, []
        self.state = dict({"site": "soundcloud", "ready": True, "playing": False, "title": name, "canPause": True}, **state)
        self.replies, self.open = [], True
        self.port = test.port
        self.report(hold=0)
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        test.addCleanup(self.close)

    def report(self, hold):
        body = json.dumps(dict(self.state, replies=self.replies))
        self.replies = []
        _, _, data = http_request(self.port, "POST", f"/bridge/state?hold={hold}&tab={self.name}", {"X-SC-Remote": "1"}, body)
        for c in json.loads(data)["cmds"]:
            seq = c.pop("seq")
            self.got.append(c)
            if c["cmd"] in r.ASK_CMDS:
                self.replies.append({"seq": seq, "data": self.answer})
            else:
                self.state["ack"] = seq

    def loop(self):
        while self.open:
            self.report(hold=0.05)

    def close(self):
        self.open = False
        self.thread.join(5)


def http_request(port, method, path, headers=(), body=None, host=None):
    """(status, headers, body). `host` is the Host header; "" leaves it out."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.putrequest(method, path, skip_host=host is not None, skip_accept_encoding=True)
        for k, v in dict(headers).items():
            c.putheader(k, v)
        if host:
            c.putheader("Host", host)
        data = (body or "").encode()
        if data:
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data or None)
        resp = c.getresponse()
        return resp.status, resp.headers, resp.read().decode()
    finally:
        c.close()


class ServerTest(unittest.TestCase):
    """A running server with no player open; tests add tabs, VLC or Now Playing."""

    def setUp(self):
        self.vlc_state, self.vlc_calls = {}, []
        self.now_playing, self.volume = {}, 50
        for name, fake in (("vlc", self.fake_vlc), ("set_volume", self.fake_set_volume),
                           ("system_status", lambda: dict(self.now_playing, volume=self.volume))):
            p = mock.patch.object(r, name, fake)
            p.start()
            self.addCleanup(p.stop)
        KEYS.clear()
        with r.bridge:
            r.tabs.clear(); r.pending.clear(); r.was_playing.clear()
            r.focus["src"] = None
        r.slow.update(at=0, touched=0, vlc={}, system={})
        r.stopping.clear()
        self.port = self.serve(r.Server)

    def serve(self, cls):
        server = cls(("127.0.0.1", 0), r.Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def fake_vlc(self, cmd="", arg=""):
        if cmd:
            self.vlc_calls.append((cmd, arg))
        return dict(self.vlc_state, volume=self.volume)

    def fake_set_volume(self, v):
        self.volume = v

    def open_vlc(self, **state):
        self.vlc_state = dict({"running": True, "name": "Movie.2008.mp4", "position": 10, "duration": 100, "playing": False}, **state)

    def get(self, path, token=GOOD, **params):
        return self.phone("GET", path, token, params)

    def post(self, cmd, token=GOOD, **params):
        return self.phone("POST", "/api/" + cmd, token, params)

    def phone(self, method, path, token, params):
        """What the phone does: (status, answer)."""
        if token is not None:
            params = dict(params, t=r.TOKEN if token is GOOD else token)
        status, _, body = http_request(self.port, method, path + "?" + urlencode(params))
        try:
            return status, json.loads(body)
        except ValueError:
            return status, body

    def ok(self, cmd, **params):
        status, answer = self.post(cmd, **params)
        self.assertEqual(status, 200, answer)
        self.assertNotIn("error", answer)
        return answer


# --- who may talk to the server ------------------------------------------------
class PhoneAccess(ServerTest):
    ROUTES = [("GET", p) for p in ("/", "/api/status", "/api/art", "/nothing-here")] + \
             [("POST", "/api/" + c) for c in ("playpause", "next", "prev", "seek", "play", "like", "skip", "fullscreen",
                                              "volup", "voldown", "select", "shutdown", "nonsense", *r.ASK_CMDS)]

    def test_every_route_needs_the_token(self):
        tab = FakeTab(self, "sc", playing=True, search=True)
        wrong = {"none": None, "empty": "", "wrong": "x" * len(r.TOKEN), "start of it": r.TOKEN[:-1],
                 "longer": r.TOKEN + "x", "not ASCII": "é"}
        for method, path in self.ROUTES:
            for what, token in wrong.items():
                with self.subTest(path=path, token=what):
                    status, body = self.phone(method, path, token, {"index": 0, "pos": 1, "by": 1, "src": "soundcloud"})
                    self.assertEqual((status, body), (403, "forbidden"))
        self.assertEqual((tab.got, KEYS, self.volume, r.stopping.is_set()), ([], [], 50, False))

    def test_the_token_opens_the_page_and_the_status(self):
        status, page = self.get("/")
        self.assertEqual((status, page), (200, r.PAGE))
        self.assertIn("<title>SC Remote</title>", page)
        self.assertEqual(self.get("/api/status")[0], 200)

    def test_another_device_gets_in_with_the_token_only(self):
        self.port = self.serve(LanServer)
        self.assertEqual(self.get("/api/status")[0], 200)
        self.assertEqual(self.get("/api/status", token="wrong")[0], 403)

    def test_commands_are_not_run_by_get(self):
        """A link or an image on some page can't press a button."""
        self.assertEqual(self.get("/api/volup")[0], 404)
        self.assertEqual(self.volume, 50)


class BridgeAccess(ServerTest):
    """The userscript's routes: this Mac only, and never a web page."""
    SCRIPT_HEADER = {"X-SC-Remote": "1"}
    ROUTES = [("POST", "/bridge/state?tab=x"), ("GET", "/bridge/commands?tab=x"), ("GET", "/bridge/debug")]

    def knock(self, method, path, headers=SCRIPT_HEADER, host=None, body=None):
        with r.bridge:  # something to fetch, or /bridge/commands would wait for it
            r.pending["x"] = [{"cmd": "next", "seq": 1, "at": time.time()}]
        return http_request(self.port, method, path, headers, body, host)[0]

    def test_the_userscript_gets_in(self):
        for host in (None, "127.0.0.1", "127.0.0.1:8765", "localhost:8765", "LOCALHOST", "[::1]", "[::1]:8765"):
            for method, path in self.ROUTES:
                with self.subTest(path=path, host=host):
                    self.assertEqual(self.knock(method, path, host=host, body="{}" if method == "POST" else None), 200)

    def test_the_custom_header_is_required(self):
        """Web pages can't send it here without a CORS preflight, which must fail too."""
        for method, path in self.ROUTES:
            for headers in ({}, {"X-SC-Remote": "0"}):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.knock(method, path, headers), 403)
            status, headers, _ = http_request(self.port, "OPTIONS", path, {
                "Origin": "https://evil.example", "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": "x-sc-remote"})
            self.assertGreaterEqual(status, 400)
            self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_other_hostnames_are_refused(self):
        """DNS rebinding: a page's own domain pointed at 127.0.0.1."""
        for host in ("evil.example", "evil.example:8765", "127.0.0.1.evil.example", "localhost.evil.example:8765",
                     "192.168.1.20:8765", "::1", ""):
            for method, path in self.ROUTES + [("GET", "/sc-remote.user.js")]:
                with self.subTest(path=path, host=host):
                    self.assertEqual(self.knock(method, path, host=host), 403)

    def test_other_devices_are_refused_even_with_the_token(self):
        self.port = self.serve(LanServer)
        for method, path in self.ROUTES + [("GET", "/sc-remote.user.js?")]:
            with self.subTest(path=path):
                self.assertEqual(self.knock(method, f"{path}&t={r.TOKEN}", host="127.0.0.1:8765"), 403)
        self.assertEqual(r.tabs, {})

    def test_the_header_does_not_replace_the_token(self):
        self.assertEqual(http_request(self.port, "GET", "/api/status", self.SCRIPT_HEADER)[0], 403)

    def test_the_userscript_download(self):
        status, headers, script = http_request(self.port, "GET", "/sc-remote.user.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["Content-Type"])
        self.assertIn(f"http://127.0.0.1:{r.PORT}", script)
        self.assertNotIn("__PORT__", script)
        self.assertNotIn(r.TOKEN, script)

    def test_bad_reports_are_refused(self):
        for body in ("", "not json", "[1]", "null"):
            with self.subTest(body=body):
                self.assertEqual(http_request(self.port, "POST", "/bridge/state?tab=x", self.SCRIPT_HEADER, body)[0], 400)


class TokenFile(unittest.TestCase):
    def token(self, content=None):
        with tempfile.TemporaryDirectory() as home:
            f = Path(home, ".sc_remote_token")
            if content is not None:
                f.write_text(content)
            token = load(home).TOKEN
            return token, f.read_text().strip(), stat.S_IMODE(f.stat().st_mode)

    def test_a_new_token_is_long_private_and_different_each_time(self):
        a, saved, mode = self.token()
        self.assertGreaterEqual(len(a), 11)
        self.assertEqual((saved, mode), (a, 0o600))
        self.assertNotEqual(a, self.token()[0])

    def test_the_saved_token_is_kept(self):
        self.assertEqual(self.token("my-token\n")[0], "my-token")

    def test_an_empty_file_does_not_let_everyone_in(self):
        for content in ("", "  \n"):
            token, saved, _ = self.token(content)
            self.assertGreaterEqual(len(token), 11)
            self.assertEqual(token, saved)


# --- commands ----------------------------------------------------------------------
class TabCommands(ServerTest):
    def test_buttons_reach_the_tab(self):
        tab = FakeTab(self, "sc")
        for cmd in ("playpause", "next", "prev", "like"):
            answer = self.ok(cmd)
            self.assertEqual((tab.got.pop(), tab.got), ({"cmd": cmd}, []))
            self.assertEqual((answer["source"], answer["title"]), ("soundcloud", "sc"))
        self.assertEqual(KEYS, [])

    def test_seek_and_play_carry_their_numbers(self):
        tab = FakeTab(self, "sc")
        self.ok("seek", pos="61.5")
        self.ok("play", index=3)
        self.ok("play", index=3, id=99)
        self.assertEqual(tab.got, [{"cmd": "seek", "pos": 61.5}, {"cmd": "play", "index": 3}, {"cmd": "play", "index": 3, "id": 99}])

    def test_bad_numbers_are_refused(self):
        tab = FakeTab(self, "sc")
        for cmd, params in (("seek", {}), ("seek", {"pos": "abc"}), ("seek", {"pos": "nan"}), ("seek", {"pos": "inf"}),
                            ("play", {}), ("play", {"index": "1.5"}), ("play", {"index": 1, "id": "x"})):
            with self.subTest(cmd=cmd, params=params):
                self.assertEqual(self.post(cmd, **params), (400, {"error": "bad parameters"}))
        self.assertEqual(tab.got, [])

    def test_commands_a_player_lacks(self):
        tab = FakeTab(self, "bc", site="bandcamp")
        self.ok("next")
        self.assertEqual(self.post("like"), (409, {"error": "That isn't available for Bandcamp"}))
        self.assertEqual(self.post("fullscreen")[0], 409)
        self.assertEqual(self.post("nonsense"), (404, "unknown command"))
        self.assertEqual(tab.got, [{"cmd": "next"}])

    def test_a_command_goes_to_the_player_on_the_phone_only(self):
        sc, bc = FakeTab(self, "sc", playing=True), FakeTab(self, "bc", site="bandcamp")
        self.ok("next", src="bandcamp")
        self.assertEqual((sc.got, bc.got), ([], [{"cmd": "next"}]))

    def test_the_tab_that_played_last_is_controlled(self):
        old = FakeTab(self, "old", playedAt=time.time() - 60)
        new = FakeTab(self, "new", playedAt=time.time() - 5)
        self.ok("next")
        self.assertEqual((old.got, new.got), ([], [{"cmd": "next"}]))

    def test_old_taps_are_not_replayed_to_a_frozen_tab(self):
        now = time.time()
        for age, cmd, kept in ((1, "next", True), (6, "next", False), (6, "search", True), (16, "search", False)):
            with self.subTest(cmd=cmd, age=age):
                r.pending["x"] = [{"cmd": cmd, "seq": 1, "at": now - age}]
                self.assertEqual(r.bridge_take("x"), [{"cmd": cmd, "seq": 1}] if kept else [])

    def test_a_report_is_held_at_most_a_second(self):
        holds = []
        with mock.patch.object(r, "bridge_take", lambda tab, wait=0: holds.append(wait) or []):
            for hold, held in (("0", 0), ("0.2", 0.2), ("1", 1), ("999", 1), ("-5", 0), ("junk", 1), ("nan", 1)):
                with self.subTest(hold=hold):
                    http_request(self.port, "POST", f"/bridge/state?tab=x&hold={hold}", {"X-SC-Remote": "1"}, "{}")
                    self.assertEqual(holds.pop(), held)


class VlcCommands(ServerTest):
    def test_buttons_reach_vlc(self):
        self.open_vlc()
        for cmd in ("playpause", "next", "prev", "fullscreen"):
            self.assertEqual(self.ok(cmd)["title"], "Movie (2008)")
        self.assertEqual(self.vlc_calls, [(c, "") for c in ("playpause", "next", "prev", "fullscreen")])

    def test_seek_stays_inside_the_movie(self):
        self.open_vlc(duration=100)
        for pos, sent in (("50.4", "50"), ("-5", "0"), ("1000", "99")):  # reaching the end would stop VLC
            self.ok("seek", pos=pos)
            self.assertEqual(self.vlc_calls.pop(), ("seek", sent))

    def test_skip_is_limited(self):
        self.open_vlc()
        for by, sent in (("-10", "-10"), ("10", "10"), ("99999", "600"), ("-99999", "-600")):
            self.ok("skip", by=by)
            self.assertEqual(self.vlc_calls.pop(), ("skip", sent))

    def test_bad_numbers_are_refused(self):
        self.open_vlc()
        for cmd, params in (("seek", {}), ("seek", {"pos": "x"}), ("seek", {"pos": "nan"}), ("skip", {}), ("skip", {"by": "nan"})):
            with self.subTest(cmd=cmd, params=params):
                self.assertEqual(self.post(cmd, **params)[0], 400)
        self.assertEqual(self.vlc_calls, [])

    def test_nothing_is_sent_when_vlc_has_nothing_open(self):
        self.assertEqual(self.post("playpause", src="vlc"), (409, {"error": "VLC isn't playing anything"}))
        self.assertEqual((self.vlc_calls, KEYS), ([], []))


class MacCommands(ServerTest):
    def test_volume_goes_in_steps_and_stays_in_range(self):
        for start, cmd, end in ((50, "volup", 56), (50, "voldown", 44), (97, "volup", 100), (3, "voldown", 0)):
            with self.subTest(start=start, cmd=cmd):
                self.volume = start
                r.slow["at"] = 0
                self.assertEqual(self.ok(cmd)["volume"], end)
                self.assertEqual(self.volume, end)

    def test_media_keys_without_the_userscript(self):
        self.now_playing = {"title": "Song", "app": "Firefox", "playing": True}
        for cmd, key in (("playpause", 16), ("next", 17), ("prev", 18)):
            self.assertEqual(self.ok(cmd)["title"], "Song")
            self.assertEqual(KEYS.pop(), key)

    def test_the_phone_is_told_when_media_keys_are_not_allowed(self):
        with mock.patch.object(r, "AXIsProcessTrusted", lambda: False):
            status, answer = self.post("next")
        self.assertEqual((status, KEYS), (200, []))
        self.assertIn("Accessibility", answer["error"])

    def test_switching_players(self):
        FakeTab(self, "sc", playing=True)
        self.open_vlc()
        self.assertEqual(self.get("/api/status")[1]["source"], "soundcloud")
        self.assertEqual(self.ok("select", src="vlc")["source"], "vlc")
        self.assertEqual(self.get("/api/status")[1]["source"], "vlc")
        for src in ("bandcamp", "nonsense"):
            self.assertEqual(self.post("select", src=src)[0], 409)
        self.assertEqual(self.get("/api/status")[1]["source"], "vlc")


class SearchCommands(ServerTest):
    MIX = "soundcloud:system-playlists:weekly:7"

    def test_search_is_passed_on_and_answered(self):
        found = {"items": [{"kind": "track", "id": 1, "title": "Hit"}], "more": False}
        tab = FakeTab(self, "sc", answer=found, search=True)
        self.assertEqual(self.post("search", scope="likes", q="élan & co", offset=30), (200, found))
        self.assertEqual(tab.got.pop(), {"cmd": "search", "scope": "likes", "q": "élan & co", "offset": 30})
        self.post("search", q="x" * 500, offset=-4)
        self.assertEqual(tab.got.pop(), {"cmd": "search", "scope": "all", "q": "x" * 200, "offset": 0})

    def test_opening_and_playing_results(self):
        tab = FakeTab(self, "sc", answer={"ok": True, "notice": "added"}, search=True)
        for cmd, params, sent in (
                ("open", {"kind": "user", "id": 5}, {"kind": "user", "id": 5}),
                ("open", {"kind": "system-playlist", "id": self.MIX}, {"kind": "system-playlist", "id": self.MIX}),
                ("playnext", {"kind": "track", "id": 5}, {"kind": "track", "id": 5}),
                ("playnow", {"kind": "track", "id": 5, "inKind": "playlist", "in": 6},
                 {"kind": "track", "id": 5, "inKind": "playlist", "in": 6})):
            with self.subTest(cmd=cmd, params=params):
                self.assertEqual(self.ok(cmd, **params)["notice"], "added")
                self.assertEqual(tab.got.pop(), dict(sent, cmd=cmd))

    def test_bad_requests_never_reach_the_tab(self):
        tab = FakeTab(self, "sc", search=True)
        for cmd, params in (("search", {"scope": "secrets"}), ("search", {"offset": "x"}),
                            ("open", {}), ("open", {"kind": "track", "id": 1}), ("open", {"kind": "playlist", "id": "../me"}),
                            ("open", {"kind": "playlist", "id": "-1"}), ("open", {"kind": "system-playlist", "id": "1"}),
                            ("open", {"kind": "system-playlist", "id": self.MIX + "/../../me"}),
                            ("playnow", {"kind": "user", "id": 1}), ("playnext", {"kind": "user", "id": 1}),
                            ("playnow", {"kind": "track", "id": 1, "inKind": "user", "in": 2}),
                            ("playnow", {"kind": "playlist", "id": 1, "inKind": "playlist", "in": 2})):
            with self.subTest(cmd=cmd, params=params):
                self.assertEqual(self.post(cmd, **params), (400, {"error": "bad parameters"}))
        self.assertEqual(tab.got, [])

    def test_a_tab_that_can_search_is_needed(self):
        tab = FakeTab(self, "embed")
        status, answer = self.post("search", q="x")
        self.assertEqual((status, tab.got), (409, []))
        self.assertIn("Open soundcloud.com", answer["error"])

    def test_playing_a_result_pauses_other_players_without_toggling(self):
        FakeTab(self, "main", answer={"ok": True}, search=True)
        embed = FakeTab(self, "embed", playing=True)
        old = FakeTab(self, "old", playing=True, canPause=False)  # could only toggle, which might start it
        bc = FakeTab(self, "bc", site="bandcamp", playing=True)
        answer = self.ok("playnow", kind="track", id=5)
        self.assertEqual(answer["source"], "soundcloud")
        deadline = time.time() + 2
        while not embed.got and time.time() < deadline:
            time.sleep(.01)
        self.assertEqual((embed.got, old.got, bc.got), ([{"cmd": "pause"}], [], []))

    def test_a_refused_start_is_reported_and_pauses_nothing(self):
        FakeTab(self, "main", answer={"error": "The browser is blocking playback"}, search=True)
        embed = FakeTab(self, "embed", playing=True)
        status, answer = self.post("playnow", kind="track", id=5)
        self.assertEqual((status, answer["error"]), (200, "The browser is blocking playback"))
        time.sleep(.1)
        self.assertEqual(embed.got, [])


class Stopping(ServerTest):
    def test_stop_pauses_whatever_plays(self):
        sc = FakeTab(self, "sc", playing=True)
        bc = FakeTab(self, "bc", site="bandcamp", playing=True, canPause=False)
        self.open_vlc(playing=True)
        self.now_playing = {"title": "Song", "app": "Music", "playing": True}
        self.assertEqual(self.post("shutdown"), (200, {"stopped": True}))
        self.assertEqual((sc.got, bc.got), ([{"cmd": "pause"}], [{"cmd": "playpause"}]))
        self.assertEqual((self.vlc_calls, KEYS), ([("pause", "")], [16]))
        self.assertTrue(r.stopping.wait(5))  # set just after the phone got its answer

    def test_stop_starts_nothing_that_was_paused(self):
        sc = FakeTab(self, "sc")
        self.open_vlc()
        self.now_playing = {"title": "Song", "app": "Music", "playing": False}
        self.assertEqual(self.post("shutdown")[0], 200)
        self.assertEqual((sc.got, self.vlc_calls, KEYS), ([], [], []))

    def test_it_will_not_start_beside_a_program_on_the_same_local_port(self):
        """The userscript would talk to that program instead."""
        with socket.create_server(("127.0.0.1", 0)) as other, mock.patch.object(r, "PORT", other.getsockname()[1]), \
                mock.patch.object(r, "advertise", side_effect=AssertionError("it started")):
            with self.assertRaisesRegex(SystemExit, "Can't listen on port"):
                r.main()


if __name__ == "__main__":
    unittest.main()
