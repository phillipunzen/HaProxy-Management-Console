"""MCP interface: tokens, JSON-RPC transport, permissions and the draft/apply tools."""

import json

import pytest
from fastapi.testclient import TestClient

from backend import main
from backend.db import Audit
from tests.test_import_api import PASSWORD, api, sync_api  # noqa: F401  (fixtures)


@pytest.fixture
def mcp(sync_api, monkeypatch):  # noqa: F811
    c, factory, state = sync_api
    remote = main.core.agent

    def agent(i, path='', method='GET', body=None, timeout=10):
        if path == '/stats':
            return {'online': True, 'rows': []}
        return remote(i, path, method, body, timeout)

    monkeypatch.setattr(main.core, 'agent', agent)

    def token(can_apply=True, client=c):
        response = client.post('/api/api-tokens', json={'name': 'Claude', 'can_apply': can_apply})
        assert response.status_code == 200, response.text
        return response.json()['token']

    def call(value, method, params=None, id=1, headers=None):
        message = {'jsonrpc': '2.0', 'method': method, 'params': params or {}} | ({'id': id} if id else {})
        with TestClient(main.app, base_url='https://testserver') as raw:
            return raw.post('/mcp', json=message, headers={'Authorization': 'Bearer ' + value} | (headers or {}))

    def tool(value, name, **arguments):
        response = call(value, 'tools/call', {'name': name, 'arguments': arguments})
        assert response.status_code == 200, response.text
        result = response.json()['result']
        text = result['content'][0]['text']
        return result['isError'], (text if result['isError'] else json.loads(text))

    return c, factory, state, token, call, tool


def test_tokens_are_shown_once_and_inherit_the_role(mcp):
    c, _, _, token, call, _ = mcp
    value = token()
    assert value.startswith('hpc_')
    listed = c.get('/api/api-tokens').json()
    assert listed[0]['name'] == 'Claude' and 'token' not in listed[0] and listed[0]['can_apply']
    with TestClient(main.app, base_url='https://testserver') as viewer:
        login = viewer.post('/api/auth/login', json={'username': 'viewer', 'password': PASSWORD})
        viewer.headers['X-CSRF-Token'] = login.json()['csrf']
        assert viewer.post('/api/api-tokens', json={'name': 'x', 'can_apply': True}).status_code == 403
        read_only = token(False, viewer)
    names = {t['name'] for t in call(read_only, 'tools/list').json()['result']['tools']}
    assert names == {'list_servers', 'get_status', 'list_certificates'}
    draft = {t['name'] for t in call(token(False), 'tools/list').json()['result']['tools']}
    assert 'save_rule' in draft and 'apply_changes' not in draft
    full = call(value, 'tools/list').json()['result']['tools']
    assert 'apply_changes' in {t['name'] for t in full}
    rule = next(t for t in full if t['name'] == 'save_rule')['inputSchema']
    assert 'id' not in rule['properties']['rule']['required'] and 'action' in rule['properties']['rule']['properties']
    host = next(t for t in full if t['name'] == 'save_host')['inputSchema']
    assert '$ref' in json.dumps(host['properties']['host']) and host['$defs']
    token_id = listed[0]['id']
    assert c.delete(f'/api/api-tokens/{token_id}').status_code == 200
    assert call(value, 'ping').status_code == 401


def test_transport_handshake_errors_and_origin(mcp):
    _, _, _, token, call, _ = mcp
    value = token()
    init = call(value, 'initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}})
    result = init.json()['result']
    assert result['protocolVersion'] == '2025-06-18' and result['capabilities'] == {'tools': {'listChanged': False}}
    assert 'apply_changes' in result['instructions']
    assert call(value, 'notifications/initialized', id=None).status_code == 202
    assert call(value, 'nope').json()['error']['code'] == -32601
    assert call('hpc_wrong', 'ping').status_code == 401
    assert call(value, 'ping', headers={'Origin': 'https://evil.example'}).status_code == 403
    with TestClient(main.app, base_url='https://testserver') as raw:
        assert raw.get('/mcp').status_code == 405


def test_rule_draft_preview_and_apply(mcp):
    c, factory, state, token, _, tool = mcp
    value = token()
    error, servers = tool(value, 'list_servers')
    assert not error and servers['servers'][0]['name'] == 'Edge 1'
    error, message = tool(value, 'save_rule', server_id=1, rule={'name': 'x', 'match': 'path_prefix', 'value': 'admin'})
    assert error and 'Pfad muss mit / beginnen' in message
    error, saved = tool(
        value,
        'save_rule',
        server_id=1,
        rule={
            'name': 'Admin sperren',
            'frontend': 'incoming',
            'match': 'path_prefix',
            'value': '/admin',
            'action': 'deny',
        },
    )
    assert not error, saved
    assert saved['saved']['id'] and saved['pending_changes'] == 1
    _, server = tool(value, 'get_server', server_id=1)
    assert server['rules'][0]['name'] == 'Admin sperren'
    assert {'name': 'incoming', 'mode': 'http', 'tls': True} in server['frontends']
    assert server['pending_changes'][0]['kind'] == 'rules'
    _, preview = tool(value, 'preview_changes', server_id=1)
    assert preview['valid'] and '+' in preview['diff'] and '/admin' in preview['diff']
    error, message = tool(value, 'apply_changes', server_id=1, document_version=0, message='Test')
    assert error and 'preview_changes erneut' in message
    draft_only = token(False)
    error, message = tool(
        draft_only, 'apply_changes', server_id=1, document_version=preview['document_version'], message='x'
    )
    assert error and 'Darf anwenden' in message
    error, applied = tool(
        value, 'apply_changes', server_id=1, document_version=preview['document_version'], message='Admin sperren'
    )
    assert not error and applied['applied'] and applied['revision']
    assert '/admin' in state['active']
    _, after = tool(value, 'pending_changes', server_id=1)
    assert after['changes'] == []
    with factory() as db:
        actors = {a.actor for a in db.query(Audit).filter(Audit.action.in_(['mcp.rule.saved', 'revision.applied']))}
    assert actors == {'admin (KI)'}


def test_hosts_profiles_status_and_discard(mcp):
    _, _, _, token, _, tool = mcp
    value = token()
    error, profile = tool(
        value, 'save_access_profile', server_id=1, profile={'name': 'Büro', 'networks': ['192.0.2.0/24']}
    )
    assert not error
    profile_id = profile['saved']['id']
    error, host = tool(
        value,
        'save_host',
        server_id=1,
        host={
            'domain': 'intern.example.com',
            'frontend': 'incoming',
            'servers': [{'address': '192.0.2.40', 'port': 8080}],
            'access_profile': profile_id,
        },
    )
    assert not error, host
    host_id = host['saved']['id']
    error, message = tool(value, 'delete_access_profile', server_id=1, id=profile_id)
    assert error and 'intern.example.com' in message
    _, full = tool(value, 'get_host', server_id=1, host_id=host_id)
    assert full['host']['access_profile'] == profile_id and full['host']['name']
    _, status = tool(value, 'get_status', server_id=1)
    assert status['online'] is True and any(h['id'] == host_id for h in status['hosts'])
    _, discarded = tool(value, 'discard_change', server_id=1, kind='hosts', key=host_id)
    assert discarded['discarded']['key'] == host_id
    _, server = tool(value, 'get_server', server_id=1)
    assert server['hosts'] == []
    error, message = tool(value, 'delete_host', server_id=1, id='missing')
    assert error and 'nicht gefunden' in message
    error, message = tool(value, 'get_server', server_id=99)
    assert error and 'nicht gefunden' in message
