"""`README.md` stays true about the layout (AGENTS.md: "Keep `README.md` short and true"): it names every module of the package and every committed file or directory at the root. It reads the committed entries with `git ls-files`, so it runs from a checkout."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
# Files every repository holds, which the layout need not describe.
UNDESCRIBED = {".gitignore", "AGENTS.md", "README.md", "pyproject.toml", "uv.lock"}


def test_the_readme_names_every_module_of_the_package():
    modules = [path for path in sorted((ROOT / "src" / "agentkit").rglob("*.py")) if path.name != "__init__.py"]
    assert modules
    assert [path.name for path in modules if f"`{path.name}`" not in README] == []


def test_the_layout_names_every_committed_entry_at_the_root():
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files"], check=True, capture_output=True, text=True).stdout.split()
    entries = sorted({name.split("/", 1)[0] for name in tracked} - UNDESCRIBED)
    named = [entry for entry in entries if f"`{entry}`" in README or f"`{entry}/" in README]
    assert sorted(set(entries) - set(named)) == []
