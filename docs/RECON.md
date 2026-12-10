# DataNodes live recon — 2026-12-08

All items below were verified live from this machine unless marked otherwise.

## Share link

`GET https://datanodes.to/<code>` → `302` to `https://datanodes.to/download`,
sets cookie `file_code=<code>` (domain `.datanodes.to`, 1 hour).

The `/download` page shows the filename and size. Dead links render
`File not found`.

## Free flow (live shape)

Step 1:

- `#downloadReveal` contains `#method_free` (a submit button) and
  `#downloadForm` with `op=download1`, `id=<code>`, `fname=<name>`.
- Button text: `Continue`. It is enabled ~6s after load.
- Clicking it may open an ad tab instead of submitting. A synthetic click is
  not a reliable submitter.
- Reliable submit: append
  `<input type="hidden" name="method_free" value="Free Download >>">`
  to `#downloadForm`, then `HTMLFormElement.prototype.submit.call(form)`.
  Exactly one POST `/download` is allowed.

Step 2:

- Text `STEP 2 OF 2`, Turnstile widget `div.cf-turnstile`
  (`data-sitekey="0x4AAAAAAD8U9nktqncPIkBM"`), hidden input
  `[name=cf-turnstile-response]`.
- Free button: `button[data-dl-free]` with text
  `Free download` / `5 second wait, standard speed`.
- Clicking it can open ad tabs. Each click must be followed by closing popups.
  Live run needed **3 clicks** before the download POST fired.
- On success the page shows `Download started` and the browser begins a
  download.
- The real handoff is `POST /download` with header `X-Dn-Dl: 1`, returning JSON:
  `{"url":"https%3A%2F%2Fnode42.datanodes.to..."}` (percent-encoded).
- Decode with `urllib.parse.unquote`.
- The page also emits a browser `download` event with the same URL.

## Direct file URL (live)

`https://node42.datanodes.to:8443/d/<opaque-token>/fixture_1mb.bin`

Response:

- `200 OK`, `Content-Type: application/octet-stream`
- `Content-Length: 1048576`
- `Content-Disposition: attachment`
- `Accept-Ranges: bytes`
- `Server: nginx`
- `Connection: close`

Plain `curl` with only a Chrome UA and `Referer: https://datanodes.to/`
downloaded it successfully; **cookies were not required**. SHA-256 matched the
uploaded fixture exactly. Range requests are supported.

## Browser / Turnstile (critical)

- Playwright's bundled Chromium, headless or headful: Turnstile `/pat/`
  returns `401`, token stays empty.
- Patchright + Playwright-launched Chrome (headful): same `401`, token empty.
- **Real Chrome spawned by us** with `--remote-debugging-port`, dedicated
  `--user-data-dir`, no `--enable-automation`, attached with Playwright
  `connect_over_cdp`: **Turnstile auto-solved**, token 773–794, no checkbox
  click. This is the winning backend.
- Chrome 158 on this network needs:
  `--disable-quic --disable-features=EncryptedClientHello,UseDnsHttpsSvcb`
  otherwise `ERR_QUIC_PROTOCOL_ERROR` / `ERR_CONNECTION_CLOSED`.
- Offscreen window used during tests: `--window-position=-3000,-3000
  --window-size=1440,900`. On Linux the browser will run on Xvfb instead.
- Persistent profile is reused; first solve warms `cf_clearance`.

## Anonymous upload (test fixtures)

`https://datanodes.to/upload` with Playwright Chromium headless:

1. `goto https://datanodes.to/upload`
2. `input#fileUpload.set_input_files(path)`
3. check `#copyTos`
4. click button matching `Upload 1 file`
5. wait for text `datanodes.to/<code>` and `Link ready`

The upload POST goes to `https://node42.datanodes.to/cgi-bin/...`, no Turnstile
on the anonymous uploader. Works headless.

Live fixture created: `https://datanodes.to/cw2l3rtgxpk3` (1 MB random,
SHA-256 `9731F113F1F5A312601BBA9D34DC70FB27757F7620FD01CF9B9B00712D06434C6`).
It expires 5 days after the last download.

## API

- `/api/file/direct_link` is documented for **your own files** and requires a
  key; free keys are reported to get 403. User has no Premium, so the browser
  path is the only path. API support stays dormant behind a config key.
