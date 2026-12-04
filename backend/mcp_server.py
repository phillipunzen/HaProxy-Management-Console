"""MCP interface (Model Context Protocol, Streamable HTTP, stateless).

An AI assistant connects to ``POST /mcp`` with a personal API token. Every tool
calls the same route functions as the web interface, so validation, version
checks, snapshots and the audit trail apply unchanged. The token inherits the
role of its user: viewers only read, operators edit the draft, and applying
additionally needs a token with ``can_apply``.
"""

import json
import secrets
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from backend import core
from backend.core import APP_VERSION, audit, current_user, instance, token_hash
from backend.db import ApiToken, User, get_db, now
from backend.schemas import AccessProfile, Document, Host, Rule

router = APIRouter()

PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
# draft: reading the draft and the active config needs edit rights, as in the web interface.
LEVELS = {'read': 0, 'draft': 1, 'write': 1, 'apply': 2}
INSTRUCTIONS = """HAProxy Control verwaltet HAProxy-Server über einen grafischen Entwurf.
Ablauf für Änderungen: list_servers → get_server (Hosts, Regeln, Zugriffsprofile, ausstehende Änderungen) →
save_rule / save_host / save_access_profile ändern nur den Entwurf → preview_changes zeigt Diff und die
Prüfung durch HAProxy → apply_changes (mit document_version aus der Vorschau) schaltet die Änderung aktiv.
Vor dem Anwenden dem Benutzer Diff und Prüfergebnis zusammenfassen. Nichts ist aktiv, bevor apply_changes
erfolgreich war; discard_change verwirft einzelne ausstehende Änderungen."""


class Actor:
    """The token's user as seen by the route functions; audit rows name the AI access."""

    def __init__(self, user, token):
        self.id = user.id
        self.username = (user.username + ' (KI)')[:80]
        self.role = user.role
        self.must_change_password = user.must_change_password
        self.token = token


def level(actor):
    if actor.role not in ('admin', 'operator'):
        return 0
    return 2 if actor.token.can_apply else 1


# ── Tool arguments ─────────────────────────────────────────────────────────────


class ServerArg(BaseModel):
    server_id: int = Field(description='ID aus list_servers.')


class NoArgs(BaseModel):
    pass


class HostArg(ServerArg):
    host_id: str = Field(description='ID des Proxy Hosts aus get_server.')


class RuleIn(ServerArg):
    rule: dict[str, Any] = Field(
        description='Regel. Ohne id wird sie neu angelegt, mit vorhandener id ersetzt. Felder: name, enabled, '
        'frontend (Name aus get_server.frontends; ohne Angabe public_http), match (host | path_prefix | source_ip | method), value, action '
        '(deny | redirect | set_header), target (Ziel-URL bzw. "Header: Wert"), code (301/302/307/308), '
        'preserve_path.',
    )


class HostIn(ServerArg):
    host: dict[str, Any] = Field(
        description='Proxy Host. Ohne id neu, mit vorhandener id ersetzt (vorher mit get_host lesen und alle '
        'Felder mitschicken). Pflicht: domain, servers [{address, port}]. Optional: aliases, path, enabled, '
        'force_https, frontend (aus get_server.frontends), certificate, balance, proxy_options, access_profile, access_paths.',
    )


class ProfileIn(ServerArg):
    profile: dict[str, Any] = Field(
        description='Zugriffsprofil (erlaubte IP-Adressen/Netze). Ohne id neu, mit id ersetzt. Felder: name, '
        'description, networks [CIDR/IP]. Zuweisung über save_host (access_profile, optional access_paths).',
    )


class DeleteIn(ServerArg):
    id: str = Field(min_length=1, max_length=80)


class DiscardIn(ServerArg):
    kind: str = Field(pattern=r'^[a-z_]{1,40}$', description='kind aus pending_changes, z. B. rules oder hosts.')
    key: str = Field(default='', max_length=200, description='key aus pending_changes.')


class ApplyIn(ServerArg):
    document_version: int = Field(ge=0, description='document_version aus preview_changes.')
    message: str = Field(min_length=1, max_length=300, description='Kurze Beschreibung für die Versionshistorie.')


# ── Helpers ────────────────────────────────────────────────────────────────────


def new_id():
    return secrets.token_hex(8)


