# Security Policy

AniSync stores sign-ins for people's anime trackers and Stremio/Nuvio accounts, so security reports are taken seriously.

AniSync encrypts saved tracker tokens and API keys with `SECRET_KEY` and stores browser session IDs as hashes. See the [key and recovery guide](README.md#keep-secret_key-safe) before changing images or recovering a lost key.

## Reporting a vulnerability

**Please don't open a public issue for security problems.**

Report it privately through GitHub's **[private vulnerability reporting](../../security/advisories/new)** (Security tab → "Report a vulnerability"). Include:

- what the problem is and what an attacker could do with it,
- steps to reproduce it,
- the affected version or URL, if you know it.

You'll get a reply as soon as possible, usually within a few days. Please give us reasonable time to fix it before sharing details publicly.

## Scope

In scope: the AniSync code in this repository and the hosted instance at anisync.moe.

Out of scope: third-party services AniSync talks to (MyAnimeList, AniList, Simkl, Kitsu, Stremio, Nuvio and others). Report problems with those to the service itself.

Please don't access other people's data, run denial-of-service tests, or test against accounts you don't own.
