# KI-Zugriff über MCP

HAProxy Control stellt unter `https://<deine-domain>/mcp` einen MCP-Server bereit ([Model Context Protocol](https://modelcontextprotocol.io), Streamable HTTP). KI-Assistenten wie Claude können damit Server lesen sowie Regeln, Proxy Hosts und Zugriffsprofile bearbeiten.

## Einrichten

1. **Einstellungen → KI-Zugriff (MCP)** öffnen, einen Namen vergeben und **Token anlegen**.
   - Ohne **Darf Änderungen auch anwenden** kann die KI nur den Entwurf bearbeiten und eine Vorschau erzeugen. Aktiv schaltest du die Änderungen selbst über **Anwenden**.
   - Der Token übernimmt die Rolle deines Kontos: Mit Leserechten ist er nur lesend, auch wenn das Häkchen gesetzt ist.
2. Den angezeigten Befehl kopieren. Der Token wird nur einmal angezeigt. Für Claude Code:

   ```bash
   claude mcp add --transport http haproxy-control https://<deine-domain>/mcp --header "Authorization: Bearer hpc_…"
   ```

   Andere Clients erhalten die angezeigte JSON-Konfiguration (`type: http`, `url`, `Authorization`-Header).
3. Nicht mehr benötigte Tokens dort widerrufen. Gelöschte Benutzer verlieren ihre Tokens automatisch.

`APP_ORIGIN` muss der Adresse entsprechen, unter der die Verwaltung erreichbar ist. Anfragen mit fremdem `Origin`-Header werden abgelehnt.

## Werkzeuge

| Werkzeug | Recht | Zweck |
| --- | --- | --- |
| `list_servers`, `get_status`, `list_certificates` | Lesen | Server, Zustand der Zielserver, Zertifikatslaufzeiten |
| `get_server`, `get_host`, `pending_changes`, `get_config` | Bearbeiten | Entwurf (Hosts, Domains, Regeln, Zugriffsprofile, Frontends), ausstehende Änderungen und aktive Konfiguration, wie in der Oberfläche nur mit Bearbeitungsrechten |
| `save_rule`, `delete_rule` | Bearbeiten | Regeln: sperren, umleiten, Header setzen nach Host, Pfad, Quell-IP oder Methode |
| `save_host`, `delete_host` | Bearbeiten | Proxy Hosts |
| `save_access_profile`, `delete_access_profile` | Bearbeiten | IP-Freigaben; Zuweisung über `save_host` |
| `discard_change` | Bearbeiten | Eine ausstehende Änderung verwerfen |
| `preview_changes` | Bearbeiten | Diff zur aktiven Konfiguration und Prüfung durch HAProxy, ohne etwas zu ändern |
| `apply_changes` | Anwenden | Prüfen, Sicherung anlegen, Reload und Test der geänderten Domains |

Die KI sieht nur die Werkzeuge, die ihr Token erlaubt.

## Sicherheit

- Alle Werkzeuge verwenden dieselben Prüfungen wie die Oberfläche: Validierung, Versionskonflikte, Rechte für privilegierte Direktiven, Sicherung vor dem Anwenden.
- `apply_changes` verlangt die `document_version` aus `preview_changes`. Hat sich der Entwurf seitdem geändert, wird nicht angewendet.
- Im Aktivitätsprotokoll erscheinen Änderungen unter deinem Benutzernamen mit dem Zusatz „(KI)“, dazu der Name des Tokens.
- Rollback: **Konfiguration → Versionshistorie → Wiederherstellen**.
- Tokens werden nur als SHA-256-Hash gespeichert.
