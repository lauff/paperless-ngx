# Fork: Index-only paperless-ngx

Dieser Fork (`lauff/paperless-ngx`) passt paperless-ngx so an, dass Dokumente **in einer bestehenden, manuell gepflegten Ordnerstruktur indiziert** werden, statt sie zu importieren und in paperless-eigene Ablagen zu verschieben.

## Ziel

paperless-ngx mit allen Kernfunktionen (OCR, Volltextsuche, Tags, Korrespondenten, Dokumenttypen, Web-UI) und seinem Ökosystem (mobile Apps, KI-Tools) nutzen, während die Originaldateien dort bleiben, wo der Besitzer sie selbst ablegt.

## Anforderungen

1. **Dateien bleiben unangetastet.** Originale bleiben unverändert auf Festplatte bzw. Netzwerk-Share und werden weiter manuell verwaltet. paperless verschiebt, benennt oder löscht **nichts** in der Nutzerstruktur.
2. **Abgeleitete Daten liegen getrennt.** OCR-Archiv-PDFs, Vorschaubilder (Thumbnails) und der Suchindex liegen außerhalb der Nutzerstruktur.
3. **REST-API bleibt kompatibel**, damit mobile Clients und KI-Tools (z. B. paperless-ai, paperless-gpt) weiter funktionieren.
4. **Upstream-Änderungen minimal halten**, damit Updates von paperless-ngx leicht nachgezogen werden können. Neue Logik möglichst in eigene Module/Einstellungen kapseln statt bestehenden Code umzuschreiben.
5. **Lizenz:** GPL-3.0 bleibt.

## Wie upstream mit Dateien umgeht (Analyse)

- Der Consumer holt Dateien aus `consume/`, kopiert/verschiebt sie nach `media/originals/` und erzeugt Archiv-PDF und Thumbnails.
- Die Datenbank speichert den Dateipfad **relativ zu `MEDIA_ROOT`**.
- Bei Metadatenänderungen (Korrespondent, Titel, Speicherpfad …) wird die Datei automatisch umbenannt bzw. verschoben (`FILENAME_FORMAT`, Speicherpfade).
- Der Sanity-Checker vergleicht Prüfsummen und meldet fehlende oder veränderte Dateien.

## Architektur

Zielbild, verglichene Optionen und offene Punkte: [ARCHITEKTUR.md](ARCHITEKTUR.md).

## Nötige Umbauten

- **Consumer nur lesend:** Dateien mit absolutem Pfad in der Nutzerstruktur referenzieren, nicht kopieren/verschieben; Quelle niemals löschen.
- **Auto-Umbenennen/-Verschieben abschalten** für indizierte Dokumente.
- **Dateiwächter:** externe Verschiebungen, Umbenennungen, Änderungen und Löschungen erkennen und den Index nachführen (Pfad aktualisieren, neu verarbeiten, als fehlend markieren).
- **Archiv und Thumbnails** in eigenem Verzeichnis außerhalb der Nutzerstruktur.
- **Sanity-Checker** an extern verwaltete Dateien anpassen (Änderungen sind erwartbar, kein Fehler).
- **Regelmäßig Upstream mergen** (`paperless-ngx/paperless-ngx`, Branch `dev`).

## Verworfene Alternativen

- **Struktur von paperless nachbauen lassen** (Speicherpfade / `FILENAME_FORMAT`): verworfen, weil die Dateien weiterhin manuell verwaltet werden sollen.
- **Reine Such-Indexer** (sist2, fscrawler, Recoll): verworfen, da keine mobilen Apps, keine KI-Tools und kein paperless-Ökosystem.

## Offene Ideen

- Geplante Aufgaben (noch **nicht** eingerichtet): monatlicher Upstream-Check, wöchentlicher Ökosystem-Check (paperless-ai, paperless-gpt, mobile Clients).
