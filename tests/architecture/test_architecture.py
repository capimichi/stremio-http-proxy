"""Architecture tests for stremio_http_proxy.

Standard: ~/.local/share/code-standards/ (constitution rules 1, 3, 9;
stacks/python.md). Standard library only: inspects the import graph and the
source for constructs the layer map forbids.

Pre-existing debt is listed in the ALLOWED_* sets (measured 2027-01-01, see
baseline.md). The sets are ratchets: a test fails when a NEW violation appears
or when an allowed entry is no longer needed (remove stale entries).
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT_PACKAGE = "stremio_http_proxy"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = PROJECT_ROOT / ROOT_PACKAGE

ENTRY_POINTS = {"controller", "command", "task"}
# Top-level modules that are entry points / process roots (not layers).
PROCESS_MODULES = {"api", "cli", "worker", "beat"}

# (source layer) -> forbidden target layers.
FORBIDDEN_EDGES: dict[str, set[str]] = {
    "mapper": {"repository", "client", "manager", "service"},
    "repository": {"client", "service", "controller", "command", "task"},
    "client": {"repository", "service", "entity", "manager", "controller", "command", "task"},
    "factory": {"repository", "client", "manager", "service"},
    "generator": {"repository", "client", "manager", "service"},
    "helper": {"repository", "client", "manager", "service"},
    # Services queue work through the injected JobQueueManager (manager/), never
    # by importing a task module. A task executes what the broker delivered and
    # never calls or enqueues another task (it may still use task/abstract_task).
    "service": {"controller", "command", "task"},
}

QUEUE_FRAMEWORK = {"celery", "kombu"}
QUEUE_FRAMEWORK_LAYERS = {"task", "manager", "container"}

# --- Baseline debt (2027-01-01). Only shrinks. ---
ALLOWED_LAYER_EDGES: set[tuple[str, str]] = {
    # client depending on RedisCacheManager (upstream cache decorator)
    ("stremio_http_proxy.client.upstream_cached_client", "stremio_http_proxy.manager.redis_cache_manager"),
}
ALLOWED_ENTRY_POINT_IMPORTS: set[tuple[str, str]] = {
    ("stremio_http_proxy.controller.browser_controller", "stremio_http_proxy.manager.jinja_manager"),
    ("stremio_http_proxy.controller.browser_controller", "stremio_http_proxy.repository.media_item_repository"),
    ("stremio_http_proxy.controller.browser_controller", "stremio_http_proxy.repository.media_repository"),
    ("stremio_http_proxy.controller.dashboard_controller", "stremio_http_proxy.manager.jinja_manager"),
    ("stremio_http_proxy.controller.playback_controller", "stremio_http_proxy.client.torrserver_client"),
    ("stremio_http_proxy.controller.playback_controller", "stremio_http_proxy.repository.playback_history_repository"),
    ("stremio_http_proxy.task.cleanup_cache_task", "stremio_http_proxy.manager.cache_manager"),
    ("stremio_http_proxy.task.download_media_task", "stremio_http_proxy.client.torrserver_client"),
    ("stremio_http_proxy.task.download_media_task", "stremio_http_proxy.manager.cache_manager"),
    ("stremio_http_proxy.task.download_media_task", "stremio_http_proxy.manager.redis_cache_manager"),
    ("stremio_http_proxy.task.optimize_media_task", "stremio_http_proxy.manager.cache_manager"),
    ("stremio_http_proxy.task.optimize_media_task", "stremio_http_proxy.manager.redis_cache_manager"),
    ("stremio_http_proxy.task.qbittorrent_sync_task", "stremio_http_proxy.manager.redis_cache_manager"),
}
ALLOWED_ENV_READERS: set[str] = {
    "stremio_http_proxy.command.worker_command",
    "stremio_http_proxy.manager.db_manager",
    "stremio_http_proxy.task.download_media_task",
}


def _module_name(path: Path) -> str:
    rel = path.relative_to(PROJECT_ROOT).with_suffix("")
    return ".".join(rel.parts)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def _layer(module: str) -> str | None:
    parts = module.split(".")
    if len(parts) >= 2 and parts[0] == ROOT_PACKAGE:
        return parts[1]
    return None


def _is_process_module(module: str) -> bool:
    parts = module.split(".")
    return parts[0] == ROOT_PACKAGE and len(parts) == 2 and parts[1] in PROCESS_MODULES


def _all_modules() -> dict[str, Path]:
    return {
        _module_name(p): p
        for p in PACKAGE_DIR.rglob("*.py")
        if p.name != "__init__.py" and "__pycache__" not in p.parts
    }


def _layer_violations() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    violations: set[tuple[str, str]] = set()
    needed: set[tuple[str, str]] = set()
    for module, path in _all_modules().items():
        source_layer = _layer(module)
        if source_layer not in FORBIDDEN_EDGES:
            continue
        for imported in _imports(path):
            target_layer = _layer(imported)
            if source_layer == "task" and _is_task_task_edge(module, imported):
                violations.add((module, imported))
                if (module, imported) in ALLOWED_LAYER_EDGES:
                    needed.add((module, imported))
                continue
            forbidden = target_layer in FORBIDDEN_EDGES[source_layer] or (
                source_layer == "service" and _is_process_module(imported)
            )
            if forbidden:
                violations.add((module, imported))
                if (module, imported) in ALLOWED_LAYER_EDGES:
                    needed.add((module, imported))
    return violations, needed


def _is_task_task_edge(module: str, imported: str) -> bool:
    """A task module importing another task module (not pure base/shared helpers)."""
    if _layer(imported) != "task":
        return False
    leaf = imported.rsplit(".", 1)[-1]
    return leaf.endswith("_task") and leaf != module.rsplit(".", 1)[-1]


def test_forbidden_layer_edges() -> None:
    violations, known = _layer_violations()
    new = sorted(violations - {e for e in ALLOWED_LAYER_EDGES if e in known})
    assert not new, "New forbidden layer imports:\n" + "\n".join(f"  {a} -> {b}" for a, b in new)
    stale = sorted(ALLOWED_LAYER_EDGES - known)
    assert not stale, "Remove fixed entries from ALLOWED_LAYER_EDGES:\n" + "\n".join(
        f"  {a} -> {b}" for a, b in stale
    )


def _entry_point_violations() -> set[tuple[str, str]]:
    violations: set[tuple[str, str]] = set()
    for module, path in _all_modules().items():
        if _layer(module) not in ENTRY_POINTS:
            continue
        for imported in _imports(path):
            if _layer(imported) in {"repository", "client", "manager"}:
                violations.add((module, imported))
    return violations


def test_entry_points_do_not_import_persistence_or_network() -> None:
    violations = _entry_point_violations()
    new = sorted(violations - ALLOWED_ENTRY_POINT_IMPORTS)
    assert not new, "New entry-point imports of repository/client/manager:\n" + "\n".join(
        f"  {a} -> {b}" for a, b in new
    )
    stale = sorted(ALLOWED_ENTRY_POINT_IMPORTS - violations)
    assert not stale, "Remove fixed entries from ALLOWED_ENTRY_POINT_IMPORTS:\n" + "\n".join(
        f"  {a} -> {b}" for a, b in stale
    )


def test_no_import_cycles_between_services() -> None:
    graph: dict[str, set[str]] = {}
    for module, path in _all_modules().items():
        if _layer(module) != "service":
            continue
        graph[module] = {
            imp for imp in _imports(path) if imp.startswith(f"{ROOT_PACKAGE}.service")
        }

    cycles: list[str] = []
    visiting: list[str] = []
    visited: set[str] = set()

    def dfs(node: str) -> None:
        if node in visiting:
            cycles.append(" -> ".join([*visiting[visiting.index(node):], node]))
            return
        if node in visited:
            return
        visiting.append(node)
        for nxt in graph.get(node, ()):
            dfs(nxt)
        visiting.pop()
        visited.add(node)

    for node in graph:
        dfs(node)
    assert not cycles, "Service import cycles:\n" + "\n".join(cycles)


def test_queue_framework_only_in_queue_manager_tasks_and_roots() -> None:
    """celery/kombu only in manager/ (queue manager), task/, container/ and the
    worker/beat process roots; never in service/."""
    violations: list[str] = []
    for module, path in _all_modules().items():
        parts = module.split(".")
        layer = parts[1] if len(parts) >= 2 else None
        allowed = layer in QUEUE_FRAMEWORK_LAYERS or _is_process_module(module)
        if allowed:
            continue
        for imported in _imports(path):
            if imported.split(".")[0] in QUEUE_FRAMEWORK:
                violations.append(f"{module} -> {imported}")
    assert not violations, "Queue framework imports outside allowed modules:\n" + "\n".join(
        sorted(violations)
    )


def test_task_package_init_stays_empty() -> None:
    """Importing task_names must never run task code or bind the queue framework."""
    init = PACKAGE_DIR / "task" / "__init__.py"
    if not init.exists():
        return
    tree = ast.parse(init.read_text(encoding="utf-8"))
    body = [
        node for node in tree.body
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
    ]
    assert not body, "task/__init__.py must stay empty (only an optional docstring)"


def test_no_env_reads_outside_container() -> None:
    """os.environ / os.getenv allowed only in container/ (composition root)."""
    violations: set[str] = set()
    for module, path in _all_modules().items():
        if _layer(module) == "container":
            continue
        source = path.read_text(encoding="utf-8")
        if "os.environ" in source or "os.getenv" in source:
            violations.add(module)
    new = sorted(violations - ALLOWED_ENV_READERS)
    assert not new, "New env reads outside the composition root:\n" + "\n".join(new)
    stale = sorted(ALLOWED_ENV_READERS - violations)
    assert not stale, "Remove fixed entries from ALLOWED_ENV_READERS:\n" + "\n".join(stale)