def compact_host(h):
    return {
        'id': h['id'],
        'domain': h['domain'],
        'aliases': h.get('aliases', []),
        'path': h.get('path', '/'),
        'enabled': h.get('enabled', True),
        'https': bool(h.get('force_https')),
        'certificate': h.get('certificate'),
        'frontend': h.get('frontend', 'public_http'),
        'servers': [f'{s["address"]}:{s.get("port", 80)}' for s in h.get('servers', [])],
        'access_profile': h.get('access_profile'),
    }


def frontends(doc):
    """HTTP(S) frontends that hosts and rules can use."""
    from backend.haproxy_config import parse_sections

    result = []
    if doc.get('imported_config') is None:
        if 'public_http' not in (doc.get('removed_frontends') or []):
            result.append({'name': 'public_http', 'mode': 'http', 'tls': bool(doc.get('tls_enabled'))})
    else:
        for section in parse_sections(doc['imported_config'])[1]:
            if section.kind in ('frontend', 'listen'):
                tls = any(t[0] == 'bind' and 'ssl' in t for _, t in section.lines)
                result.append({'name': section.name, 'mode': section.mode, 'tls': tls})
    result += [
        {'name': f['name'], 'mode': f.get('mode', 'http'), 'tls': bool(f.get('tls_enabled'))}
        for f in doc.get('frontends', [])
    ]
    return result


def pending(i):
    from backend import changes

    if i.applied_document is None:
        return None
    return changes.summarize(i.document or {}, i.applied_document)


def mutate(db, actor, server_id, fn, action, detail):
    from backend.routes.configuration import save_document

    i = instance(db, server_id)
    value = json.loads(json.dumps(i.document or {}))
    result = fn(value)
    try:
        body = Document.model_validate(value | {'version': i.document_version})
    except ValidationError as error:
        raise HTTPException(422, validation_message(error))
    saved = save_document(server_id, body, actor, db)
    audit(db, actor.username, 'mcp.' + action, i.name, f'{detail} · Token {actor.token.name}')
    db.commit()
    i = instance(db, server_id)
    changes = pending(i)
    return {
        'saved': result,
        'document_version': saved['version'],
        'pending_changes': len(changes) if changes is not None else None,
        'hint': 'Nur im Entwurf gespeichert. Mit preview_changes prüfen, mit apply_changes aktivieren.',
    }


def upsert(items, value, model):
    value = dict(value)
    value.setdefault('id', new_id())
    if model is Host:
        old = next((x for x in items if x['id'] == value['id']), None)
        if old and 'name' not in value and old.get('name'):
            value['name'] = old['name']  # keep the readable HAProxy name
    try:
        item = model.model_validate(value).model_dump()
    except ValidationError as error:
        raise HTTPException(422, validation_message(error))
    index = next((n for n, x in enumerate(items) if x['id'] == item['id']), None)
    if index is None:
        items.append(item)
    else:
        items[index] = item
    return item


def remove(items, id, label):
    if not any(x['id'] == id for x in items):
        raise HTTPException(404, f'{label} {id} nicht gefunden.')
    items[:] = [x for x in items if x['id'] != id]
    return {'id': id, 'removed': True}


def validation_message(error):
    return 'Ungültige Eingabe: ' + '; '.join(
        '.'.join(str(p) for p in e['loc']) + ': ' + e['msg'] for e in error.errors()[:10]
    )


# ── Tools ──────────────────────────────────────────────────────────────────────


def list_servers(db, actor, args):
    from backend.routes.instances import list_instances

    return {
        'servers': [
            {
                'id': i['id'],
                'name': i['name'],
                'kind': i['kind'],
                'infrastructure': i['infrastructure_name'],
                'online': (i['stats'] or {}).get('online'),
                'notes': i['notes'][:200],
            }
            for i in list_instances(actor, db)
        ]
    }


def get_server(db, actor, args):
    i = instance(db, args.server_id)
    doc = i.document or {}
    return {
        'id': i.id,
        'name': i.name,
        'document_version': i.document_version,
        'mode': 'importiert' if doc.get('imported_config') is not None else 'nativ',
        'hosts': [compact_host(h) for h in doc.get('hosts', [])],
        'imported_routes': [
            {
                'id': r['id'],
                'domain': r['domain'],
                'aliases': r.get('aliases', []),
                'frontend': r['frontend'],
                'backend': r['backend'],
                'certificate': r.get('certificate'),
                'access_profile': r.get('access_profile'),
            }
            for r in doc.get('imported_routes', [])
        ],
        'rules': doc.get('rules', []),
        'access_profiles': doc.get('access_profiles', []),
        'frontends': frontends(doc),
        'listeners': {
            'http_port': doc.get('http_port', 80),
            'https_port': doc.get('https_port', 443),
            'tls_enabled': doc.get('tls_enabled', False),
        },
        'pending_changes': pending(i),
    }


