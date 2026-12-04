import { Bot, Copy, Plus, Trash2 } from 'lucide-react';
import { useEffect, useState } from 'react';
import { api } from '../api';
import { type AppProps } from '../app/useAppState';
import { date } from '../format';
import { Badge, Button } from './ui';

type ApiToken = {
  id: number;
  name: string;
  can_apply: boolean;
  created_at: string;
  last_used_at: string | null;
  token?: string;
};

async function copy(text: string) {
  if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(text);
}

/** Personal API tokens for the MCP interface (/mcp) and the setup snippets for AI clients. */
export function McpAccess({ app }: AppProps) {
  const { user, setConfirm, notify } = app;
  const canEdit = user.role === 'admin' || user.role === 'operator';
  const [tokens, setTokens] = useState<ApiToken[] | null>(null),
    [name, setName] = useState('Claude'),
    [canApply, setCanApply] = useState(false),
    [created, setCreated] = useState<ApiToken | null>(null),
    [error, setError] = useState(''),
    [saving, setSaving] = useState(false);
  const url = window.location.origin + '/mcp';

  useEffect(() => {
    api<ApiToken[]>('/api-tokens')
      .then(setTokens)
      .catch((e) => setError((e as Error).message));
  }, []);

  async function create() {
    setSaving(true);
    setError('');
    try {
      const token = await api<ApiToken>('/api-tokens', 'POST', { name: name.trim(), can_apply: canApply });
      setCreated(token);
      setTokens(await api<ApiToken[]>('/api-tokens'));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  }

  const claudeCommand = created
    ? `claude mcp add --transport http haproxy-control ${url} --header "Authorization: Bearer ${created.token}"`
    : '';
  const jsonConfig = created
    ? JSON.stringify(
        {
          mcpServers: {
            'haproxy-control': {
              type: 'http',
              url,
              headers: { Authorization: `Bearer ${created.token}` },
            },
          },
        },
        null,
        2,
      )
    : '';

  return (
    <section className="panel mcp-access">
      <div className="panel-header">
        <div>
          <h2>KI-Zugriff (MCP)</h2>
          <p>
            KI-Assistenten wie Claude können über das Model Context Protocol Server lesen sowie Regeln, Proxy
            Hosts und Zugriffsprofile im Entwurf bearbeiten. Ein Token hat die Rechte deines Kontos
            {canEdit ? '; Anwenden nur, wenn du es beim Token erlaubst' : ' (nur lesen)'}. Alle Änderungen
            erscheinen im Aktivitätsprotokoll mit dem Zusatz „(KI)“.
          </p>
        </div>
        <Bot size={18} />
      </div>
      <div className="settings-body mcp-body">
        {error && (
          <div className="notice error" role="alert">
            {error}
          </div>
        )}
        {created?.token && (
          <div className="mcp-created">
            <div className="notice success" role="status">
              Token „{created.name}“ angelegt. Er wird nur jetzt angezeigt – sicher aufbewahren.
            </div>
            <label htmlFor="mcp-claude">Claude Code</label>
            <div className="copy-row">
              <code id="mcp-claude">{claudeCommand}</code>
              <button
                className="icon-button"
                title="Kopieren"
                onClick={() => void copy(claudeCommand).then(() => notify('Befehl kopiert.'))}
              >
                <Copy size={15} />
              </button>
            </div>
            <label htmlFor="mcp-json">Andere MCP-Clients (JSON-Konfiguration)</label>
            <div className="copy-row">
              <pre id="mcp-json">{jsonConfig}</pre>
              <button
                className="icon-button"
                title="Kopieren"
                onClick={() => void copy(jsonConfig).then(() => notify('Konfiguration kopiert.'))}
              >
                <Copy size={15} />
              </button>
            </div>
            <Button secondary onClick={() => setCreated(null)}>
              Fertig
            </Button>
          </div>
        )}
        {!created && (
          <form
            className="mcp-form"
            onSubmit={(e) => {
              e.preventDefault();
              if (!saving && name.trim()) void create();
            }}
          >
            <div className="field">
              <label htmlFor="mcp-name">Name des Tokens</label>
              <input id="mcp-name" value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
            </div>
            {canEdit && (
              <label className="checkbox">
                <input type="checkbox" checked={canApply} onChange={(e) => setCanApply(e.target.checked)} />
                Darf Änderungen auch anwenden (sonst nur Entwurf und Vorschau)
              </label>
            )}
            <Button type="submit" disabled={saving || !name.trim()}>
              <Plus size={16} /> Token anlegen
            </Button>
          </form>
        )}
        {tokens && tokens.length > 0 && (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>TOKEN</th>
                  <th>RECHTE</th>
                  <th>ZULETZT VERWENDET</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {tokens.map((t) => (
                  <tr key={t.id}>
                    <td>
                      <strong>{t.name}</strong>
                      <small>angelegt {date(t.created_at)}</small>
                    </td>
                    <td>
                      <Badge tone={t.can_apply && canEdit ? 'amber' : 'neutral'}>
                        {!canEdit ? 'Nur lesen' : t.can_apply ? 'Entwurf + Anwenden' : 'Nur Entwurf'}
                      </Badge>
                    </td>
                    <td>{t.last_used_at ? date(t.last_used_at) : 'Noch nie'}</td>
                    <td>
                      <button
                        className="icon-button red-text"
                        title="Token widerrufen"
                        onClick={() =>
                          setConfirm({
                            title: 'Token widerrufen',
                            text: `Der KI-Zugang „${t.name}“ funktioniert danach nicht mehr.`,
                            danger: true,
                            fn: async () => {
                              await api(`/api-tokens/${t.id}`, 'DELETE');
                              setTokens(await api<ApiToken[]>('/api-tokens'));
                            },
                          })
                        }
                      >
                        <Trash2 size={16} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </section>
  );
}
