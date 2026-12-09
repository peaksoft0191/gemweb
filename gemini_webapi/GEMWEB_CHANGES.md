# Changes made for gemweb

This folder is a modified copy of [Gemini-API](https://github.com/HanaokaYuzu/Gemini-API) by
UZQueen (AGPL-3.0, see `LICENSE`), taken at upstream commit `f14269a` (v2.1.1 plus 8 commits).
The changes below were made between 30 November and 9 December 2026.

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
