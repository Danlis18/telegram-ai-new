"""Architecture and repository guards that complement ruff and pytest in CI."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
MINIAPP = ROOT / "miniapp"
# Legacy identifiers allowed only where existing production data is migrated.
BRAND_ALLOWLIST = {"app/core/config.py", "app/db/migrations.py", "README.md"}
BRAND_RE = re.compile(r"sports[\s_-]?news", re.IGNORECASE)


def check_no_monkey_patching() -> list[str]:
    """Forbid assigning attributes on imported modules/classes (runtime patch layers)."""
    errors = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.update(alias.asname or alias.name for alias in node.names)
        for node in ast.walk(tree):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
            for target in targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id in imported
                    and not target.attr.isupper()  # documented library settings such as Image.MAX_IMAGE_PIXELS
                ):
                    errors.append(f"{path.relative_to(ROOT)}:{node.lineno} patches {target.value.id}.{target.attr}")
    return errors


def check_branding() -> list[str]:
    errors = []
    for path in [*APP.rglob("*.py"), *MINIAPP.iterdir(), ROOT / "README.md", ROOT / ".env.example", ROOT / "Dockerfile"]:
        rel = path.relative_to(ROOT).as_posix()
        if not path.is_file() or rel in BRAND_ALLOWLIST:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if BRAND_RE.search(line):
                errors.append(f"{rel}:{number} contains a hard-coded channel brand")
    return errors


def check_miniapp() -> list[str]:
    expected = {"index.html", "app.css", "app.js"}
    actual = {p.name for p in MINIAPP.iterdir() if p.is_file()}
    errors = [f"unexpected Mini App file: {name}" for name in sorted(actual - expected)]
    errors += [f"missing Mini App file: {name}" for name in sorted(expected - actual)]
    if "{{v}}" not in (MINIAPP / "index.html").read_text(encoding="utf-8"):
        errors.append("miniapp/index.html must reference assets with ?v={{v}} for cache busting")
    return errors


def check_repository() -> list[str]:
    errors = []
    for path in ROOT.rglob("*"):
        rel = path.relative_to(ROOT)
        if not path.is_file() or {".git", ".venv", "venv", "node_modules"} & set(rel.parts):
            continue
        if path.name == ".env" or path.suffix.lower() in {".session", ".sqlite", ".sqlite3", ".db"}:
            errors.append(f"runtime artifact must not be committed: {rel}")
    for number, raw in enumerate((ROOT / ".env.example").read_text(encoding="utf-8").splitlines(), 1):
        key, _, value = raw.strip().partition("=")
        if key.endswith(("TOKEN", "KEY", "HASH", "PASSWORD", "SECRET")) and value.strip():
            errors.append(f".env.example:{number} must not contain a value for {key}")
    if 'CMD ["python", "-m", "app"]' not in (ROOT / "Dockerfile").read_text(encoding="utf-8"):
        errors.append("Dockerfile must start the app with python -m app")
    return errors


def main() -> int:
    groups = {
        "No runtime monkey-patching": check_no_monkey_patching(),
        "No hard-coded channel brand": check_branding(),
        "Mini App assets": check_miniapp(),
        "Repository hygiene": check_repository(),
    }
    failed = False
    for name, errors in groups.items():
        print(f"{'FAIL' if errors else 'OK  '} {name}")
        for error in errors:
            print(f"     - {error}")
        failed = failed or bool(errors)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