def get_host(db, actor, args):
    i = instance(db, args.server_id)
    host = next((h for h in (i.document or {}).get('hosts', []) if h['id'] == args.host_id), None)
    if host is None:
        raise HTTPException(404, 'Proxy Host nicht gefunden.')
    return {'host': host, 'document_version': i.document_version}


def get_config(db, actor, args):
    result = core.agent(instance(db, args.server_id), '/config')
    return {'config': result['config'], 'hash': result['hash']}


def get_status(db, actor, args):
    from backend.routes.monitoring import proxy_health

    i = instance(db, args.server_id)
    health = proxy_health(args.server_id, actor, db)
    doc = i.document or {}
    labels = {('hosts', h['id']): h['domain'] + (h.get('path') or '/') for h in doc.get('hosts', [])}
    labels |= {('routes', r['id']): r['domain'] for r in doc.get('imported_routes', [])}

    def summary(kind):
        return [
            {
                'id': key,
                'label': labels.get((kind, key), key),
                'state': value.get('state'),
                'available': value.get('available'),
                'total': value.get('total'),
                'reason': value.get('reason'),
                'targets': [
                    {k: t.get(k) for k in ('name', 'address', 'status', 'check')} for t in value.get('targets', [])
                ][:30],
            }
            for key, value in health.get(kind, {}).items()
        ]

    return {
        'online': health['online'],
        'captured_at': health['captured_at'],
        'hosts': summary('hosts'),
        'routes': summary('routes'),
    }


def list_certificates(db, actor, args):
    certs = core.agent(instance(db, args.server_id), '/certificates')
    return {
        'certificates': [
            {k: c.get(k) for k in ('name', 'domains', 'days_remaining', 'staging', 'error', 'issuer')} for c in certs
        ]
    }


def pending_changes(db, actor, args):
    i = instance(db, args.server_id)
    changes = pending(i)
    return {
        'document_version': i.document_version,
        'changes': changes,
        'note': None if changes is not None else 'Angewendeter Stand unbekannt; preview_changes zeigt den Diff.',
    }


def save_rule(db, actor, args):
    holder = {}

    def change(doc):
        holder['item'] = upsert(doc.setdefault('rules', []), args.rule, Rule)
        return holder['item']

    return mutate(db, actor, args.server_id, change, 'rule.saved', args.rule.get('name', ''))


def delete_rule(db, actor, args):
    return mutate(
        db,
        actor,
        args.server_id,
        lambda doc: remove(doc.setdefault('rules', []), args.id, 'Regel'),
        'rule.deleted',
        args.id,
    )


def save_host(db, actor, args):
    return mutate(
        db,
        actor,
        args.server_id,
        lambda doc: upsert(doc.setdefault('hosts', []), args.host, Host),
        'host.saved',
        str(args.host.get('domain', '')),
    )


def delete_host(db, actor, args):
    return mutate(
        db,
        actor,
        args.server_id,
        lambda doc: remove(doc.setdefault('hosts', []), args.id, 'Proxy Host'),
        'host.deleted',
        args.id,
    )


def save_access_profile(db, actor, args):
    return mutate(
        db,
        actor,
        args.server_id,
        lambda doc: upsert(doc.setdefault('access_profiles', []), args.profile, AccessProfile),
        'access_profile.saved',
        str(args.profile.get('name', '')),
    )


def delete_access_profile(db, actor, args):
    def change(doc):
        used = [h['domain'] for h in doc.get('hosts', []) if h.get('access_profile') == args.id] + [
            r['domain'] for r in doc.get('imported_routes', []) if r.get('access_profile') == args.id
        ]
        if used:
            raise HTTPException(409, 'Zugriffsprofil wird noch verwendet: ' + ', '.join(used[:10]))
        return remove(doc.setdefault('access_profiles', []), args.id, 'Zugriffsprofil')

    return mutate(db, actor, args.server_id, change, 'access_profile.deleted', args.id)


def discard_change(db, actor, args):
    from backend.routes.configuration import RevertIn, revert_change

    i = instance(db, args.server_id)
    saved = revert_change(args.server_id, RevertIn(kind=args.kind, key=args.key, version=i.document_version), actor, db)
    return {'discarded': {'kind': args.kind, 'key': args.key}, 'document_version': saved['version']}


def preview(db, actor, server_id):
    from backend.routes.configuration import apply_preview

    return apply_preview(server_id, user=actor, db=db)


