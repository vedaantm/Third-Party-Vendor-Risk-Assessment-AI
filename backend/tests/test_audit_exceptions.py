"""The advisories `make audit` ignores must stay unreachable and documented.

docs/security/audit-exceptions.md says why each ignored ID cannot be reached.
These tests fail when the code stops matching those reasons: Chroma opened
over HTTP instead of in-process, orjson or langsmith imported by the app, or
LangSmith tracing switched on in settings or committed config.

They read source files and do not import the app, so no store is opened.
"""

import ast
import pathlib
import re

BACKEND = pathlib.Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
MAKEFILE = REPO / "Makefile"
EXCEPTIONS_DOC = REPO / "docs" / "security" / "audit-exceptions.md"
RAG_SERVICE = BACKEND / "app" / "services" / "rag_service.py"

# Environment variables that turn LangSmith tracing on
TRACING_VARS = re.compile(r"\b(LANGSMITH_TRACING\w*|LANGCHAIN_TRACING\w*)\b")


def _app_sources() -> list[pathlib.Path]:
    return sorted((BACKEND / "app").rglob("*.py")) + [BACKEND / "main_api.py"]


def _imported_modules(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    return names


def _attribute_names(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.ImportFrom):
            found.update(alias.name for alias in node.names)
    return found


def test_ignored_ids_match_the_exceptions_table():
    ignored = set(
        re.findall(r"--ignore-vuln (\S+)", MAKEFILE.read_text(encoding="utf-8"))
    )
    rows = re.findall(
        r"^\| [^|]+ \| (\S+) \|",
        EXCEPTIONS_DOC.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    documented = {row for row in rows if row not in {"ID", "---"}}
    assert ignored, "no --ignore-vuln flags found in the Makefile"
    assert ignored == documented


def test_rag_service_uses_chroma_in_process():
    tree = ast.parse(RAG_SERVICE.read_text(encoding="utf-8"))
    calls = {
        f"{node.func.value.id}.{node.func.attr}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
    }
    assert "chromadb.PersistentClient" in calls


def test_no_chroma_http_client_anywhere():
    http_clients = {"HttpClient", "AsyncHttpClient", "CloudClient"}
    offenders = {
        str(path.relative_to(BACKEND)): sorted(_attribute_names(path) & http_clients)
        for path in _app_sources()
        if _attribute_names(path) & http_clients
    }
    assert offenders == {}


def test_app_never_imports_orjson_or_langsmith():
    offenders = {
        str(path.relative_to(BACKEND)): sorted(
            _imported_modules(path) & {"orjson", "langsmith"}
        )
        for path in _app_sources()
        if _imported_modules(path) & {"orjson", "langsmith"}
    }
    assert offenders == {}


def test_settings_have_no_tracing_switch():
    tree = ast.parse((BACKEND / "app" / "settings.py").read_text(encoding="utf-8"))
    settings_cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "Settings"
    )
    fields = {
        node.target.id
        for node in settings_cls.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    assert fields, "Settings fields not found"
    assert {
        f for f in fields if re.search(r"langsmith|langchain|tracing", f, re.IGNORECASE)
    } == set()


def test_committed_config_does_not_enable_tracing():
    config = [
        REPO / "docker-compose.yml",
        BACKEND / ".env.example",
        BACKEND / "Dockerfile",
        *sorted((REPO / ".github" / "workflows").glob("*.yml")),
    ]
    offenders = {
        str(path.relative_to(REPO)): TRACING_VARS.findall(
            path.read_text(encoding="utf-8")
        )
        for path in config
        if TRACING_VARS.search(path.read_text(encoding="utf-8"))
    }
    assert offenders == {}
