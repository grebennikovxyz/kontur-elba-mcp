"""Build a reproducible, single-plugin ZIP from the public runtime files."""
import hashlib
import json
from pathlib import Path
import zipfile


PROJECT = Path(__file__).resolve().parents[1]
FILES = (
    ".codex-plugin/plugin.json", "api.py", "bank_accounts.py", "card_file.py", "choices.py", "data/requests.json",
    "cabinet.py", "invoice.py", "ledger.py", "m2.py", "m2_print.py", "parties.py", "mcp.json", "mcp_skills.py", "mcp_tasks.py", "onboarding.py",
    "payment.py", "plugin.json", "pyproject.toml", "registry.py", "browser_pairing.py", "connect_browser.py", "plugin_catalog.py", "server.py",
    "skills/elba-documents/SKILL.md", "uv.lock", "workflow.py",
)


def build():
    source = PROJECT / "elba"
    manifest = json.loads((source / "plugin.json").read_bytes())
    compatibility = json.loads((source / ".codex-plugin/plugin.json").read_bytes())
    if (manifest["name"], manifest["version"]) != (compatibility["name"], compatibility["version"]):
        raise ValueError("Inconsistent plugin manifests")
    target = PROJECT / "dist" / f"{manifest['name']}-{manifest['version']}.zip"
    target.parent.mkdir(exist_ok=True)
    payload = {name: (source / name).read_text(encoding="utf-8").encode("utf-8") for name in FILES}
    with zipfile.ZipFile(target, "w") as archive:
        for name, data in payload.items():
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(target) as archive:
        assert archive.testzip() is None and archive.namelist() == list(FILES)
        assert all(archive.read(name) == data for name, data in payload.items())
    print(target.name, hashlib.sha256(target.read_bytes()).hexdigest())


if __name__ == "__main__":
    build()