def diff_text(diff, limit=400):
    prefix = {'added': '+', 'removed': '-'}
    lines = []
    for hunk in diff.get('hunks', []):
        lines.append(hunk['header'])
        lines += [prefix.get(line['type'], ' ') + line['text'] for line in hunk['lines']]
    return '\n'.join(lines[:limit]) + ('\n…' if len(lines) > limit else '')


def preview_changes(db, actor, args):
    result = preview(db, actor, args.server_id)
    return {
        'valid': result['valid'],
        'haproxy_output': result['output'][-4000:],
        'document_version': result['document_version'],
        'changes': result['changes'],
        'diff': diff_text(result['diff']) or '(keine Änderung an der aktiven Konfiguration)',
    }


def apply_changes(db, actor, args):
    from backend.routes.checks import SitesIn, check_sites
    from backend.routes.configuration import ApplyRevisionIn, apply_revision, save_revision
    from backend.schemas import DraftIn

    result = preview(db, actor, args.server_id)
    if result['document_version'] != args.document_version:
        raise HTTPException(409, 'Der Entwurf wurde seit der Vorschau geändert. preview_changes erneut aufrufen.')
    if not result['valid']:
        raise HTTPException(422, 'HAProxy lehnt die Konfiguration ab: ' + result['output'][-2000:])
    if not result['diff']['hunks']:
        return {'applied': False, 'message': 'Keine Änderung – der Entwurf ist bereits aktiv.'}
    revision = save_revision(
        args.server_id,
        DraftIn(config=result['config'], base_hash=result['base_hash'], message=args.message[:300]),
        actor,
        db,
    )['id']
    applied = apply_revision(
        args.server_id, revision, ApplyRevisionIn(document_version=result['document_version']), actor, db
    )
    audit(
        db,
        actor.username,
        'mcp.applied',
        instance(db, args.server_id).name,
        f'Version {revision} · Token {actor.token.name}',
    )
    db.commit()
    output = {
        'applied': True,
        'revision': revision,
        'reload': applied.get('output') or applied.get('message'),
        'sync_warning': applied.get('sync_warning'),
        'rollback': 'In der Oberfläche unter Konfiguration → Versionshistorie → Wiederherstellen.',
    }
    items = [
        {'kind': c['kind'], 'key': c['key']}
        for c in result['changes'] or []
        if c['kind'] in ('hosts', 'imported_routes') and c['action'] != 'removed'
    ]
    if items:
        try:
            output['site_checks'] = check_sites(args.server_id, SitesIn(items=items), actor, db)['results']
        except HTTPException as error:
            output['site_checks'] = str(error.detail)
    return output


TOOLS = {
    'list_servers': ('read', NoArgs, list_servers, 'Alle verwalteten HAProxy-Server mit ID, Name und Status.'),
    'get_server': (
        'draft',
        ServerArg,
        get_server,
        'Entwurf eines Servers: Proxy Hosts (kompakt), übernommene Domains, Regeln, Zugriffsprofile, Listener und '
        'ausstehende (noch nicht angewendete) Änderungen.',
    ),
    'get_host': ('draft', HostArg, get_host, 'Alle Felder eines Proxy Hosts, z. B. vor dem Ändern mit save_host.'),
    'get_config': ('draft', ServerArg, get_config, 'Die aktive HAProxy-Konfiguration als Text.'),
    'get_status': (
        'read',
        ServerArg,
        get_status,
        'Live-Zustand: erreichbare Zielserver pro Host bzw. Domain und Healthcheck-Status.',
    ),
    'list_certificates': ('read', ServerArg, list_certificates, 'Zertifikate mit Domains und Restlaufzeit in Tagen.'),
    'pending_changes': ('draft', ServerArg, pending_changes, 'Gespeicherte, aber noch nicht angewendete Änderungen.'),
    'save_rule': (
        'write',
        RuleIn,
        save_rule,
        'Regel im Entwurf anlegen oder ersetzen: sperren (deny), umleiten (redirect) oder Header setzen '
        '(set_header) nach Host, Pfad-Präfix, Quell-IP oder HTTP-Methode.',
    ),
    'delete_rule': ('write', DeleteIn, delete_rule, 'Regel aus dem Entwurf löschen.'),
    'save_host': ('write', HostIn, save_host, 'Proxy Host im Entwurf anlegen oder ersetzen.'),
    'delete_host': ('write', DeleteIn, delete_host, 'Proxy Host aus dem Entwurf löschen.'),
    'save_access_profile': (
        'write',
        ProfileIn,
        save_access_profile,
        'Zugriffsprofil (IP-Freigabe) im Entwurf anlegen oder ersetzen.',
    ),
    'delete_access_profile': ('write', DeleteIn, delete_access_profile, 'Unbenutztes Zugriffsprofil löschen.'),
    'discard_change': ('write', DiscardIn, discard_change, 'Eine ausstehende Änderung im Entwurf verwerfen.'),
    'preview_changes': (
        'write',
        ServerArg,
        preview_changes,
        'Erzeugt die Konfiguration aus dem Entwurf, zeigt den Diff zur aktiven Konfiguration und das Prüfergebnis '
        'von HAProxy. Ändert nichts.',
    ),
    'apply_changes': (
        'apply',
        ApplyIn,
        apply_changes,
        'Wendet den Entwurf auf dem Server an (Prüfung, Sicherung, Reload) und testet geänderte Domains. Vorher '
        'preview_changes aufrufen und dem Benutzer das Ergebnis zeigen.',
    ),
}


