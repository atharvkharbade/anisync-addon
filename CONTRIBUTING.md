# Contributing to AniSync

Thanks for wanting to help! AniSync is a small project run in spare time, so these rules keep reviews quick and the addon reliable for everyone who uses it.

## Before you start

- **Open an issue first for anything bigger than a small fix.** Describe the problem or idea and how you plan to solve it. This avoids work on something that won't be merged.
- **Keep pull requests small and focused.** One fix or feature per PR. Don't mix in unrelated refactors, formatting changes, or renames.
- **Check existing issues and PRs** so you don't duplicate someone else's work.

## Running it locally

1. Copy `.env.example` to `.env` and fill in at least `SECRET_KEY`, `FLASK_RUN_HOST=localhost:5000`, and `MONGO_URI`. Tracker keys are only needed for the trackers you work on.
2. Start MongoDB (for example `docker run -d -p 27017:27017 mongo:7`), install the dependencies with `uv pip install -r pyproject.toml`, and run `python run.py`. Or use the Docker Compose setup from the [README](README.md#-self-hosting).
3. Open `http://localhost:5000/configure`, set it up, and install the manifest in Stremio or Nuvio to try your change.

## Test what you submit

- **You must test your change yourself, in a real app.** Install your local build in Stremio and/or Nuvio and check the feature works, plus the parts around it that it could break. Say in the PR what you tested and how (app, platform, tracker, steps). Screenshots or a short recording help a lot.
- **Run the tests** from the repo root: `pip install mongomock`, then `python -m unittest discover -s tests -t .`. They need a MongoDB running on `localhost` (or set `TEST_MONGO_URI`) and take about three minutes. They never read your `.env`: they use their own `anisync_test` database and made-up keys, and can't reach the internet. The config page's row editor has its own test: `node --test tests/config_page/row_editor.test.cjs`.
- **Add a test for your change** when you can. It should fail without your fix and pass with it. Tests are grouped by area (`tests/sync`, `tests/catalogs` and so on): add yours to the file for that feature, and keep `import tests` as the first import.
- **Run the linter** before opening a PR: `ruff check app`.
- **Don't just vibe-code.** Using AI tools is fine, but you are responsible for every line you submit. Read it, understand it, and be ready to explain it. PRs that look like untested, unreviewed AI output (code that doesn't run, invented APIs, unrelated rewrites, generic descriptions) will be closed without a detailed review.

## Rules

- **Never commit secrets.** No API keys, tokens, passwords, `.env` files, or real user data, not even in tests or screenshots. If you commit one by accident, tell us so the key can be revoked.
- **Respect the APIs we depend on.** Trackers and metadata services have rate limits, for example Simkl limits requests per user per day. Cache results, batch requests, and never add code that polls or retries in tight loops.
- **No scraping of sites that don't allow it.** Use official APIs or sources that permit automated access.
- **Don't break existing installs.** Manifest URLs, catalog IDs, and saved settings are used by thousands of installed addons. Changes must keep working for people who installed an older version.
- **Users' tracker data is sensitive.** Never log tokens or passwords, and never write to a user's tracker unless they asked for it.
- **Match the existing style.** Follow how the surrounding code is written. Keep user-facing text short and plain.

## Pull requests

- Write a clear title and description: what changed, why, and how you tested it.
- Link the issue it fixes (`Fixes #123`).
- Be ready for review comments; PRs with no response for a few weeks may be closed.

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE) that covers this project.
