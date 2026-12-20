# Notes for Claude

This is a fork of paperless-ngx with its own goals. **Read [FORK.md](FORK.md) before every change.**

Summary:

- Goal: index documents in the existing folder structure instead of importing them.
- paperless must never move, rename or delete original files. Archive, thumbnails and index are stored separately.
- Keep the REST API compatible (mobile apps, paperless-ai, paperless-gpt).
- Keep changes to upstream code minimal; encapsulate new logic where possible.
- Language: all development artifacts (code, comments, docs, issues, commits, PRs) are in **English**. Only the UI is German (English i18n source strings plus a German translation). Chat with the owner is in German.

The general rules in [AGENTS.md](../AGENTS.md) still apply. PRs go only to this fork (`lauff/paperless-ngx`), never to the upstream project.
