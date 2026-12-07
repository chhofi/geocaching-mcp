# Geocaching MCP

Ein MCP-Server, mit dem Claude (oder ein anderer MCP-Client) auf deinen geocaching.com-Account zugreifen kann. Damit kannst du Caches suchen, Favoritenpunkte und Logs lesen, Bookmarklisten verwalten, Caches entlang einer Route finden und Log-Entwürfe anlegen.

> ⚠️ **Inoffiziell.** Der Server nutzt die internen, undokumentierten Schnittstellen der Webseite mit deiner eigenen Login-Session. Groundspeak kann sie jederzeit ändern. Nutzung auf eigenes Risiko. Die Nutzungsbedingungen von geocaching.com beachten.

## Was er kann

| Bereich | Tools |
|---|---|
| Suchen | `search_caches` (bis 1000 Treffer, viele Filter), `caches_entlang_route`, `ort_suchen`, `events_in_der_naehe` |
| Cache-Infos | `cache_details` (inkl. Favoriten-Quote), `cache_preview`, `caches_bulk`, `cache_logs`, `log_bilder`, `cache_trackables`, `cache_in_listen` |
| Listen | `meine_listen`, `liste_caches`, `liste_gpx`, `ignore_liste` |
| Eigener Account | `benutzer_profil`, `statistik`, `souvenirs`, `meine_logs`, `meine_caches`, `meine_entwuerfe`, `mein_inventar`, `pocket_queries`, `freunde`, `zuletzt_angesehen` |
| Trackables | `trackable_details`, `trackable_reise` |
| Sonstiges | `geotours`, `anmelden` |
| **Schreiben** | `liste_erstellen`, `liste_bearbeiten`, `liste_loeschen`, `liste_caches_hinzufuegen`, `liste_caches_entfernen`, `log_entwurf_erstellen`, `log_entwurf_bearbeiten`, `cache_loggen`, `trackable_loggen` |

Schreibende Tools arbeiten **zweistufig**: Der erste Aufruf zeigt nur eine Vorschau und einen Bestätigungscode. Erst ein zweiter Aufruf mit genau diesem Code führt die Aktion aus.

## Installation

Du brauchst Python 3.10 oder neuer.

```bash
git clone https://github.com/chhofi/geocaching-mcp.git
cd geocaching-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

## Einmal anmelden

```bash
python geocaching_mcp.py login
```

Es öffnet sich ein Browserfenster. Melde dich dort ganz normal bei geocaching.com an, danach schließt sich das Fenster von selbst.

- Dein Passwort wird **nicht** gespeichert.
- Gespeichert werden nur die Session-Cookies, und zwar in `~/.geocaching-mcp/session.json` (nur für dich lesbar).
- Läuft die Session ab, öffnet sich das Login-Fenster beim nächsten Aufruf automatisch.

## In Claude eintragen

**Claude Code:**

```bash
claude mcp add geocaching -- /voller/pfad/zu/geocaching-mcp/.venv/bin/python /voller/pfad/zu/geocaching-mcp/geocaching_mcp.py
```

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "geocaching": {
      "command": "/voller/pfad/zu/geocaching-mcp/.venv/bin/python",
      "args": ["/voller/pfad/zu/geocaching-mcp/geocaching_mcp.py"]
    }
  }
}
```

Danach Claude neu starten. Dann kannst du einfach fragen, zum Beispiel:

- „Zeig mir die Caches mit den meisten Favoriten im Umkreis von 10 km um Tübingen, die ich noch nicht gefunden habe.“
- „Welche spannenden Caches liegen auf dem Weg von Stuttgart nach Ulm?“
- „Lege eine Liste ‚Sommerurlaub‘ an und pack diese fünf Caches rein.“

## Einstellungen (optional)

| Umgebungsvariable | Bedeutung | Standard |
|---|---|---|
| `GC_MCP_DIR` | Ordner für Session und Browserprofil | `~/.geocaching-mcp` |
| `GC_GPX_DIR` | Wohin GPX-Dateien gespeichert werden | `~/Downloads` |
| `GC_COOKIE` | Session-Cookie direkt vorgeben statt Login-Fenster | – |

## Gut zu wissen

- Der Server ist bewusst gedrosselt (höchstens 1 Anfrage pro Sekunde).
- geocaching.com begrenzt, wie viele Listings man in kurzer Zeit laden kann. Ist das Kontingent erschöpft, sagt das Tool Bescheid. Dann einfach später nochmal.
- Basic-Mitglieder sehen weniger Daten als Premium-Mitglieder.

## Lizenz

MIT, siehe [LICENSE](LICENSE).
