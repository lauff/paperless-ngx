# Hinweise für Claude

Dies ist ein Fork von paperless-ngx mit eigenen Zielen. **Vor jeder Änderung [FORK.md](FORK.md) lesen.**

Kurzfassung:

- Ziel: Dokumente in der bestehenden Ordnerstruktur indizieren statt importieren.
- paperless darf Originaldateien nie verschieben, umbenennen oder löschen. Archiv, Thumbnails und Index liegen getrennt.
- REST-API kompatibel halten (mobile Apps, paperless-ai, paperless-gpt).
- Änderungen am Upstream-Code minimal halten; neue Logik möglichst kapseln.
- Kommunikation und Fork-Dokumentation auf Deutsch.

Die allgemeinen Regeln in [AGENTS.md](../AGENTS.md) gelten weiter. PRs gehen nur an diesen Fork (`lauff/paperless-ngx`), nie an das Upstream-Projekt.
