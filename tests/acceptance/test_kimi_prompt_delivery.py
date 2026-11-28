"""Exercise native Kimi prompt delivery against a passive Node option parser."""

import json
import tempfile
from pathlib import Path

from blackhole_agent.kernels.kimi_cli import KimiCliConfig, KimiCliKernel

MODEL = "local-fixture"
RECEIVER = """
import {writeFileSync} from 'node:fs';
import {parseArgs} from 'node:util';
const string = {type: 'string'};
const {values} = parseArgs({options: {prompt: string, model: string, session: string, 'output-format': string}});
writeFileSync('received.bin', values.prompt, 'utf8');
const receipt = {
    model: values.model, format: values['output-format'], session: values.session ?? null,
    inline: process.report.getReport().header.commandLine.some(arg => arg.includes(values.prompt)),
    excerpt: Array.from(values.prompt).slice(-5).join('')
};
console.log(JSON.stringify({role: 'assistant', content: JSON.stringify(receipt)}));
console.log(JSON.stringify({role: 'meta', type: 'session.resume_hint',
    session_id: values.session ?? 'session-' + Buffer.byteLength(values.prompt)}));
"""


def receive(root, shim, task, session, inline):
    received = root / "received.bin"
    received.unlink(missing_ok=True)
    config = KimiCliConfig(kimi_bin=str(shim), model=MODEL, resume_session_id=session)
    expected = task.encode("utf-8")
    try:
        result = KimiCliKernel(config).run(task, cwd=root, output_dir=root / "task records # 文", timeout_seconds=15)
        receipt = json.loads(result.last_message)
        actual = received.read_bytes()
        exact = actual == expected and result.task_path.read_bytes() == expected
    except (OSError, RuntimeError, ValueError) as exc:
        return False, {"error": str(exc)[:200]}
    wanted = dict(model=MODEL, format="stream-json", session=session, inline=inline, excerpt=task[-5:])
    passed = exact and receipt == wanted and result.session_id == (session or f"session-{len(expected)}")
    return passed, dict(**receipt, returned_session=result.session_id, received_bytes=len(actual), exact=exact)


def observe(root):
    shim = root / "kimi.CMD"
    shim.write_text("@echo off\n", encoding="ascii")
    shim.chmod(0o755)
    entry = root / "node_modules/@moonshot-ai/kimi-code/dist/main.mjs"
    entry.parent.mkdir(parents=True)
    entry.write_text(RECEIVER, encoding="utf-8")
    inline_ok, short = receive(root, shim, "x" * 12000, None, True)
    fresh_task = ("  任务 & % | \"'\\ \r\nnext\n" * 3000) + "  "
    fresh_ok, fresh = receive(root, shim, fresh_task, None, False)
    # Small enough in Python characters, too long in Windows UTF-16 units.
    session = fresh.get("returned_session", "previous-session")
    resume_ok, resumed = receive(root, shim, "🌘" * 17000 + "\n结\u2028束", session, False)
    return inline_ok and fresh_ok and resume_ok, dict(inline=short, fresh=fresh, resumed=resumed)


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="kimi-prompt-") as tmp:
            passed, observed = observe(Path(tmp))
    except Exception as error:
        passed, observed = False, {"error": str(error)[:240]}
    print(json.dumps({"passed": passed, "observed": observed}))
