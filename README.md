# Downpour (`dn`)

A usage guide for `dn`: paste share links, walk away, come back to complete
files in one directory.

`dn` is a batch downloader for file hosts that put a free download behind a
browser challenge. It resolves each link with a real Chromium-family browser,
then streams the file over plain HTTP with resume support. Downloads run in
parallel and the concurrency adapts to the bandwidth you actually get.

**Status:** `datanodes.to` is implemented and live-tested. `fuckingfast.co` and
`filekeeper.net` are protocol-verified and are the next adapters; see
[Roadmap](#roadmap).

---

## What it does

- Accepts one link, a list of links, a directory of link files, or stdin.
- Drives a normally-spawned Chrome over CDP (not a Playwright-launched browser),
  which is what gets past Cloudflare Turnstile on datanodes.
- Handles the two-step free flow, Turnstile, ad popups, the late captcha popup,
  and the server's `reload` answer.
- Streams one HTTP connection per file, with Range resume from a `.part` file.
- Downloads several files at once and adapts the number of streams.
- Writes a SHA-256 manifest and can verify it later.
- Can detach, notify on completion, and be stopped cleanly.

No premium account, API key, proxy list, captcha farm, or browser extension is
involved.

## Requirements

- Python 3.11 or newer.
- A Chromium-family browser. Google Chrome is recommended; Chromium, Edge and
  Brave also work. Playwright's bundled Chromium is a last resort.
- Linux: `Xvfb` for invisible operation. Without it, `dn` can still use your
  current `$DISPLAY` (`--no-xvfb`), but the window will be visible.
- Windows and macOS: the browser window is positioned off-screen.

## Install

### Bazzite / Fedora Atomic (recommended)

```bash
git clone https://github.com/Katzover/downpour.git
cd downpour
bash install-bazzite.sh
```

The installer creates a Fedora Distrobox named `dn`, installs Google Chrome,
Xvfb and the tool inside it, and puts a `dn` wrapper in `~/.local/bin`. `$HOME`
is shared, so downloads land in your real home directory. Nothing is layered
onto the immutable host, so no reboot is needed.

If `~/.local/bin` is not on your `PATH`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

### Normal Fedora / Debian / Ubuntu

```bash
git clone https://github.com/Katzover/downpour.git
cd downpour
bash install-native.sh
```

Or manually:

```bash
# Fedora
sudo dnf install chromium xorg-x11-server-Xvfb python3-pip
# Debian / Ubuntu
sudo apt install chromium xvfb python3-pip

python3 -m pip install --user -e .
```

### Windows (development)

```powershell
git clone https://github.com/Katzover/downpour.git
cd downpour
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\dn doctor
```

## Check the installation

```bash
dn doctor
dn doctor --live https://datanodes.to/<code>
dn browsers
dn browsers --test https://datanodes.to/<code>
```

`doctor` checks Python dependencies, discovered browsers, Xvfb, and that the
output directory is writable. `--live` resolves one real link end-to-end.
`browsers --test` repeats the live resolve with every browser it finds.

## Quick start

```bash
# one link
dn get https://datanodes.to/abcdef123456 -o ~/Downloads/dn

# a file of links, one per line
dn get ~/links.txt -o ~/Downloads/dn

# run after the terminal closes, notify when finished
dn get ~/links.txt -o ~/Downloads/dn --detach --notify

# watch it
dn status -o ~/Downloads/dn
dn verify -o ~/Downloads/dn

# stop a detached run cleanly
dn stop
```

## Input format

`dn get` accepts any mix of:

- `https://datanodes.to/<code>` share links.
- A path to a text file with one link per line.
- A directory; every regular non-hidden file in it is read as a link list.
- `-` to read links from stdin.

Lines may contain comments (`# ...`), and comma- or space-separated lists are
split. Blank lines are ignored. Duplicate links are collapsed before work
starts.

## Commands

| Command | What it does |
|---|---|
| `dn get <links...>` | Resolve and download. |
| `dn status -o DIR` | Show queue counts, bytes downloaded, and whether a run is alive. |
| `dn verify -o DIR` | Re-hash every file listed in `manifest.jsonl`. |
| `dn doctor` | Check dependencies, browsers, Xvfb, output directory. |
| `dn doctor --live URL` | Resolve one real link as a smoke test. |
| `dn browsers` | List discovered browsers. |
| `dn browsers --test URL` | Live-resolve with each browser. |
| `dn stop` | Ask a detached run to stop; the `.part` files are kept. |
| `dn extract -o DIR` | Extract single and multipart archives already in a directory. |

## `dn get` flags

| Flag | Meaning |
|---|---|
| `-o, --output DIR` | Output directory. Default: `~/Downloads/datanodes`. |
| `--max-streams auto` | Adaptive concurrency (default, start 4, cap 24). |
| `--max-streams N` | Fixed number of concurrent files (hard cap 64). |
| `--browser auto` | `auto`, `chrome`, `chromium`, `edge`, `brave`, `vivaldi`, `opera`, or a path. |
| `--profile DIR` | Browser profile directory. One run per profile. |
| `--no-xvfb` | Use the current `$DISPLAY` instead of a private Xvfb. |
| `--no-sandbox` | Pass `--no-sandbox` to Chrome (some containers need it). |
| `--no-block-heavy` | Allow images, fonts and media if the site reports adblock. |
| `--retries N` | Per-file download retries. Default: 3. |
| `--resolve-retries N` | Browser resolve retries per link. Default: 2. |
| `--json` | JSON-lines events instead of human progress. |
| `--no-manifest` | Do not write `manifest.jsonl`. |
| `--force` | Re-download files already marked done. |
| `--extract` | Auto-extract archives after download finishes. |
| `--extract-dir DIR` | Where to extract (default: a folder per archive inside the output). |
| `--delete-parts` | Delete archive parts after successful extraction. |
| `--detach` | Run in the background and return immediately. |
| `--notify` | Desktop notification when the run finishes. |

## What happens to a link

1. The link is normalized and de-duplicated.
2. The share page is opened in a real browser. On datanodes the flow is:
   `GET /<code>` → `302 /download` with a `file_code` cookie → submit the
   `method_free` form once → step 2 loads Turnstile → press the free button.
3. Turnstile is normally solved by the real browser. If it stalls, `dn` clicks
   the widget with trusted mouse input. A second captcha or the server's
   `{"reload": true}` answer restarts the flow from the share URL.
4. The server answers with a direct CDN URL. `dn` validates the host and the
   filename, and aborts the browser's own download so the file is not fetched
   twice.
5. The file is streamed to `<name>.part`, resumed with Range if it already
   exists, checked against free disk space, and renamed to the final name only
   after the size is complete.
6. SHA-256 is recorded in `manifest.jsonl`.

Only `datanodes.to` and its subdomains are accepted as file payloads. Every
redirect hop is validated before it is followed. HTML and JSON responses are
rejected, so an ad page can never be saved as a `.bin`.

## Concurrency

The CDN pins a session to a lane, so `dn` uses one HTTP stream per file and
adapts the number of files in flight:

- starts at 4 streams;
- measures aggregate goodput for 30 s;
- adds one stream for 30 s and keeps it only if goodput improves by at least 5%;
- otherwise reverts and cools down for 60 s;
- halves immediately on HTTP 429/503 or an error rate above 5%;
- never exceeds `--max-streams` (default 24, hard cap 64).

A stalled file is retried. An expired direct URL is re-resolved through the
browser without restarting the file; the `.part` is kept.

## Files and state

Inside the output directory:

| Path | Meaning |
|---|---|
| `<file>` | Completed downloads. |
| `<file>.part` | Incomplete download; kept for resume. |
| `manifest.jsonl` | One JSON line per completed file: name, size, SHA-256, source URL. |
| `.dn.lock` | Output-directory lock with the running PID. |

Outside the output directory:

| Platform | State | Data |
|---|---|---|
| Linux | `$XDG_STATE_HOME/dn` (default `~/.local/state/dn`) | `$XDG_DATA_HOME/dn` (default `~/.local/share/dn`) |
| Windows | `%LOCALAPPDATA%\dn\state` | `%LOCALAPPDATA%\dn\data` |
| macOS | `~/Library/Application Support/dn/state` | `~/Library/Application Support/dn/data` |

The SQLite queue is `state/state.db`; run logs are in `state/logs/`; failure
screenshots and HTML dumps are in `state/failures/`. The browser profile and its
lock live under `data/browser/<name>/`. `dn stop` writes `state/dn.stop`, which
a running process watches.

## Resume, stop, retry

- Re-run the same command to resume. Existing `.part` files continue from their
  current size; completed files are skipped.
- `--force` deletes the target and its `.part` before downloading again.
- `dn stop` cancels active downloads and resolve tasks, keeps `.part` files, and
  releases the output and profile locks.
- A direct link that answers `403`/`410` is treated as expired: `dn` re-resolves
  the share link and continues from the `.part`.
- A file that fails all retries is marked `failed` in the queue and reported at
  the end of the run.

## Extracting split archives

Repacks usually arrive as multipart archives (`.part1.rar`, `.part01.rar`,
`.7z.001`, `.zip.001`, `.z01` + `.zip`, old-style `.r00` …). Two ways to
combine them:

```bash
# download and extract in one go
dn get ~/links.txt -o ~/Downloads/game --extract

# extract archives already sitting in a directory
dn extract -o ~/Downloads/game
```

Each set is extracted into its own folder named after the archive
(`~/Downloads/game/Game_--_..._/`), so parts from different games never mix.
Single `.zip`/`.rar`/`.7z` files in the directory are extracted the same way.
The scan is non-recursive and ignores `.part` files from unfinished downloads.

Backend: 7-Zip if it is installed (`7z` on `PATH`, or `C:\Program Files\7-Zip`
on Windows). Without it, only plain `.zip` files are extracted, using
Python's own zip reader. `dn doctor` reports whether 7-Zip was found.

Useful flags: `--extract-dir DIR` to put all extracted folders elsewhere,
`--delete-parts` to remove the archive parts after a successful extraction
(kept by default), `--force` to re-extract over an existing folder (otherwise
a set whose folder already has files is skipped).

## Troubleshooting

| Symptom | Fix |
|---|---|
| Turnstile never issues a token | Make sure `dn` uses a real Chrome (`dn doctor`), not Playwright's Chromium. Try `--browser chrome`. |
| “adblock detected” | Retry with `--no-block-heavy`, which stops blocking images/fonts. |
| “browser profile is already in use” | Another run owns the profile. Wait, or pass `--profile <dir>`. |
| Chrome exits in Distrobox | `--no-sandbox` (auto-detected inside containers, but can be forced). |
| No Xvfb on Linux | Install `xorg-x11-server-Xvfb`, or run with `--no-xvfb` and accept a visible window. |
| `dn stop` does nothing on Windows | The runner watches `%LOCALAPPDATA%\dn\state\dn.stop`; give it a few seconds. |
| Stale output lock | The lock stores a PID. If that process is gone, the next run reclaims it. |
| A run died mid-file | Re-run the same command; the `.part` resumes. |
| The site changed its flow | `dn doctor --live <link>` and read the screenshot/HTML in `state/failures/`. |

## Safety and limits

- Only the supported host and its subdomains are accepted as file payloads.
  Off-site redirects are refused.
- Ad and popup tabs are closed; off-site top-level navigation is aborted; the
  browser's own copy of the final file is cancelled.
- HTML/JSON payloads are rejected before they can become a saved file.
- Filenames are sanitized; no path traversal; existing files are not overwritten.
- No premium accounts, API keys, proxy rotation, captcha farms, or account
  sharing.
- Free downloads still carry the host's wait and ads. `dn` hides the ads from
  you and never saves them.
- The free flow is an anti-bot challenge. Automating it may be contrary to the
  host's terms; use it only for files you are entitled to download.
- The host changes its flow every few months. The adapter boundary exists so a
  change stays local.

## Roadmap

- **fuckingfast.co** — `POST /f/<id>/go` returns `HX-Redirect` with a
  `dl.fuckingfast.co` URL. Verified live; no browser or cookies needed.
- **filekeeper.net** — `POST /download` with `op=download2` returns a `302` to a
  signed `fetchio.cc` URL. Verified live; no cookies, countdown, or browser
  needed. Range resume confirmed.
- Rename the package/distribution to `downpour`, neutral strings, and optional
  duplicate skipping by filename + size.

## License

GNU Affero General Public License v3.0 or later. See [LICENSE](LICENSE).

This is a non-commercial, community project. The AGPL keeps derivatives and
network-exposed modifications open. If you need terms without the AGPL's
source-sharing obligations — for example, paid redistribution or a commercial
hosted service — contact the maintainer for a separate license.
