# Changes made for gemweb

This folder is a modified copy of [Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) by
UZQueen (AGPL-3.0, see `LICENSE`), taken at upstream commit `f14269a` (v2.1.1 plus 8 commits).
The changes below were made between 30 November and 10 December 2026.

From two upstream pull requests, by their authors:

- Pull request 384, by Lưu Quang Vũ (30 November 2026): the client takes a full Cookie header
  and requires it (the separate `secure_1psid` / `secure_1psidts` arguments and the cookie-pair
  example are gone from `README.md` and `cli.py`). The same change fixes the sign-in guard, an
  init deadlock, the heartbeat, the session-cookie cache, the artifact suffix and COMPASS, and adds
  `tests/test_rpc_hardening.py` with updates to four other test files. Files: `README.md`, `cli.py`,
  `client.py`, `constants.py`, `utils/decorators.py`, `utils/get_access_token.py`,
  `utils/rotate_1psidts.py`, `tests/`.
- Pull request 385, by abcdlsj (2 December 2026): sends the web app's tool flag for the 4 Neon and
  4 Carbon models.

Made for gemweb (9 December 2026):

- Routes gemini.google.com requests to `/u/<n>/` for multi-account sign-ins
  (`GEMINI_ACCOUNT_INDEX`, or the client's `account_index` argument, which also sets that
  environment variable for the process) and adds `authuser=<n>` to image downloads, only for real
  Google subdomains.
- Adds the Images tool request fields (aspect and format) to `generate_content`.
- Keeps the raw generated-image entry, which holds the token for the full-size original download.
- Writes the cookie cache atomically.
- Adds `requirements.lock`, the hash-pinned dependency list gemweb installs from.
- `pyproject.toml`: a fixed version (`2.1.1.post8+gemweb`) instead of `setuptools_scm`, since this
  copy has no git history, and a package filter that includes the subpackages.
- This notice, and a pointer to it at the top of `README.md`.
- The `.github` and `.vscode` folders were left out.

Made for gemweb 2 (9 and 10 December 2026), so that the caller controls how many requests go out.
Files: `client.py`, `utils/decorators.py`, `utils/get_access_token.py`.

- New `GeminiClient` attributes, set before `init()`: `gen_retries`, `rpc_retries` and
  `page_retries` (the library's own retries), `heartbeat` (the activity call before a generation or
  upload), `usage_after_generate` (the usage read after a generation), `recovery_waits` and
  `recovery_max_polls` (the polling after a dropped stream). Their defaults keep the upstream
  behaviour.
- `temporary_recovery_polls` (default 2) caps that polling for temporary chats. This default
  differs from upstream, which polls until the recovery deadline.
- `init()` takes `setup` and `state`. `"full"` is the upstream sign-in; `"lean"` is one page load
  plus one batch of two status calls; `"none"` reuses a saved session without any request.
- New `export_state()`, `apply_state()` and `clone()`, to save a signed-in session (it holds the
  access token) and to open further connections on it.
- The user status and abuse status parsing moved into their own methods, so one batch can carry
  both.
- The account's address is read from the signed-in page (`account_address`).
- Generation calls accept an explicit `thinking_level`.
- `running()` in `utils/decorators.py` can take its retry count from a client attribute, and
  `get_access_token()` takes `max_retries`.

## December 2026

The client waits briefly after uploads before referencing the uploaded files in a message.
The wait is configurable with `GEMWEB_UPLOAD_WAIT` and capped at 30 seconds per message.
The custom model example in the library README uses a placeholder request ID.
