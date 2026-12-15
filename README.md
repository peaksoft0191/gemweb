# gemweb

Generate and edit images on the Gemini website from a Windows command line or a local MCP client. Version 1.6.3 supports an on-demand, headless Brave worker and an optional browser tab mode.

This is an unofficial project. Requests use your own Google account and its image allowance. Use the program within the service's terms and respect verification and usage limits.

## Setup

### 1. Install dependencies

Use Windows with Brave, Python 3.13, uv and Node.js 20 or newer. Run the following in PowerShell from the repository root. The Python dependencies and Playwright Core are pinned. The worker uses the installed Brave browser.

```powershell
uv venv --python 3.13 gemini_webapi/.venv
uv pip install --python gemini_webapi/.venv/Scripts/python.exe --require-hashes -r gemini_webapi/requirements.lock
& 'gemini_webapi/.venv/Scripts/python.exe' -I -c "import pathlib,sysconfig; pathlib.Path(sysconfig.get_paths()['purelib'],'gemini_webapi.pth').write_text(str(pathlib.Path('gemini_webapi/src').resolve()),encoding='utf-8')"
npm.cmd ci --prefix headless --ignore-scripts --no-audit --no-fund
```

If you move the checkout, repeat setup to update the local paths.

### 2. Select your account

The account pin tells gemweb which Google account to verify before sending a request.

1. Run `python gemweb.py chrome-setup` to register the local extension helper for the current Windows user.
2. In the Brave profile that you use for Gemini, open `brave://extensions`, enable Developer mode and load the unpacked `chrome/extension` directory.
3. Open **gemweb sign-in feed**. The extension can read Google session cookies and shares them with the local helper on this computer. Use **Send now** and choose the intended account from the menu. You can also run `python gemweb.py set-account you@example.com` with your own address to pin the account.

The helper writes a launcher and native messaging registration file on the local computer. Run `python gemweb.py chrome-setup --remove` to unregister the helper.

### 3. Enable headless mode

Run `python gemweb.py headless-setup`. Sign in to the pinned account in the dedicated Brave window. Close that window once the Gemini prompt box appears. Verification saves headless mode as the default. This browser keeps its own session. Regular Brave and the extension can stay closed during headless generation.

```powershell
python gemweb.py status
python gemweb.py doctor --via headless
```

The status command checks the selected route locally. The doctor command opens Gemini to check the account and editor without generating an image. A stopped worker starts on demand and exits after 30 idle minutes. To stop it manually, run `python gemweb.py headless-stop`. To restore extension-based tab mode, run `python gemweb.py headless-off`.

## Usage

```powershell
python gemweb.py gen "A paper boat on a pond at sunrise" -a 16:9 -o output
python gemweb.py gen "Edit the supplied image to show light rain. Keep the composition." "Edit the supplied image to show snowfall. Keep the composition." -i scene.png -o output
python gemweb.py gen --items items.json -o output
python gemweb.py sizes
python gemweb.py gen --help
```

Each output goes into the selected folder. For per-prompt references, use a JSON list such as the following. Replace the example filenames with paths to your own files in the order each prompt describes.

```json
[
  {"prompt": "Edit the first supplied image using the lighting of the second supplied image.", "refs": ["scene.png", "lighting.png"], "aspect": "16:9"},
  {"prompt": "Edit the first supplied image using the colors of the second supplied image.", "refs": ["scene.png", "palette.png"], "aspect": "16:9"}
]
```

Submit independent prompts in a single call. The planner groups compatible aspect ratios, deduplicates shared references and caps each message at ten prompts and ten distinct files. Use `-p` to select one to four parallel groups. A saved output can be edited with `--edit`. The headless route does not support `--gif` or `--verify`.

Use `python gemweb.py mcp` to start the stdio MCP server. A client can submit a batch through `generate_image` and collect a background job through `check_job`.

## Recovery and local data

- If delivery is uncertain, check the output folder and existing job before sending again. A completed image can have a separate download failure.
- Original downloads are preferred. If an original is unavailable, gemweb can save the local display copy and report the fallback. A revoked temporary link can be recovered while the loaded image remains available.
- A rate limit on a known static page asset is recorded separately. Service pauses still stop new requests. Check the local timer with `python gemweb.py status`. Complete any required Google check yourself in the dedicated setup window.
- Keep the private settings directory, the dedicated browser profile, output files and logs outside version control. Logs can contain prompts and file paths. The defaults are `%USERPROFILE%\.gemini_webapi_private` and `%LOCALAPPDATA%\Gemweb\Headless`. The `GEMWEB_PRIVATE` and `GEMWEB_LIBRARY` variables override the settings and library locations.

## Offline checks

These checks use simulated accounts and local fixtures.

```powershell
& 'gemini_webapi/.venv/Scripts/python.exe' -I tests/test_accounts.py
& 'gemini_webapi/.venv/Scripts/python.exe' -I tests/test_feed.py
node tests/test_popup.js
```

## License

No license has been chosen for gemweb yet.

The bundled [Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) library has its own [AGPL-3.0 license](gemini_webapi/LICENSE) and [change notice](gemini_webapi/GEMWEB_CHANGES.md).
