# SoundCloud phone remote

[![Tests](https://github.com/jeromel05/soundcloud-phone-remote/actions/workflows/tests.yml/badge.svg)](https://github.com/jeromel05/soundcloud-phone-remote/actions/workflows/tests.yml)

Control SoundCloud, Bandcamp and movies in VLC on your Mac from your phone, Spotify-Connect style.
A small Python web server on the Mac serves a remote-control page; open it on
your phone (same Wi-Fi) by scanning the QR code printed in the terminal.

![The remote on a phone: the player, the Up next queue and the search results](docs/screenshot.png)

*Player, queue and search (made-up music).*

- Cover art, title, artist and a live progress bar
- Play/pause, next, previous, Mac volume
- With the userscript: SoundCloud's **Next up** queue (tap a track to play it),
  tap/drag to seek, and like/unlike
- **Search** (magnifier, with the userscript and a soundcloud.com tab open):
  search all of SoundCloud, or filter your own likes, playlists and history.
  Tap a track to play it now, or its ≡+ button to add it to Next up. Playlists,
  albums and artists open to their tracks; tapping a track in a playlist plays
  the playlist from there
- **Embedded SoundCloud players** on other sites count as SoundCloud too, once
  you've pressed play in them (no likes there: the embed isn't signed in)
- **Bandcamp** (with the userscript): track, artist, cover, seeking, and the
  album's track list on album pages; the bottom player on collection pages works too
- **VLC**: movie title, seekable progress bar, −10 s / +10 s, play/pause, fullscreen
- **Switch players**: when several are open, tap SoundCloud | Bandcamp | VLC at
  the top, e.g. to pause the movie and start music. The phone also follows
  whichever player you start on the Mac.
- **Stop remote** button: pauses whatever is playing and shuts the server down,
  so the Mac can go to sleep

## Setup

macOS only. Use Apple's `/usr/bin/python3`; reading cover art in basic mode
relies on its Apple signature.

```sh
/usr/bin/python3 -m venv ~/.sc-remote
~/.sc-remote/bin/pip install pyobjc-framework-Quartz pyobjc-framework-ApplicationServices qrcode
```

Run it (`caffeinate` keeps the Mac awake only while the remote runs):

```sh
caffeinate -i ~/.sc-remote/bin/python remote_sc.py
```

Scan the QR code with your phone. Tip: "Add to Home Screen" for an app-like
remote. The link contains an access token, saved in `~/.sc_remote_token`, so the
bookmark keeps working across restarts.

### Which link to bookmark

The Mac's IP address changes now and then, so the QR code avoids it. The terminal
prints up to three links, the most lasting first:

1. **Tailscale address** (`100.x.y.z`), when [Tailscale](https://tailscale.com/)
   runs on the Mac. It never changes and works on any network, encrypted, but
   the phone needs Tailscale switched on too.
2. **The Mac's name** (`Your-Mac.local`), on the same Wi-Fi. It only changes if you
   rename the Mac. Some Android phones don't look up `.local` names, particularly
   with a VPN on.
3. **The plain IP address**, as a last resort. To keep it from changing, reserve it in
   your router, and set System Settings → Wi-Fi → Details → **Private Wi-Fi address**
   to Fixed or Off: with Rotating, the router takes the Mac for a new device each time.

Closing the lid still puts the Mac to sleep (`caffeinate -i` only blocks idle
sleep). The phone shows "Can't reach the Mac" meanwhile and reconnects by itself
after wake-up.

### Userscript (recommended)

One script covers SoundCloud and Bandcamp; install it in each browser you use them in.

1. Install a userscript manager: [Violentmonkey](https://violentmonkey.github.io/)
   in Firefox, [Tampermonkey](https://www.tampermonkey.net/) in Chrome. In Chrome
   also open `chrome://extensions` → Tampermonkey → Details and turn on
   **Allow User Scripts**.
2. With the remote running, open <http://127.0.0.1:8765/sc-remote.user.js> in
   that browser and click **Install** (or **Update**).
3. Reload your SoundCloud / Bandcamp tabs (and pages with embedded SoundCloud players).
4. Allow autoplay for the site (Firefox: lock icon → Permissions → Autoplay →
   Allow Audio and Video; Chrome: lock icon → Site settings → Sound → Allow).
   Otherwise the browser refuses to start playback from the remote until you've
   clicked the tab once. The phone tells you when this happens.

## How it works

**Full mode** (userscript installed, SoundCloud or Bandcamp tab open): on SoundCloud
the userscript reaches the internal play manager inside the page; on Bandcamp it
uses the page's player and track list. Either way it reports the player state to
the server every second and runs commands from the phone. The server holds each
report's reply until a command arrives (or a second passes), so taps act at once.
Search runs in the soundcloud.com tab too: it asks SoundCloud's API the way the
site does (signed in as you), and hands what you pick to the play manager as the
site's own play and "Add to Next up" buttons do. Your likes, playlists and history
are fetched once (the first time takes a few seconds for a big library) and then
filtered as you type.
In SoundCloud's embedded player (`w.soundcloud.com` iframes) the script talks to
the embed's own, simpler play manager; an embed joins only after it has played,
so a page full of embeds doesn't flood the remote.

**Basic mode** (no userscript, or no SoundCloud tab): buttons send macOS media
keys, and "Now playing" comes from macOS's system-wide Now Playing info, the
same data Control Center shows. Media keys need Accessibility permission for
your terminal app (System Settings → Privacy & Security → Accessibility).

**VLC** is controlled over AppleScript; nothing to install. The first time,
macOS asks whether your terminal may control VLC: allow it. The remote never
launches VLC itself; it only shows up once VLC has something open.

The server switches between all of these automatically.

## Files and tests

- `remote_sc.py`: the server
- `phone.html`: the page it serves to the phone (read at startup, so restart the
  remote after changing it)
- `sc_remote.user.js`: the userscript, served to your browser by the remote
- `test_remote_sc.py`: tests for access control and commands. They use a fake
  browser, VLC and Now Playing, so they don't touch your players or your link:

```sh
python3 -m unittest
```

GitHub runs them on every push to `main` and every pull request, on macOS with Python 3.9 and 3.14.

## Security

- Phone endpoints require the random access token from the QR code.
- The userscript endpoints accept only connections from the Mac itself carrying
  a custom header, so other devices and ordinary web pages can't use them.
- Plain HTTP on your local network. Intended for a trusted home Wi-Fi.
- With a VPN other than Tailscale on, allow local network (LAN) connections in the VPN app, or the
  phone can't reach the Mac.

## Caveats

- Port 8765 must be free. If another program has it, the remote says so and exits.
- The userscript depends on SoundCloud's internal (undocumented) code and on
  Bandcamp's page layout. A site update can break it; the remote then falls back
  to basic mode.
- Bandcamp pages on an artist's own domain (not `*.bandcamp.com`) aren't covered.
- Search needs a soundcloud.com tab (an embedded player can't search). "Add to
  Next up" queues after anything already in Next up, as on SoundCloud. Tracks
  SoundCloud only previews for your account (Go+) are greyed out.
- Basic mode uses macOS's private MediaRemote framework, which Apple may change.
- VLC's scripting doesn't expose its playlist, so movies get no "Up next" list.
- Headphones with wear detection (AirPods, Sennheiser Smart Pause, ...) pause
  anything that starts while they're not being worn.

## License

[MIT](LICENSE)
