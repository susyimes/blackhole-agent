"""Issue and deliver one ticket under competing load, then retry after a server restart."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

from blackhole_agent import capability_service as service
from blackhole_agent.file_guard import file_guard
from blackhole_agent.invocation_admission import AdmissionLimited, AdmissionLimiter
from blackhole_agent.invocation_history import journal_path


TOOL = """import json, os, sys
from pathlib import Path
state = json.load(sys.stdin)
effect = Path(os.environ['BLACKHOLE_EFFECT_DIR'])
if 'order' in state:
    value = state['order'] + '/' + effect.name
    field = 'ticket'
    result = {'issued_for': state['order'], field: value}
else:
    value = state['ticket']
    field = 'delivered'
    result = {field: value}
(effect / field).write_text(value, encoding='utf-8')
print(json.dumps(result))
"""


def install(root):
    entries = {}
    for name, requires, provides in [('issue', 'order', ['ticket', 'issued_for']), ('deliver', 'ticket', ['delivered'])]:
        folder = root / 'capabilities' / 'absorbed' / name
        folder.mkdir(parents=True)
        (folder / 'tool.py').write_text(TOOL, encoding='utf-8')
        (folder / 'absorption.json').write_text(json.dumps({
            'schema_version': 1, 'slug': name, 'name': name, 'command': ['python', 'tool.py'],
            'requires': [requires], 'provides': provides,
            'cases': [{'input': {requires: x}, 'expect': {provides[-1]: x}} for x in ('a', 'b')],
        }), encoding='utf-8')
        ident = 'capability.absorbed-' + name
        entries[ident] = {'id': ident, 'last_proof_exit_code': 0}
    (root / 'capabilities/ledger.json').write_text(json.dumps({'capabilities': entries}), encoding='utf-8')


@contextmanager
def server(root):
    env = {k: v for k, v in os.environ.items() if not k.startswith('BLACKHOLE_')}
    env.update(PYTHONPATH=str(Path(service.__file__).resolve().parents[1]), PYTHONUTF8='1')
    cmd = [sys.executable, '-m', 'blackhole_agent.capability_service', 'serve',
           '--port', '0', '--max-inflight', '1', '--root', str(root)]
    with subprocess.Popen(cmd, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            ready = queue.Queue()
            threading.Thread(target=lambda: ready.put(proc.stdout.readline()), daemon=True).start()
            port = json.loads(ready.get(timeout=15))['listening']
            yield f'http://127.0.0.1:{port}'
        finally:
            proc.kill()
            proc.wait(timeout=10)


def solve(url, transport):
    body = {'initial_state': {'order': transport}, 'goal': ['delivered']}
    if transport == 'http':
        status, result, headers = service._http_request_ex('POST', url + '/solve', body,
                                                          headers={'Idempotency-Key': transport})
        return status, result.get('outcome', {}).get('delivered'), headers.get('idempotency-replayed') == 'true'
    rpc = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
        'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'ticket-desk', 'version': '1'},
    }}
    _, _, headers = service._http_request_ex('POST', url + '/mcp', rpc)
    call = {**rpc, 'id': 2, 'method': 'tools/call', 'params': {
        'name': 'solve_goal', 'arguments': body, '_meta': {'idempotencyKey': transport},
    }}
    status, reply, _ = service._http_request_ex('POST', url + '/mcp', call,
                                               headers={'Mcp-Session-Id': headers['mcp-session-id']})
    result = reply['result']
    if result['isError'] and result['content'][0]['text'].startswith('solve refused (429):'):
        status = 429
    value = result.get('structuredContent', {}).get('outcome', {}).get('delivered')
    return status, value, result.get('_meta', {}).get('idempotencyReplayed') is True


def effects(root, field, order):
    files = root.glob(f'.blackhole-agent/invocation-artifacts/*/{field}')
    return sorted(value for file in files if (value := file.read_text(encoding='utf-8')).startswith(order + '/'))


def main():
    observed = {}
    peer = AdmissionLimiter()
    peer.configure(1)
    with tempfile.TemporaryDirectory(prefix='ticket-desk-') as tmp, ThreadPoolExecutor(max_workers=1) as worker:
        root = Path(tmp)
        install(root)
        with server(root) as url:
            for transport in ('http', 'mcp'):
                row = observed[transport] = {}
                with peer.slot(root):
                    row['busy_status'] = solve(url, transport)[0]
                    row['issues_while_busy'] = effects(root, 'ticket', transport)
                # Hold the append journal so the first tool can issue a ticket but
                # the solver cannot start delivery until the independent peer contests its slot.
                with ExitStack() as competition:
                    with file_guard(journal_path(root)):
                        attempt = worker.submit(solve, url, transport)
                        deadline = time.monotonic() + 15
                        while not effects(root, 'ticket', transport):
                            if attempt.done() or time.monotonic() >= deadline:
                                raise RuntimeError(f'{transport} did not issue a ticket')
                            time.sleep(0.02)
                        deadline = time.monotonic() + 2
                        row['peer_admitted_between_steps'] = False
                        while time.monotonic() < deadline:
                            try:
                                competition.enter_context(peer.slot(root))
                            except AdmissionLimited:
                                time.sleep(0.02)
                            else:
                                row['peer_admitted_between_steps'] = True
                                break
                    row['first'] = attempt.result(timeout=20)
        with server(root) as replacement:
            for transport, row in observed.items():
                row['retry'] = solve(replacement, transport)
                with peer.slot(root):
                    row['saved_while_busy'] = solve(replacement, transport)
                row['issued'] = effects(root, 'ticket', transport)
                row['delivered'] = effects(root, 'delivered', transport)

    def settled(row):
        status, ticket, replayed = row['first']
        return (row['busy_status'] == 429 and row['issues_while_busy'] == []
                and not row['peer_admitted_between_steps'] and status == 200 and ticket and not replayed
                and row['retry'] == row['saved_while_busy'] == (200, ticket, True)
                and row['issued'] == row['delivered'] == [ticket])

    return {'passed': all(settled(row) for row in observed.values()), 'observed': observed}


if __name__ == '__main__':
    try:
        print(json.dumps(main()))
    except Exception as exc:
        print(json.dumps({'passed': False, 'observed': {'error': f'{type(exc).__name__}: {exc}'}}))
