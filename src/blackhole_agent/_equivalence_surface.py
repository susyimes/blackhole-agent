"""Standalone API observer. Load its inspection tools before adding the checkout to sys.path."""

import hashlib
import importlib
import inspect
import json
import re
import sys
from importlib.machinery import PathFinder
from pathlib import Path
from typing import Any


def digest(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _surface_entry(name: str, value: Any) -> list[Any]:
    if inspect.ismodule(value):
        return [name, "module"]
    if inspect.isclass(value):
        return [name, "class"]
    if inspect.isroutine(value) or callable(value):
        try:
            signature = str(inspect.signature(value))
        except (TypeError, ValueError):
            signature = ""
        return [name, "callable", re.sub(r" at 0x[0-9A-Fa-f]+", " at 0x…", signature)]
    if value is None or isinstance(value, (str, int, float, bool)):
        return [name, "data", json.dumps(value, sort_keys=True)]
    return [name, "data"]


def _from_checkout(name: str, roots: tuple[Path, Path]) -> bool:
    # A synthesized module can have no file of its own. Use its owning package.
    top = name.partition(".")[0]
    while name:
        spec = sys.modules[name].__spec__
        if spec:
            locations = [spec.origin] if spec.has_location else spec.submodule_search_locations
            if locations:
                paths = [Path(location).resolve() for location in locations]
                return any(path.parent == root or path.is_relative_to(root / top) for path in paths for root in roots)
        name = name.rpartition(".")[0]
    return False


def main() -> None:
    request = json.load(sys.stdin)
    output = Path(sys.argv[1])
    if "libraries" in request:
        sys.prefix, sys.exec_prefix = request["prefix"], request["exec_prefix"]
        sys.path.extend(request["libraries"])
    roots = (Path.cwd() / "src", Path.cwd())
    paths = list(map(str, roots))
    # Even this worker imports modules such as json and hashlib. A local module
    # with the same name must get normal source-path precedence in the observed app.
    loaded = sys.modules.copy()
    shadowed = {name for name, module in loaded.items() if "." not in name
                and (spec := getattr(module, "__spec__", None)) and spec.origin not in {"built-in", "frozen"}
                and PathFinder.find_spec(name, paths) is not None}
    for name in loaded:
        if name.partition(".")[0] in shadowed:
            del sys.modules[name]
    sys.path[:0] = paths
    # -B alone still reads timestamp-valid bytecode left by a previous version.
    sys.dont_write_bytecode = True
    sys.pycache_prefix = str(output.parent / "pycache")
    surfaces, local = {}, []
    for name in request["modules"]:
        module = importlib.import_module(name)
        entries = sorted(_surface_entry(key, value) for key, value in vars(module).items()
                         if not (key.startswith("__") and key.endswith("__"))
                         and (request.get("include_private", True) or not key.startswith("_")))
        surfaces[name] = digest(entries)
        if _from_checkout(name, roots):
            local.append(name)
    output.write_text(json.dumps({"surfaces": surfaces, "checkout_modules": sorted(set(local))}), encoding="ascii")


if __name__ == "__main__":
    main()