ITEMS = {RuleIn: ('rule', Rule), HostIn: ('host', Host), ProfileIn: ('profile', AccessProfile)}


def tool_schema(model):
    """Argument schema; nested items get their model's schema with ``id`` optional."""
    schema = model.model_json_schema()
    schema.pop('title', None)
    schema.setdefault('properties', {})
    if model in ITEMS:
        field, item = ITEMS[model]
        nested = item.model_json_schema()
        schema.setdefault('$defs', {}).update(nested.pop('$defs', {}))
        nested['required'] = [r for r in nested.get('required', []) if r != 'id']
        nested.pop('title', None)
        nested['description'] = schema['properties'][field].get('description', '')
        schema['properties'][field] = nested
    return schema


def tools_for(actor):
    allowed = level(actor)
    return [
        {
            'name': name,
            'description': description,
            'inputSchema': tool_schema(model),
            'annotations': {
                'readOnlyHint': need in ('read', 'draft') or name == 'preview_changes',
                'destructiveHint': name.startswith('delete') or name == 'apply_changes',
            },
        }
        for name, (need, model, _, description) in TOOLS.items()
        if LEVELS[need] <= allowed
    ]


def call_tool(db, actor, params):
    name = params.get('name')
    if name not in TOOLS:
        return error_result(f'Unbekanntes Werkzeug: {name}')
    need, model, handler, _ = TOOLS[name]
    if LEVELS[need] > level(actor):
        return error_result(
            'Nicht erlaubt: '
            + (
                'Dieser Token darf nicht anwenden. In der Oberfläche einen Token mit „Darf anwenden“ anlegen.'
                if need == 'apply' and level(actor) == 1
                else 'Bearbeitungsrechte erforderlich.'
            )
        )
    try:
        args = model.model_validate(params.get('arguments') or {})
        result = handler(db, actor, args)
    except ValidationError as error:
        db.rollback()
        return error_result(validation_message(error))
    except HTTPException as error:
        db.rollback()
        detail = error.detail if isinstance(error.detail, str) else json.dumps(error.detail, ensure_ascii=False)
        return error_result(detail)
    except Exception:  # noqa: BLE001 - reported to the client as a tool error, details in the log
        db.rollback()
        core.logger.exception('MCP tool %s failed', name)
        return error_result('Interner Fehler bei ' + name + '. Details im Server-Log.')
    return {
        'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False, indent=1, default=str)}],
        'structuredContent': result,
        'isError': False,
    }


def error_result(message):
    return {'content': [{'type': 'text', 'text': message}], 'isError': True}


# ── JSON-RPC transport ─────────────────────────────────────────────────────────


def authenticate(request, db):
    header = request.headers.get('authorization', '')
    scheme, _, value = header.partition(' ')
    if scheme.lower() != 'bearer' or not value.strip():
        return None
    token = db.scalar(select(ApiToken).where(ApiToken.token_hash == token_hash(value.strip())))
    if not token:
        return None
    user = db.get(User, token.user_id)
    if not user or user.must_change_password:
        return None
    token.last_used_at = now()
    db.commit()
    return Actor(user, token)


