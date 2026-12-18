# Architektur: Index-only-Fork mit OneDrive als Quelle

Stand: 2026-12-18, Diskussionsgrundlage (noch nichts gebaut).

## Rahmen

- Die Dokumente liegen in **mehreren OneDrive-Accounts** (privat und Business), insgesamt ca. **1 TB**. Sie werden dort weiter manuell verwaltet.
- paperless-ngx (dieser Fork) läuft als **Docker auf einem vServer**. Der vServer ist beliebig skalierbar.
- Eine **verschlüsselte Kopie** der Dateien auf dem vServer ist in Ordnung.
- Indiziert werden nur **Dokumente**, keine Fotos (Fotografien) und keine Videos.
- Uploads (App, Scan, API) sollen **zurück in OneDrive** gehen. Wohin genau, sollen bestenfalls paperless-Regeln/Tags steuern.

Grundsätzlich gilt: Für OCR muss der Server die Datei lesen. Volltext, Thumbnails und ggf. Archiv-PDFs liegen deshalb immer auf dem Server, unabhängig davon, wie die Originale dorthin kommen.

## Verglichene Optionen

| Option | Bewertung |
|---|---|
| Mount vom lokalen Rechner über VPN (SMB/NFS/SSHFS) | Entfällt, die Quelle ist OneDrive und nicht ein lokaler Rechner. |
| Syncthing vom lokalen Rechner | Entfällt aus demselben Grund. |
| `rclone mount` auf OneDrive ohne lokale Kopie | Verworfen: Für die erste OCR-Runde muss ohnehin alles geladen werden; Änderungen nur per Polling erkennbar; langsam bei 1 TB. |
| Lokaler Agent (OCR lokal, nur Metadaten hochladen) | Verworfen: neue Komponente, Original-Download der API bräuchte einen Proxy, hoher Aufwand. |
| Storage-Abstraktion im Fork (Graph/WebDAV/S3) | Verworfen: große Abweichung vom Upstream. |
| **Einseitiger Sync OneDrive → vServer** | **Gewählt.** Einfach, Server immer verfügbar, Änderungserkennung lokal, Fork bleibt klein. |

## Zielbild

```
OneDrive (Account 1..n)
   │  Download-only-Sync (ein Container pro Account)
   ▼
/srv/onedrive/<account>/...   ── read-only gemountet ──►  paperless (Fork)
                                                             │
                                              DB, Index, Thumbnails, Archiv
                                              in eigenen Volumes (getrennt)
Uploads (App/Scan/API)
   │  Klassifizierung (Regeln, Tags, Speicherpfad)
   ▼
outbox/<account>/<zielpfad>  ── Upload in OneDrive ──► kommt per Download-Sync
                                                       zurück und wird indiziert
```

### 1. Einlesen

- Sync-Client [abraunegg/onedrive](https://github.com/abraunegg/onedrive) im Download-only-Modus, ein Container pro Account (Mehrfach-Accounts laut [Doku](https://github.com/abraunegg/onedrive/blob/master/docs/advanced-usage.md) mit getrennter Konfiguration). Änderungen kommen fast in Echtzeit über WebSocket/Webhook.
- Filter direkt im Sync-Client (Dateitypen, ausgeschlossene Ordner), damit Fotos und Videos gar nicht erst auf den Server kommen.
- paperless sieht `/srv/onedrive` nur **read-only**. Damit ist technisch ausgeschlossen, dass paperless Originale verändert.
- Plattenverschlüsselung auf dem vServer (z. B. LUKS-Volume).

### 2. Indizieren (Fork)

- Dokumente werden mit ihrem Pfad unter `/srv/onedrive/<account>/` referenziert, nicht kopiert.
- Dateiwächter (inotify, Polling als Fallback) erkennt neue, geänderte, verschobene und gelöschte Dateien; Zuordnung bei Verschieben/Umbenennen über die Prüfsumme.
- Auto-Umbenennen/-Verschieben ist für indizierte Dokumente abgeschaltet.
- Archiv-PDFs nur für Scans ohne Textebene (OCR-Modus `skip_noarchive`), um Platz zu sparen.

### 3. Uploads zurück nach OneDrive

- Ein Upload durchläuft wie upstream die Klassifizierung (Zuordnungsregeln, Workflows, Tags).
- Der **Speicherpfad** bestimmt das Ziel, mit Account als erstem Pfadteil, z. B. `privat/Versicherungen/{{ correspondent }}/{{ title }}`. Ohne Treffer geht die Datei in einen Standard-Eingangsordner.
- Der Fork legt die Datei in `outbox/<account>/<zielpfad>` ab, lädt sie nach OneDrive hoch (Graph-API oder rclone) und entfernt sie danach aus der Outbox. Bestehende Dateien werden nie überschrieben; bei Namenskonflikt wird ein Suffix angehängt.
- Kommt die Datei über den Download-Sync zurück, wird sie per Prüfsumme dem bereits angelegten Dokument zugeordnet (keine Dublette).
- **Ausnahme zur Grundregel:** paperless legt hier einmalig eine **neue** Datei an. Danach gilt sie als vom Nutzer verwaltet und wird nie wieder verschoben, umbenannt oder gelöscht.

## Aufwand und Risiken

- **Erstindizierung:** 1 TB OCR dauert je nach CPU lange; mehr Worker bzw. temporär größerer vServer, ordnerweise starten.
- **Speicher:** ca. 1 TB Kopie plus Archiv/Thumbnails (durch `skip_noarchive` deutlich unter 1 TB).
- **Business-Accounts:** Der Sync-Client braucht Zugriff auf den Tenant; je nach Richtlinie muss ein Admin die App freigeben.
- **Eingriff in den Fork:** Index-only-Consumer, Dateiwächter, Outbox-Upload. Sync-Client und Verschlüsselung sind reines Deployment.

## Offene Punkte

- Ist die Ausnahme für Uploads (einmaliges Anlegen neuer Dateien in OneDrive) so in Ordnung?
- Werden Scans auch als JPG/PNG abgelegt? Dann reicht ein Filter nach Dateityp nicht, und es braucht ausgeschlossene Ordner (z. B. Kamera-Uploads).
- Business-Accounts: Ist eine App-Freigabe im Tenant möglich?