- `/api/files/check` returned `{"status":400,"msg":"Invalid key"}` without a
  key, despite the docs claiming otherwise.

## Rare late captcha

Live stress (30 resolves, 2026-12-08) did not reproduce it, but the path is
implemented and unit-tested:

- `POST /download` can answer `{"reload": true}` after the countdown. The site
  then calls `location.reload()` once, guarded by
  `sessionStorage["dn_dl_retry"]`; a second reload shows "The robot check did
  not go through". `dn` clears that flag and restarts the free flow from the
  share URL (fresh step 1), then solves the new Turnstile (max 3 rounds).
- Verified by reading the live `DownloadCountdown-005fca1b.js` bundle; the
  forced-reload live test is `DN_FORCE_RELOAD=1`.
- A captcha can appear in a popup at the very end. Cloudflare/datanodes popups
  are kept and solved; ad popups are closed. The main page is re-checked for a
  token before every free click.
- If Turnstile reports `verification failed`, the link is retried from scratch
  (fresh page, same warm profile).

## Ads / popups

The step-2 page detects adblock. Ad scripts/iframes must be allowed to load.
Policy: close popups, abort off-site top-level navigation, abort the browser
download of the final file, but do not block ad subresources. Never write ad
bytes to the output directory.

Observed ad hosts: `dvwztnx4ab3fl.cloudfront.net`, `ukankingwithea.com`,
`dyetcannotc.org`, `nsistentlypzone.org`, Google Analytics/DoubleClick.

## Test log (2026-12-08)

- Anonymous 1 MB / 8 MB / 64 MB fixtures uploaded; links live.
- 30/30 consecutive resolves succeeded with the CDP Chrome backend (18–31 s
  each); zero extra captchas observed in that sample.
- 20/20 full resolve+download cycles succeeded (1 MB and 8 MB alternating),
  hashes matched; 50 live cycles total in that run.
- Forced late-captcha reload (`DN_FORCE_RELOAD=1`) restarted from the share URL,
  solved the fresh Turnstile, downloaded 1 MB, hash matched.
- Captcha-popup detection/solve branch exercised with a local page: 1 popup,
  solved.
- Chrome, Edge and Brave each resolved the live link successfully (22–24 s).
- 64 MB download: 9.2 s, 6.9 MB/s single stream, SHA-256 matched.
- Resume from a 4 MB `.part`: completed 8 MB, SHA-256 matched.
- Local unit/integration suite: 25 passed (Range, resume, HTML trap, 429,
  redirect trap, state, controller).
- Multi-file live batch (7 files, 105 MB): auto 14.3 s (7.6 MB/s),
  fixed 1 stream 18.3 s (5.9 MB/s), fixed 7 streams 14.2 s (7.7 MB/s);
  all 7 SHA-256 hashes verified. Auto matched the best fixed run.
- Resolve concurrency experiment: 1 tab 134 s; 2 tabs 104 s (one run
  correct); **3 tabs 64 s but mixed files** — two 8 MB links resolved to the
  64 MB URL because the site keys the handoff to a shared `file_code` cookie.
  Resolution is now serialized by default. A page-`fname` vs final-URL check
  refuses mismatched files if this ever regresses.
- Controller simulation (global pipe + per-stream penalty): 98.3 % of the
  oracle's throughput, settling at limit 6 vs oracle 5.

## Bazzite / Linux install

- Bazzite is Fedora Atomic; Distrobox is preinstalled and recommended over
  `rpm-ostree` layering.
- Primary: Fedora Distrobox with `google-chrome-stable` (or Chromium/Edge/
  Brave), `xorg-x11-server-Xvfb`, `uv`, and the tool.
- Host wrapper `~/.local/bin/dn` calls `distrobox enter <name> -- dn "$@"`.
- Distrobox mounts `$HOME`, so downloads land in the real home directory.
- Fallback: native Fedora + `dnf install xorg-x11-server-Xvfb` + Chrome;
  Bazzite would need rpm-ostree layering and a reboot.

## Multi-browser

Backend accepts Chrome, Chromium, Edge, Brave, Vivaldi, Opera (any Chromium
binary), plus Playwright Chromium and Camoufox as fallbacks. The proven Turnstile
path is the CDP-spawned Chromium-family browser. Auto mode uses the highest
live-scored browser, default Chrome.
