# gemweb

Generate images with Nano Banana through your own signed-in Gemini website account, from the
command line or as an MCP server. It drives the Gemini web app the way the browser does, using a
modified copy of the Gemini-API library, included in `gemini_webapi/`.

A small Chrome extension keeps the sign-in fresh. It hands Chrome's own Gemini cookies to gemweb
on the same PC whenever Chrome refreshes them, so you don't have to copy cookies by hand.

Unofficial. Not affiliated with or endorsed by Google. It uses your own account and your own
plan's allowance; use it at your own risk and within Google's terms.

**Platform:** Windows 10/11, Python 3.11 or newer, Google Chrome 116 or newer.

## What it does

- `gen`: a queue of image jobs, up to 4 at a time, with reference images (`-i`, up to 10), exact
  sizes (`-r 2720x1530`) or aspects (`-a 16:9`), animated GIFs (`--gif`), and word-for-word prompts
  (`--direct`).
- Saves the full-size original Google serves (not the downscaled preview), then deletes the
  working chat it made. `--gif` and `--verify` need the chat afterwards, so those keep it in your
  Gemini history, as does `--keep-chat`.
- `mcp`: a stdio MCP server (`generate_image`, `check_job`, `cancel_job`, `list_resolutions`),
  with background jobs for big batches.
- Multi-account browsers: `accounts` lists the Google accounts the sign-in holds, `set-account`
  picks one by number or by address, and a pin makes gemweb refuse to run on any other account.
- `doctor`: a health check of the setup, the sign-in and the account.

## Folder layout

```
gemweb.py                     the tool
chrome/extension/             the Chrome extension (load it unpacked)
chrome/host/                  the extension's local helper (native messaging host)
gemini_webapi/                the Gemini-API library, modified for gemweb (AGPL-3.0)
tests/                        offline test suites (fake clients, no network) and one live check
```

## Setup

### 1. The library's venv

The modified library is already in `gemini_webapi/`. Give it its own venv: the first `pip` line
installs the dependencies from `requirements.lock`, checked against their hashes, and the last
line points the venv at the library's `src` folder (nothing is built or downloaded for it).

```powershell
cd gemini_webapi
python -m venv .venv
.venv\Scripts\python -m pip install --require-hashes -r requirements.lock
.venv\Scripts\python -c "import pathlib, sysconfig; pathlib.Path(sysconfig.get_paths()['purelib'], 'gemini_webapi.pth').write_text(str(pathlib.Path('src').resolve()))"
cd ..
```

The venv remembers where the folder is. To keep the library somewhere else, move the
`gemini_webapi` folder, delete its `.venv`, repeat the steps above in the new place, and set
`GEMWEB_LIBRARY` to it (see [Settings](#settings)).

### 2. The sign-in

**With the Chrome extension (recommended).** Chrome binds Google's cookies to itself and refreshes
them, so a copy taken out of Chrome stops working within hours. The extension keeps gemweb's copy
in step.

1. Register the helper once: `python gemweb.py chrome-setup` (writes one key under
   `HKCU\Software\Google\Chrome\NativeMessagingHosts`; `chrome-setup --remove` undoes it).
2. Open `chrome://extensions`, switch on Developer mode, click **Load unpacked** and pick
   `chrome/extension`. Use the Chrome profile that is signed in to your Gemini account.
3. Click the extension's icon and **Send now**. The popup shows the last hand-over and an account
   menu.

The extension itself makes no network requests. It only talks to the helper on your PC, and only
that extension's ID may start the helper. To fill the account menu, the helper opens
gemini.google.com with the saved sign-in, at most once a day unless you click Refresh. Chrome must
be running for the sign-in to stay fresh. Run `chrome-setup` again after moving the gemweb folder
or the library.

**By hand.** `python gemweb.py cookie-ui` opens a local page where you paste the Cookie header of
a signed-in gemini.google.com tab. A session taken from a Firefox private window that you close
right after lasts longest. Saving by hand pauses the extension's feed until you click **Send now**.

### 3. Pick the account

```powershell
python gemweb.py accounts                      # 0 = the first account in the browser
python gemweb.py set-account you@gmail.com     # use that account and pin it
python gemweb.py doctor                        # check everything
```

## Usage

```powershell
python gemweb.py gen "a watercolor carrot"                      # into .\gemini_web_images\
python gemweb.py gen "<detailed prompt>" --direct -a 16:9 -o out\
python gemweb.py gen "make it night" -i carrot.png -o out\
python gemweb.py gen "a paper boat in the rain" --gif
python gemweb.py gen "a red kite" "a green pear" -n 4           # 8 jobs, 4 at a time
python gemweb.py sizes                                          # native sizes per aspect
python gemweb.py gen "..." --account you@gmail.com              # one run on another account
python gemweb.py mcp                                            # MCP server on stdio
python gemweb.py --help                                         # everything else
```

The website renders one fixed size per aspect (about 4.2 MP, for example 2720x1530 at 16:9).
It cannot make 4K; gemweb refuses `-s 4k` instead of upscaling.

### MCP

Add it to your MCP client as a stdio server, for example:

```json
{"command": "python", "args": ["C:/path/to/gemweb.py", "mcp"]}
```

Give `generate_image` an absolute `output` folder; a relative one lands under the server's working
directory. The MCP tool sends prompts word for word by default (`direct: true`), while the command
line needs `--direct` for that.

## Where things are kept

- Cookies, settings, logs and the delete list: `%USERPROFILE%\.gemini_webapi_private`
  (`GEMWEB_PRIVATE` moves it). Nothing is written to `%TEMP%`.
- No cookie value is ever printed or logged. The run log (`logs\gemweb.jsonl` in that folder)
  records each job's time, tries, the first 120 characters of the prompt, the saved file paths and
  any error text; the extension's log holds cookie names, counts and a short one-way fingerprint
  of the session. Delete the logs whenever you like.
- Addresses are masked on screen and in logs (`pa***x@example.com`). The extension's account menu
  shows them in full, and the private folder keeps them in plain text: `settings.json` (the pin),
  `accounts.json` (the last account list) and `pin_ok` (the last passed account check).

## Settings

| Variable | Default | What it does |
| --- | --- | --- |
| `GEMWEB_LIBRARY` | `gemini_webapi` next to `gemweb.py` | where the Gemini-API library is |
| `GEMWEB_PRIVATE` | `%USERPROFILE%\.gemini_webapi_private` | where cookies, settings and logs are kept |

Set them as user environment variables (`setx GEMWEB_PRIVATE "D:\gemweb-private"`, or System
Properties > Environment Variables), not only in one shell or one MCP config, then quit Chrome
completely and start it again: the extension's helper is started by Chrome and sees Chrome's
environment. After changing either one, run `python gemweb.py chrome-setup` again.

## Tests

The suites use fake clients and a temporary private folder, so they need no network and never
touch your real sign-in. Run them with the library's venv Python. The extension tests
(`test_popup.js` and part of `test_feed.py`) also need Node.js on PATH.

```powershell
cd tests
..\gemini_webapi\.venv\Scripts\python -I test_accounts.py
node test_popup.js
```

`test_*.py` are pass/fail suites; `inv_*.py` check broader invariants and print a summary
(a few known counterexamples are documented in their output). `mcp_live.py` is the only live
check: it generates real images on your account.

## License

No license has been chosen for gemweb yet.

`gemini_webapi/` is a modified copy of [Gemini-API](https://github.com/HanaokaYuzu/Gemini-API),
licensed under AGPL-3.0 (its `LICENSE` is in that folder). What was changed is listed in
`gemini_webapi/GEMWEB_CHANGES.md`.
