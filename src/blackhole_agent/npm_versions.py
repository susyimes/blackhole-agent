"""Select registry releases with the SemVer implementation distributed with npm."""

import json
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path


_NUMBER = r"(?:0|[1-9][0-9]*)"
_PRE_ID = rf"(?:{_NUMBER}|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)"
_PIN = re.compile(rf"[=v]?({_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-{_PRE_ID}(?:\.{_PRE_ID})*)?"
                  r"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?)")


def exact_version(requirement: str) -> str | None:
    match = _PIN.fullmatch(requirement.strip())
    return match[1] if match else None


_SELECT_VERSIONS = """
const semver = require('node:module').createRequire(process.argv[1])('semver');
const [selector, versions] = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const range = semver.validRange(selector);
const matches = range === null ? null : versions.filter(v => semver.valid(v) && semver.satisfies(v, range));
process.stdout.write(JSON.stringify(matches && matches.sort(semver.rcompare)));
"""


@lru_cache(maxsize=256)
def matching_versions(requirement: str, versions: tuple[str, ...]) -> tuple[str, ...] | None:
    """Return compatible releases, highest first. A non-range may be a registry tag."""
    if pin := exact_version(requirement):
        return (pin,) if pin in versions else ()
    npm = shutil.which("npm")
    if npm is None:
        raise ValueError("npm is required to resolve dependency ranges")
    launcher = Path(npm).resolve()
    try:
        # Unix npm is normally a symlink to npm-cli.js. Windows uses a sibling shim.
        cli = launcher if launcher.suffix == ".js" else launcher.parent / "node_modules/npm/bin/npm-cli.js"
        if not cli.is_file():
            prefix = subprocess.check_output([npm, "root", "--global"], text=True, timeout=15).strip()
            cli = Path(prefix) / "npm/bin/npm-cli.js"
        run = subprocess.run(["node", "-e", _SELECT_VERSIONS, str(cli)], text=True, encoding="utf-8",
                             input=json.dumps([requirement, versions]), capture_output=True, check=True, timeout=15)
        matches = json.loads(run.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError("cannot run the SemVer resolver supplied by npm") from error
    return None if matches is None else tuple(matches)
