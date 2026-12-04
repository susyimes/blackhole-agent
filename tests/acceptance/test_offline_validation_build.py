# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Build and run a relocated shipping application after its package index disappears."""

import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from runpy import run_path
from threading import Thread
from unittest.mock import patch

from blackhole_agent import validation_env
from blackhole_agent.unbound import reproduce_validation


class IndexHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def observe(root):
    helper = Path(validation_env.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    wheel = run_path(str(helper))["write_wheel"]
    index = root / "index"

    def publish(name, files, version="1"):
        folder = index / "simple" / name
        folder.mkdir(parents=True, exist_ok=True)
        wheel(folder / f"{name.replace('-', '_')}-{version}-py3-none-any.whl", name, version, files)

    backend = """import base64, hashlib
from zipfile import ZipFile, ZIP_STORED
from pathlib import Path
""" + inspect.getsource(wheel) + """
def get_requires_for_build_editable(config_settings=None):
    return ["build-units==1"]

def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    from build_units import UNITS
    info = "shipping_app-1.dist-info"
    name = "shipping_app-1-py3-none-any.whl"
    write_wheel(Path(wheel_directory) / name, "shipping-app", "1", {
        "shipping.pth": str(Path.cwd() / "src") + "\\n",
        "packing_rule.py": f"UNITS = {UNITS}",
        info + "/entry_points.txt": "[console_scripts]\\nship-order = shipping:main\\n",
    })
    return name

get_requires_for_build_wheel = get_requires_for_build_editable
build_wheel = build_editable
"""
    publish("shipping-backend", {"shipping_backend.py": backend})
    publish("build-units", {"build_units.py": "UNITS = 4"})
    publish("shipping-rate", {"shipping_rate.py": "RATE = 7"})
    publish("shipping-rate", {"shipping_rate.py": "RATE = 11"}, version="2")
    publish("shipping-dev", {"service_fee.py": "FEE = 2", "pytest.py": "", "ruff.py": "", "yaml.py": ""})
    donor, recipient = root / "donor", root / "customer checkout"
    (donor / "src").mkdir(parents=True)
    app = ("from pathlib import Path\nfrom shipping_rate import RATE\nfrom service_fee import FEE\n"
           "from packing_rule import UNITS\ndef main():\n    price = UNITS * RATE + FEE + 1\n"
           "    print(price)\n    with Path('orders').open('a') as log: print(price, file=log)\n")
    (donor / "src/shipping.py").write_text(app, encoding="utf-8")
    captured, delivered = root / "captured", root / "delivered"
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(IndexHandler, directory=str(index))) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/simple"
        env = {key: value for key, value in os.environ.items() if not key.startswith(("UV_", "PIP_", "PYTHON"))}
        env.update(UV_CACHE_DIR=str(root / "donor cache"), UV_PYTHON=sys.executable, UV_PYTHON_DOWNLOADS="never",
                   UV_HTTP_RETRIES="0", NO_PROXY="127.0.0.1", PYTHONUTF8="1",
                   PYTHONPATH=str(Path(validation_env.__file__).resolve().parents[1]))

        def run(*args):
            return subprocess.run(args, cwd=donor, env=env, capture_output=True, encoding="utf-8", timeout=35)

        manifest = ('[project]\nname="shipping-app"\nversion="1"\nrequires-python=">=3.10"\n'
                    'dependencies=["shipping-rate==1"]\n[project.optional-dependencies]\ndev=["shipping-dev==1"]\n'
                    '[build-system]\nrequires=["shipping-backend==1"]\nbuild-backend="shipping_backend"\n'
                    f'[[tool.uv.index]]\nname="shipping"\nurl="{url}"\ndefault=true\n')
        (donor / "pyproject.toml").write_text(manifest, encoding="utf-8")
        try:
            run("uv", "lock").check_returncode()
            original = run("uv", "run", "--locked", "--extra", "dev", "ship-order")
            original.check_returncode()
            runtime_cache = root / "runtime only"
            subprocess.run(["uv", "sync", "--locked", "--extra", "dev", "--no-install-project"], cwd=donor,
                           env={**env, "UV_CACHE_DIR": str(runtime_cache), "UV_PROJECT_ENVIRONMENT": str(root / "deps")},
                           capture_output=True, check=True, timeout=30)
            pack = run(sys.executable, "-m", "blackhole_agent.validation_env", ".", "--export-bundle", str(captured))
            lock, config = donor / "uv.lock", donor / "pyproject.toml"
            pinned = lock.read_bytes()
            upgraded_config = manifest.replace("shipping-rate==1", "shipping-rate==2")
            config.write_text(upgraded_config, encoding="utf-8")
            run("uv", "lock").check_returncode()
            upgraded_lock = lock.read_bytes()
            config.write_text(manifest, encoding="utf-8")
            lock.write_bytes(pinned)
        finally:
            server.shutdown()
            thread.join()
    (recipient / "src").mkdir(parents=True)
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy2(donor / name, recipient / name)
    (recipient / "src/shipping.py").write_text(app.replace("+ 1\n", "+ 11\n"), encoding="utf-8")
    if captured.is_dir():
        captured.rename(delivered)
    for disposable in (donor, index, root / "donor cache"):
        shutil.rmtree(disposable)

    env.update(UV_OFFLINE="1", UV_CACHE_DIR=str(root / "empty cache"), BLACKHOLE_VALIDATION_BUNDLE=str(delivered))
    command = "uv run --locked --extra dev ship-order"

    def replay():
        row, = reproduce_validation(recipient, ({"command": command, "exit_code": 0},), timeout=20)
        return row["reproduced_exit_code"], row["stdout_tail"].strip(), row.get("setup_error", "")

    with patch.dict(os.environ, env, clear=True):
        with patch.dict(os.environ, BLACKHOLE_VALIDATION_BUNDLE=""):
            with patch.dict(os.environ, UV_CACHE_DIR=str(runtime_cache)):
                missing_builder = replay()
            cold = replay()
        rebuilt = replay()
        native = [sys.executable, "-m", "blackhole_agent.validation_env", str(recipient), "--from-bundle",
                  str(delivered), "--run"]
        health_env = {**env, "UV_PROJECT_ENVIRONMENT": str(root / "health-venv")}
        health = subprocess.run([*native, "ship-order"], cwd=recipient, env=health_env,
                                capture_output=True, text=True, timeout=30)
        red = subprocess.run([*native, "python", "-c", "raise SystemExit(23)"], cwd=recipient, env=health_env,
                             capture_output=True, timeout=30)
        lock, config = recipient / "uv.lock", recipient / "pyproject.toml"
        config.write_text(upgraded_config, encoding="utf-8")
        lock.write_bytes(upgraded_lock)
        stale = replay()
        config.write_text(manifest, encoding="utf-8")
        lock.write_bytes(pinned)
        if delivered.is_dir():
            rate = next(delivered.rglob("shipping_rate.py"), None)
            if rate is None:
                raise ValueError("The exported shipping rate is missing")
            rate.chmod(0o600)
            rate.write_text("RATE = 99", encoding="utf-8")
        corrupt = replay()
    orders = recipient / "orders"
    seen = orders.read_text().splitlines() if orders.is_file() else []
    observed = {"donor_price": original.stdout.strip(), "cold_exit": cold[0], "runtime_only": missing_builder,
                "rebuilt": rebuilt, "health_command": [health.returncode, health.stdout.strip()], "red_exit": red.returncode,
                "mismatched_lock": stale, "damaged_bundle": corrupt, "orders": seen, "export_exit": pack.returncode}
    passed = (original.stdout.strip() == "31" and pack.returncode == 0 and cold[0] is None
              and missing_builder[0] is None and "shipping-backend" in missing_builder[2]
              and rebuilt == (0, "41", "") and observed["health_command"] == [0, "41"] and red.returncode == 23
              and stale[0] is None and "uv.lock" in stale[2] and corrupt[0] is None and "cache content" in corrupt[2]
              and seen == ["41", "41"] and lock.read_bytes() == pinned and pinned != upgraded_lock)
    return {"passed": passed, "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="bh-offline-") as directory:
        try:
            result = observe(Path(directory))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result = {"passed": False, "observed": {"error": str(error), "stderr": str(getattr(error, "stderr", ""))[-1000:]}}
        print(json.dumps(result))
