"""A Kimi timeout stops the inherited-pipe writer and retains its session ID."""

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SESSION = "probe-session-kernel-turn-ownership"


def fake_cli():
    print(json.dumps({"role": "meta", "type": "session.resume_hint", "session_id": SESSION}), flush=True)
    subprocess.Popen([sys.executable, __file__, "writer"])
    time.sleep(25)


def writer():
    heartbeat = Path("heartbeat.log")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        with heartbeat.open("a", encoding="utf-8") as handle:
            handle.write("beat\n")
        time.sleep(0.2)


def observe(root):
    from blackhole_agent.kernels.kimi_cli import KimiCliConfig, KimiCliKernel

    kernel = KimiCliKernel(KimiCliConfig(kimi_bin=sys.executable, extra_args=(__file__, "fake-cli")))
    output = root / "kernel-out"
    started = time.monotonic()
    timed_out = False
    try:
        kernel.run("probe task", cwd=root, output_dir=output, timeout_seconds=3)
    except TimeoutError:
        timed_out = True
    elapsed = time.monotonic() - started
    heartbeat = root / "heartbeat.log"
    before = heartbeat.stat().st_size if heartbeat.exists() else 0
    time.sleep(1)
    after = heartbeat.stat().st_size if heartbeat.exists() else 0
    receipt = output / "latest-kimi-run.json"
    session = json.loads(receipt.read_bytes())["session_id"] if receipt.exists() else ""
    return {"passed": timed_out and elapsed <= 14 and 0 < before == after and session == SESSION,
            "observed": {"timed_out": timed_out, "elapsed": round(elapsed, 2),
                         "heartbeat_bytes": [before, after], "session_id": session}}


if __name__ == "__main__":
    if sys.argv[1:2] == ["fake-cli"]:
        fake_cli()
    elif sys.argv[1:2] == ["writer"]:
        writer()
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="accept-kernel-turn-ownership-") as directory:
                result = observe(Path(directory))
        except (ImportError, OSError, RuntimeError) as error:
            result = {"passed": False, "observed": str(error)}
        print(json.dumps(result))