def handle(db, actor, message):
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0' or not isinstance(message.get('method'), str):
        return rpc_error(message.get('id') if isinstance(message, dict) else None, -32600, 'Invalid Request')
    method, id = message['method'], message.get('id')
    if 'id' not in message:
        return None  # notification, e.g. notifications/initialized
    params = message.get('params') or {}
    if method == 'initialize':
        requested = params.get('protocolVersion')
        return rpc_result(
            id,
            {
                'protocolVersion': requested if requested in PROTOCOLS else PROTOCOLS[0],
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': 'haproxy-control', 'title': 'HAProxy Control', 'version': APP_VERSION},
                'instructions': INSTRUCTIONS,
            },
        )
    if method == 'ping':
        return rpc_result(id, {})
    if method == 'tools/list':
        return rpc_result(id, {'tools': tools_for(actor)})
    if method == 'tools/call':
        return rpc_result(id, call_tool(db, actor, params))
    return rpc_error(id, -32601, f'Method not found: {method}')


def rpc_result(id, result):
    return {'jsonrpc': '2.0', 'id': id, 'result': result}


def rpc_error(id, code, message):
    return {'jsonrpc': '2.0', 'id': id, 'error': {'code': code, 'message': message}}


def same_origin(request):
    from backend.settings import settings

    origin = request.headers.get('origin')
    return not origin or origin == settings.app_origin.rstrip('/')


def process(db, request, payload):
    actor = authenticate(request, db)
    if actor is None:
        return 401, None
    messages = payload if isinstance(payload, list) else [payload]
    answers = [a for a in (handle(db, actor, m) for m in messages[:20]) if a is not None]
    if not answers:
        return 202, None
    return 200, answers if isinstance(payload, list) else answers[0]


@router.post('/mcp')
def mcp_endpoint(request: Request, payload: Any = Body(default=None), db=Depends(get_db)):
    # Browsers cannot attach the bearer token cross-site, but DNS rebinding is still refused.
    if not same_origin(request):
        return JSONResponse({'detail': 'Origin nicht erlaubt.'}, status_code=403)
    if payload is None:
        return JSONResponse(rpc_error(None, -32700, 'Parse error'), status_code=400)
    status, body = process(db, request, payload)
    if status == 401:
        return JSONResponse(
            {'detail': 'API-Token fehlt oder ist ungültig.'},
            status_code=401,
            headers={'WWW-Authenticate': 'Bearer realm="haproxy-control"'},
        )
    if body is None:
        return Response(status_code=status)
    return JSONResponse(body, status_code=status)


@router.get('/mcp')
@router.delete('/mcp')
def mcp_stream():
    # Stateless server: no server-initiated stream and no sessions to end.
    return Response(status_code=405, headers={'Allow': 'POST'})


# ── Token management (web interface) ───────────────────────────────────────────


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    can_apply: bool = False


def public_token(t):
    return {
        'id': t.id,
        'name': t.name,
        'can_apply': t.can_apply,
        'created_at': t.created_at.isoformat() + 'Z',
        'last_used_at': t.last_used_at.isoformat() + 'Z' if t.last_used_at else None,
    }


@router.get('/api/api-tokens')
def list_tokens(user=Depends(current_user), db=Depends(get_db)):
    tokens = db.scalars(select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.id)).all()
    return [public_token(t) for t in tokens]


@router.post('/api/api-tokens')
def create_token(body: TokenIn, user=Depends(current_user), db=Depends(get_db)):
    if body.can_apply and user.role not in ('admin', 'operator'):
        raise HTTPException(403, 'Nur Benutzer mit Bearbeitungsrechten können Tokens zum Anwenden anlegen.')
    name = body.name.strip()
    if not name or any(ord(c) < 32 for c in name):
        raise HTTPException(422, 'Bitte einen Namen ohne Steuerzeichen angeben.')
    value = 'hpc_' + secrets.token_urlsafe(32)
    if len(db.scalars(select(ApiToken.id).where(ApiToken.user_id == user.id)).all()) >= 20:
        raise HTTPException(409, 'Höchstens 20 Tokens pro Benutzer.')
    token = ApiToken(user_id=user.id, name=name, token_hash=token_hash(value), can_apply=body.can_apply)
    db.add(token)
    audit(db, user.username, 'api_token.created', name, 'darf anwenden' if body.can_apply else 'nur Entwurf')
    db.commit()
    return public_token(token) | {'token': value}


@router.delete('/api/api-tokens/{id}')
def delete_token(id: int, user=Depends(current_user), db=Depends(get_db)):
    token = db.get(ApiToken, id)
    if not token or token.user_id != user.id:
        raise HTTPException(404, 'Token nicht gefunden.')
    db.delete(token)
    audit(db, user.username, 'api_token.deleted', token.name)
    db.commit()
    return {'deleted': True}
