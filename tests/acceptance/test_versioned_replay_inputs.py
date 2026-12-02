# replay-input: tests/acceptance/test_promotion_locked_dependencies.py
"""Compare replayed invoice translations with receipts rendered in detached Git checkouts."""

import json
import runpy
import tempfile
from pathlib import Path

from blackhole_agent import behavior_acceptance

PROBE = "tests/acceptance/invoice.py"
CATALOG = "locales/[fr]/labels.json"
TEMPLATE = "forms/invoice [plain].txt"
APPLICATION = """from pathlib import Path
import json

root = Path(__file__).resolve().parents[1]

def receipt():
    catalog = root / 'locales' / '[fr]' / 'labels.json'
    form = root / 'forms' / 'invoice [plain].txt'
    labels = json.loads(catalog.read_text(encoding='utf-8')) if catalog.exists() else {}
    try:
        template = form.read_bytes().decode('utf-16') if form.exists() else '{status}'
    except UnicodeDecodeError:
        return 'Unreadable invoice form'
    return template.format(status=labels.get('paid', 'payment.status'))
"""
HEADERS = f"# replay-input: locales/[fr]\n# replay-input: {TEMPLATE}\n"
INVOICE_PROBE = """import json
from invoice import receipt

rendered = receipt()
print(json.dumps({'passed': rendered.rstrip('\\r\\n') == 'Facture réglée', 'observed': rendered}))
"""


def observe(scratch):
    helper = Path(behavior_acceptance.__file__).resolve().parents[2] / "tests/acceptance/test_promotion_locked_dependencies.py"
    fixture = runpy.run_path(str(helper))["PromotionFixture"](scratch, checkout="workspace")
    root, git, write, commit = fixture.repo, fixture.git, fixture.write, fixture.commit

    observed, checks = {}, []

    def check(name, revision, accepted, receipts, *, probe=PROBE, error=""):
        result = behavior_acceptance.replay_behavior_acceptance(root, revision, probe)
        outcomes = [result.get(side, {}).get("outcome", {}).get("observed") for side in ("baseline", "candidate")]
        row = dict(accepted=result["ok"], receipts=outcomes, error=result.get("error", ""))
        observed[name] = row
        checks.append(row["accepted"] == accepted and row["receipts"] == receipts and error in row["error"])
        return row

    write("src/invoice.py", APPLICATION.replace("decode('utf-16')", "decode('utf-8')"))
    write(PROBE, HEADERS + INVOICE_PROBE)
    write(".gitattributes", "*.json export-ignore\n")
    write("forms/.gitattributes", "*.txt text eol=crlf working-tree-encoding=UTF-16\n")
    (root / TEMPLATE).write_bytes("Facture {status}\r\n".encode("utf-16"))
    without_catalog = commit("invoice before localization")
    write(CATALOG, json.dumps({"paid": "réglée"}))
    broken = commit("reader assumes UTF-8")
    write("src/invoice.py", APPLICATION)
    settled = commit("settled invoice")
    write(CATALOG, json.dumps({"paid": "en attente"}))
    pending = commit("pending invoice")

    def reference_receipt(revision):
        reference = scratch / revision[:12]
        git("worktree", "add", "-q", "--detach", str(reference), revision)
        return runpy.run_path(str(reference / "src/invoice.py"))["receipt"]()

    unreadable, due, paid = [reference_receipt(revision) for revision in (broken, pending, settled)]
    observed["git_receipts"] = [unreadable, due, paid]
    checks.append(observed["git_receipts"] == ["Unreadable invoice form", "Facture en attente\r\n", "Facture réglée\r\n"])

    write("forms/.gitattributes", "*.txt -text\n")
    git("--literal-pathspecs", "add", "--renormalize", "--", TEMPLATE)
    write(CATALOG, json.dumps({"paid": "index"}))
    git("--literal-pathspecs", "add", CATALOG)
    write(CATALOG, json.dumps({"paid": "réglée"}))

    check("unchanged", settled, False, [paid, paid])
    check("changed", pending, True, [due, paid])
    check("repaired", broken, True, [unreadable, paid])
    check("missing_baseline", without_catalog, False, [None, None], error="locales/[fr]")
    plain = "tests/acceptance/no_inputs.py"
    write(plain, INVOICE_PROBE)
    check("undeclared", settled, False, ["payment.status", "payment.status"], probe=plain)
    (root / TEMPLATE).unlink()
    check("missing_candidate", pending, False, [None, None], error=TEMPLATE)
    observed["staged_label"] = json.loads(git("show", ":" + CATALOG))["paid"]
    checks.append(observed["staged_label"] == "index")
    lf = paid.replace("\r\n", "\n")
    exact = INVOICE_PROBE.replace("rendered.rstrip('\\r\\n') == 'Facture réglée'", f"rendered == {lf!r}")
    write(plain, HEADERS + exact)
    (root / TEMPLATE).write_bytes("Facture {status}\n".encode("utf-16"))

    for eol, expected in (("crlf", paid), ("lf", lf)):
        write("forms/.gitattributes", f"*.txt text eol={eol} working-tree-encoding=UTF-16\n")
        index = root / ".git/index"
        before = index.read_bytes()
        name = "delivery_" + eol
        verdict = check(name, pending, eol == "lf", [due, expected], probe=plain)
        untouched = before == index.read_bytes() and runpy.run_path(str(root / "src/invoice.py"))["receipt"]() == lf
        rendered = reference_receipt(commit(f"deliver {eol}"))
        observed[name] = [verdict, rendered, untouched]
        checks.append(untouched and rendered == expected)
    return {"passed": all(checks), "observed": observed}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="invoice-replay-") as scratch:
        print(json.dumps(observe(Path(scratch)), ensure_ascii=True))
