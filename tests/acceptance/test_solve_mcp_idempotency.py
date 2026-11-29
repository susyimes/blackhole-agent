"""Verify saved HTTP and MCP responses against the append tool's actual writes."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


APPEND = """import json, os, sys
from pathlib import Path
label = json.load(sys.stdin)['label']
with (Path(os.environ.get('BLACKHOLE_EFFECT_DIR', '.')) / 'effects.txt').open('a', encoding='utf-8') as log:
    print(label, file=log, flush=True)
    os.fsync(log.fileno())
print(json.dumps({'saved': label}))
"""
REVERSE = "import json, sys\nprint(json.dumps({'reversed_text': json.load(sys.stdin)['raw_text'][::-1]}))"


def fixture(root):
    entries = {}
    for slug, code, required, provided in [('append-event', APPEND, 'label', 'saved'),
                                          ('text-reverser', REVERSE, 'raw_text', 'reversed_text')]:
        tool = root / 'capabilities/absorbed' / slug
        tool.mkdir(parents=True)
        (tool / 'tool.py').write_text(code, encoding='utf-8')
        cases = [{'input': {required: value}, 'expect': {provided: value if code == APPEND else value[::-1]}}
                 for value in ('ab', 'cd')]
        (tool / 'absorption.json').write_text(json.dumps({
            'schema_version': 1, 'name': slug, 'slug': slug, 'command': [sys.executable, 'tool.py'],
            'requires': [required], 'provides': [provided], 'cases': cases,
        }), encoding='utf-8')
        ident = 'capability.absorbed-' + slug
        entries[ident] = {'id': ident, 'last_proof_exit_code': 0}
    (root / 'capabilities/ledger.json').write_text(json.dumps({'capabilities': entries}), encoding='utf-8')


def check_service(base, root):
    def request(path, body=None, headers=None):
        req = Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                      headers={'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
                               **(headers or {})})
        try:
            response = urlopen(req, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            try:
                result = json.loads(raw) if raw else {}
            except ValueError:
                result = {'error': raw.decode(errors='replace')[:200]}
            return response.status, result, response.headers

    def count(label):
        files = [*root.glob('.blackhole-agent/invocation-artifacts/*/effects.txt'),
                 root / 'capabilities/absorbed/append-event/effects.txt']
        return sum(file.read_text(encoding='utf-8').splitlines().count(label) for file in files if file.is_file())

    status, health, _ = request('/health')
    checks = {'health_flags': status == 200 and health.get('solve_idempotency') is True
              and health.get('mcp_call_idempotency') is True}
    key = {'Idempotency-Key': 'solve-key'}
    body = {'initial_state': {'label': 'solve-once'}, 'goal': ['saved']}
    first = request('/solve', body, key)
    second = request('/solve', body, key)
    checks['solve_replay'] = (first[:2] == second[:2] and first[0] == 200 and first[1].get('solved') is True
                             and first[1]['outcome'] == {'saved': 'solve-once'}
                             and second[2].get('Idempotency-Replayed') == 'true' and count('solve-once') == 1)
    status, conflict, _ = request('/solve', {**body, 'initial_state': {'label': 'conflict'}}, key)
    checks['solve_conflict'] = status == 409 and conflict.get('code') == 'idempotency_conflict' and count('conflict') == 0
    status, receipt, _ = request('/invocations/solve-key')
    checks['solve_lookup'] = status == 200 and receipt.get('state') == 'completed' and receipt['response'] == first[1]

    rpc = {'jsonrpc': '2.0', 'id': 1}
    status, response, headers = request('/mcp', {**rpc, 'method': 'initialize', 'params': {
        'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'append-probe', 'version': '1'},
    }})
    session = headers.get('Mcp-Session-Id')
    experimental = response.get('result', {}).get('capabilities', {}).get('experimental', {})
    checks['mcp_initialize'] = status == 200 and bool(session) and experimental.get('idempotencyKey') is True
    checks['mcp_session_required'] = request('/mcp', {**rpc, 'method': 'tools/list', 'params': {}})[0] == 404

    for name, label, test in [('append-event', 'mcp-once', 'mcp_tools_call_replay'),
                              ('solve_goal', 'mcp-solve', 'mcp_solve_goal_replay')]:
        args = {'label': label} if name == 'append-event' else {'initial_state': {'label': label}, 'goal': ['saved']}
        call = {**rpc, 'method': 'tools/call', 'params': {
            'name': name, 'arguments': args, '_meta': {'idempotencyKey': label},
        }}
        auth = {'Mcp-Session-Id': session} if session else {}
        status, first_response, _ = request('/mcp', {**call, 'id': 2}, auth)
        retry_status, second_response, _ = request('/mcp', {**call, 'id': 3}, auth)
        first_result, replay = first_response.get('result', {}), second_response.get('result', {})
        content = first_result.get('structuredContent', {})
        output = content
        if name == 'solve_goal':
            output = content.get('outcome') if content.get('solved') is True else None
        receipt_status, receipt, _ = request('/invocations/' + label)
        checks[test] = (status == retry_status == receipt_status == 200 and first_result.get('isError') is False
                        and output == {'saved': label} and replay.get('structuredContent') == content
                        and replay.get('_meta', {}).get('idempotencyReplayed') is True and count(label) == 1
                        and receipt.get('state') == 'completed' and receipt['response'] == first_result)
    status, result, _ = request('/invoke', {'capability_id': 'capability.absorbed-text-reverser',
                                           'input': {'raw_text': 'ledger'}})
    checks['rest_invoke_still_works'] = status == 200 and result.get('output') == {'reversed_text': 'regdel'}
    return {'passed': all(checks.values()), 'observed': {'checks': checks, 'appends': {
        label: count(label) for label in ('solve-once', 'mcp-once', 'mcp-solve', 'conflict')
    }}}


def main():
    from blackhole_agent import capability_service

    with tempfile.TemporaryDirectory(prefix='solve-retries-') as directory:
        root = Path(directory)
        fixture(root)
        env = {k: v for k, v in os.environ.items() if not k.startswith('BLACKHOLE_')}
        env['PYTHONPATH'] = str(Path(capability_service.__file__).resolve().parents[1])
        command = [sys.executable, '-m', 'blackhole_agent.capability_service', 'serve', '--root', str(root), '--port', '0']
        with subprocess.Popen(command, env=env, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            try:
                channel = queue.Queue()
                threading.Thread(target=lambda: channel.put(process.stdout.readline()), daemon=True).start()
                port = json.loads(channel.get(timeout=15))['listening']
                return check_service(f'http://127.0.0.1:{port}', root)
            finally:
                process.kill()
                process.wait(timeout=10)


if __name__ == '__main__':
    try:
        print(json.dumps(main()))
    except Exception as exc:
        print(json.dumps({'passed': False, 'observed': {'error': f'{type(exc).__name__}: {exc}'}}))
