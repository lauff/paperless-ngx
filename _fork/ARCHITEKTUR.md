# Architektur: Index-only-Fork mit OneDrive über Microsoft Graph

Stand: 2026-12-18, Diskussionsgrundlage (noch nichts gebaut).

## Rahmen

- Die Dokumente liegen in **mehreren OneDrive-Accounts** (privat und Business) und in **SharePoint-Bibliotheken**, insgesamt ca. **1 TB**. Sie werden dort weiter manuell verwaltet.
- paperless-ngx (dieser Fork) läuft als **Docker auf einem vServer**. Der vServer ist beliebig skalierbar.
- **Keine lokale Kopie der Originale** auf dem vServer: Der Fork liest die Dokumente direkt online über die **Microsoft Graph API** (Entscheidung Markus, 2026-12-18).
- Indiziert werden nur **Dokumente**, keine Fotos (Fotografien) und keine Videos.
- Uploads (App, Scan, API) sollen **zurück in OneDrive** gehen. Wohin genau, steuern paperless-Regeln (Speicherpfad).

Grundsätzlich gilt: Für OCR muss der Server die Datei lesen. Volltext, Thumbnails und ggf. Archiv-PDFs liegen deshalb immer auf dem Server, unabhängig davon, wie die Originale gelesen werden.

## Verglichene Optionen

| Option | Bewertung |
|---|---|
| Mount/Syncthing vom lokalen Rechner | Entfällt, die Quelle ist OneDrive. |
| Einseitiger Sync OneDrive → vServer (z. B. abraunegg/onedrive) | Einfachste Lösung, Fork bleibt klein. **Verworfen**, weil keine lokale Kopie gewünscht ist. Bleibt Rückfalloption. |
| `rclone mount` mit VFS-Cache | Verworfen: Änderungen nur per Polling, Cache ist faktisch doch eine Kopie. |
| **Graph API direkt im Fork** | **Gewählt.** Keine Kopie, Änderungen über Delta-Abfrage, stabile Item-IDs. Dafür mehr Code im Fork. |

## Zielbild

```
OneDrive / SharePoint (Account 1..n)
   ▲   │  Delta-Abfrage + Webhook (Änderungen)
   │   │  Download on demand (OCR, Original-Download)
   │   ▼
   │  paperless (Fork)
   │    ├─ Graph-Quelle: Accounts, Tokens, Delta-Sync, Fetch, Upload
   │    └─ DB, Index, Thumbnails, Archiv (nur Scans) in eigenen Volumes
   │
   └── Upload (Outbox) nach Klassifizierung und Freigabe
```

### 1. Anbindung und Accounts

- Eine App-Registrierung in Entra ID für „Konten in beliebigen Organisationen und persönliche Microsoft-Konten“, damit private und Business-Accounts über dieselbe App laufen.
- Delegierte Berechtigungen `Files.Read.All` und `Sites.Read.All` (für SharePoint-Bibliotheken), für Uploads die `ReadWrite`-Varianten, plus `offline_access`.
- SharePoint-Bibliotheken sind eigene Laufwerke (Drives) und werden wie ein OneDrive behandelt: eigene Delta-Abfrage, eigener Webhook. Welche Bibliotheken indiziert werden, wird pro Account ausgewählt. Pro Account ein Refresh-Token, verschlüsselt in der DB.
- Business-Tenants: Markus kann die App dort selbst freigeben (Admin-Zustimmung).

### 2. Änderungen erkennen

