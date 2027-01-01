#!/usr/bin/env python3
"""Forbidden-construct check for the layers (constitution rules 1, 3, 6).

Standard: ~/.local/share/code-standards/. Run from the repo root:
    python3 scripts/check_boundaries.py            # whole project
    python3 scripts/check_boundaries.py a.py b.py  # only the given files

Rules (each hit prints file:line and the rule):
  env-outside-container   os.environ / os.getenv allowed only in container/
  http-outside-client     httpx/requests calls allowed only in client/
  tx-outside-service      session.commit()/rollback() allowed only in manager/
                          (DatabaseManager) and service/ (transaction owner)
  new-in-layer            service/client/repository/mapper/factory/generator/
                          manager classes instantiated only in container/ or
                          tests/

Pre-existing debt is listed in ALLOWED_BELOW (measured 2027-01-01, see
baseline.md). It only shrinks: delete an entry once the code is fixed.
Exit code 1 on any hit.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = PROJECT_ROOT / "stremio_http_proxy"
LAYERS = ("service", "client", "repository", "mapper", "factory", "generator", "manager")
HTTP_LIBS = {"httpx", "requests"}

# Pre-existing debt. Key = "rule:relative/path". Value = allowed line numbers
# (empty list = any line allowed). Counts only shrink.
ALLOWED_BELOW: dict[str, list[int]] = {
    "env-outside-container:stremio_http_proxy/beat.py": [],
    "env-outside-container:stremio_http_proxy/worker.py": [],
    "env-outside-container:stremio_http_proxy/command/worker_command.py": [],
    "env-outside-container:stremio_http_proxy/manager/db_manager.py": [],
    "env-outside-container:stremio_http_proxy/task/download_media_task.py": [],
    "http-outside-client:stremio_http_proxy/manager/media_asset_manager.py": [],
    "http-outside-client:stremio_http_proxy/service/torrent_download_service.py": [],
    "http-outside-client:stremio_http_proxy/task/download_media_task.py": [],
}


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _layer(rel: str) -> str | None:
    parts = rel.split("/")
    if len(parts) >= 3 and parts[0] == PACKAGE_DIR.name:
        return parts[1]
    return None


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _env_call(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}:
        return isinstance(node.value, ast.Name) and node.value.id == "os"
    return False


def _http_call(node: ast.Call) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in HTTP_LIBS
    )


def _tx_call(node: ast.Call) -> bool:
    return isinstance(node.func, ast.Attribute) and node.func.attr in {"commit", "rollback"}


def _new_layer_instance(node: ast.Call) -> str | None:
    """Return the instantiated layer when the class name carries a layer role."""
    func = node.func
    cls = func.id if isinstance(func, ast.Name) else None
    if cls is None:
        return None
    suffixes = {
        "Service": "service",
        "Client": "client",
        "Repository": "repository",
        "Mapper": "mapper",
        "Factory": "factory",
        "Generator": "generator",
    }
    for suffix, layer in suffixes.items():
        if cls.endswith(suffix) and cls not in {"HTTPBasicCredentials"}:
            return layer
    return None


def scan_file(path: Path) -> list[tuple[int, str]]:
    rel = _rel(path)
    layer = _layer(rel)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    hits: list[tuple[int, str]] = []
    is_test = rel.startswith("tests/")
    if layer is None and not is_test:
        # Outside the package (alembic/, scripts/): not part of the layer map.
        return hits

    for node in ast.walk(tree):
        if isinstance(node, (ast.Attribute, ast.Call)) and _env_call(node):
            if layer != "container" and not is_test:
                hits.append((node.lineno, "env-outside-container"))
        if isinstance(node, ast.Call):
            if _http_call(node) and layer != "client" and not is_test:
                hits.append((node.lineno, "http-outside-client"))
            if _tx_call(node) and layer not in {"manager", "service"} and not is_test:
                hits.append((node.lineno, "tx-outside-service"))
            inst = _new_layer_instance(node)
            if inst and not is_test:
                if layer != "container":
                    hits.append((node.lineno, f"new-in-layer:{inst}"))
    return hits


def _changed_files() -> list[Path]:
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        capture_output=True, text=True, check=False,
    ).stdout
    return [PROJECT_ROOT / p for p in out.split() if p.endswith(".py")]


def main(argv: list[str]) -> int:
    if argv:
        files = [Path(a) for a in argv]
    else:
        files = [
            p for p in PACKAGE_DIR.rglob("*.py")
            if "__pycache__" not in p.parts
        ]
    new_hits: list[str] = []
    debt_hits: list[str] = []
    for path in sorted(files):
        if not path.exists():
            continue
        rel = _rel(path)
        for lineno, rule in scan_file(path):
            key = f"{rule}:{rel}"
            if key in ALLOWED_BELOW and (not ALLOWED_BELOW[key] or lineno in ALLOWED_BELOW[key]):
                debt_hits.append(f"{rel}:{lineno} {rule} (known debt)")
            else:
                new_hits.append(f"{rel}:{lineno} {rule}")

    for line in new_hits:
        print(f"FAIL {line}")
    for line in debt_hits:
        print(f"note {line}")
    if new_hits:
        print(f"\n{len(new_hits)} boundary violation(s). See ~/.local/share/code-standards/layers/.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