- Pro Laufwerk eine **Delta-Abfrage**: Erstlauf liefert alles, danach nur Änderungen (neu, geändert, verschoben, umbenannt, gelöscht).
- Dokumente werden über **Drive-ID + Item-ID** identifiziert. Die ID bleibt beim Verschieben und Umbenennen gleich, es ist also kein Abgleich per Prüfsumme nötig. Inhaltsänderungen erkennt man am `cTag`.
- **Webhooks** (Change Notifications) stoßen die Delta-Abfrage sofort an. Abos laufen nach höchstens ca. 30 Tagen ab und müssen erneuert werden ([Graph-Doku](https://learn.microsoft.com/graph/api/resources/subscription)); Polling alle paar Minuten als Fallback.
- Filter vor dem Download: Fotos und Videos werden über **ausgeschlossene Pfade** ausgenommen. Scans gibt es auch als JPG/PNG, deshalb werden Bilder in eingeschlossenen Ordnern normal indiziert. Liegt dort doch einmal ein Foto, wird es ignoriert; optional erkennt eine Heuristik solche Fotos automatisch (Kamera-EXIF-Daten, kein erkennbarer Text nach OCR) und überspringt sie.

### 3. Indizieren

- Neue oder geänderte Dokumente werden in ein **temporäres Verzeichnis** geladen, durch die normale Consumer-Pipeline (OCR, Thumbnail, Klassifizierung) geschickt und danach gelöscht.
- Archiv-PDFs nur für Scans ohne Textebene (OCR-Modus `skip_noarchive`).
- Erstindizierung: 1 TB wird einmal übertragen (nicht gespeichert). Graph drosselt bei vielen Anfragen (HTTP 429), daher Warteschlange mit Retry und begrenzter Parallelität.

### 4. Original-Download über die REST-API

- `/api/documents/<id>/download/` und `/preview/` bleiben gleich. Der Fork holt das Original bei Bedarf über Graph und **streamt** es durch (Proxy). Eine Weiterleitung auf die vorab signierte Graph-Download-URL wäre schneller, ist aber mit Apps und KI-Tools riskanter.
- Thumbnails und Archiv-PDFs kommen weiter lokal vom Server.

### 5. Uploads zurück nach OneDrive

- Ein Upload durchläuft wie upstream die Klassifizierung (Zuordnung, Workflows, KI-Tools).
- Der **Speicherpfad** bestimmt das Ziel, mit Account als erstem Pfadteil, z. B. `business/Rechnungen/{{ correspondent }}/{{ created_year }}`.
- Die Datei bleibt in einer lokalen **Outbox**, bis das Dokument freigegeben ist (Posteingangs-Tag entfernt). Dann Upload über Graph mit Konfliktverhalten „umbenennen“ (nie überschreiben); danach wird das Dokument auf die neue Item-ID umgestellt und die Outbox-Datei gelöscht.
- **Ausnahme zur Grundregel (bestätigt von Markus, 2026-12-18):** paperless legt hier einmalig eine **neue** Datei an, nach Freigabe und im Ordner aus dem Speicherpfad. Danach gilt sie als vom Nutzer verwaltet und wird nie verschoben, umbenannt oder gelöscht.

## Quellen als Plugins

OneDrive ist die erste, aber nicht die einzige denkbare Quelle (Zustimmung Markus, 2026-12-18). Der Fork trennt deshalb von Anfang an zwischen einem **zentralen Kern** und **Quellen-Adaptern**.

**Kern (einmal im Fork):** Anbindung an den Consumer, Original-Proxy für die REST-API, Outbox und Upload-Freigabe, Sperren der Bearbeitungsfunktionen, Verwaltung von Konten und Sync-Ständen.

**Schnittstelle „Quelle“ (pro Adapter):**

- `changes(cursor)`: Änderungen seit dem letzten Stand (neu, geändert, verschoben, gelöscht), jeweils mit stabiler ID und neuem Cursor.
- `fetch(item)`: Datei temporär bereitstellen (für OCR und Download).
- `upload(ziel, datei)`: optional, für Uploads aus paperless.
- `capabilities`: Push-Benachrichtigung oder nur Polling, stabile IDs ja/nein, Upload ja/nein.

**Registrierung:** wie bei upstream-Parsern per Signal bzw. als eigene Django-App (vgl. Consume-Plugins in `src/documents/plugins/base.py`). So bleibt der Abstand zum Upstream klein.

**Mögliche Adapter:**

| Quelle | Änderungen | Stabile IDs |
|---|---|---|
| OneDrive/SharePoint (Graph) | Delta + Webhook | ja |
| Google Drive | Changes-API + Push | ja |
| Dropbox | Cursor + Longpoll | ja |
| Lokaler Ordner, SMB, NFS | inotify / Polling | nein (Prüfsumme) |
| WebDAV/Nextcloud, S3 | Polling über ETag | nein (Prüfsumme) |

**Erster Schritt:** Schnittstelle plus zwei Adapter, OneDrive/SharePoint und lokaler Ordner. Der lokale Adapter dient zum Testen und zeigt, dass die Schnittstelle nicht auf Graph zugeschnitten ist.

## Eingriff in den Fork

- Gekapselte Django-Apps: ein Kern (z. B. `sources`) und je Quelle ein Adapter (z. B. `sources_onedrive` mit OAuth, Delta-Sync als Celery-Task, Webhook-Endpunkt, Fetch, Upload).
- Upstream greift an ca. 15 Stellen (Dateien) über `source_path` direkt auf das Original zu (Consumer, Download-View, Bulk-Edit, Sanity-Checker, Export, Workflows …). Diese Zugriffe sollen über **eine** Hilfsfunktion laufen, die bei Graph-Dokumenten eine temporäre Kopie liefert.
- Funktionen, die das Original verändern (Seiten drehen/löschen, Zusammenführen/Teilen), werden für OneDrive-Dokumente gesperrt oder erzeugen nur neue Dokumente.
- Automatisches Umbenennen/Verschieben (`FILENAME_FORMAT`, Speicherpfade für bestehende Dokumente) ist abgeschaltet.

## Vor- und Nachteile gegenüber der Sync-Variante

- **Plus:** keine Kopie der Originale auf dem Server, kein zusätzlicher Speicher, stabile IDs bei Verschieben/Umbenennen, Uploads ohne extra Sync-Client.
- **Minus:** deutlich mehr Fork-Code und Wartung, Original-Download langsamer (Umweg über Microsoft), Abhängigkeit von Graph-Limits und Token-Erneuerung, Webhook braucht einen öffentlich erreichbaren HTTPS-Endpunkt.

## Offene Punkte

- Keine. Nächster Schritt: Umsetzungsplan für Kern, Schnittstelle und die ersten zwei Adapter.
