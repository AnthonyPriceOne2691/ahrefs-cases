"""Правила проекта для обычного pytest без git и внешних скриптов.

Проверяем все файлы Python в обоих деревьях, включая новые файлы.
Для исходников продукта дополнительно проверяем сложность штатным Ruff
и сообщения исключений по правилу blind-error. Каждое нарушение содержит
путь и номер строки. Проверяемые исходники не исполняются.
"""

from __future__ import annotations

import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_PRODUCT = "src/ahrefs_cases"
_LIMITS = {_PRODUCT: 500, "tests": 1000}
_COMPLEXITY = ("C901", "PLR0911", "PLR0912", "PLR0913", "PLR0915")
_BLIND_ERROR = re.compile(
    r"raise\s+(?:Exception|BaseException)\("
    r"""|raise\s+[A-Za-z_]*(?:Error|Exception)\(["'][^"'{}\\]{0,24}["']\)"""
)
_FORBIDDEN = {"utils", "helpers", "common", "misc"}
_BROAD = {"Exception", "BaseException"}
_LOG_METHODS = {"debug", "info", "warning", "warn", "error", "critical", "exception", "log"}


def _broad(kind: ast.expr | None) -> bool:
    if kind is None:
        return True
    if isinstance(kind, ast.Tuple):
        return any(_broad(item) for item in kind.elts)
    if isinstance(kind, ast.Attribute):
        return kind.attr in _BROAD
    return isinstance(kind, ast.Name) and kind.id in _BROAD


def _imports_logging(statements: list[ast.stmt]) -> bool:
    modules = {
        alias.name.split(".")[0]
        for statement in statements
        if isinstance(statement, ast.Import)
        for alias in statement.names
    }
    modules.update(
        (statement.module or "").split(".")[0]
        for statement in statements
        if isinstance(statement, ast.ImportFrom)
    )
    return "logging" in modules


def _trace_call(call: ast.Call, printed_error: str | None) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        if func.id == "print" and printed_error:
            return any(
                isinstance(node, ast.Name) and node.id == printed_error
                for arg in call.args
                for node in ast.walk(arg)
            )
        return func.id in {"log", "log_error", "log_exception", "record_error", "capture_exception"}
    if not isinstance(func, ast.Attribute) or func.attr not in _LOG_METHODS:
        return False
    base = func.value
    if isinstance(base, ast.Call):
        return isinstance(base.func, ast.Attribute) and base.func.attr == "getLogger"
    name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
    if name == "warnings":
        return func.attr == "warn"
    return name.lower().rsplit("_", 1)[-1] in {"log", "logger", "logging"}


def _has_trace(handler: ast.ExceptHandler, has_logging: bool) -> bool:
    # Локальный импорт в другой функции не делает логгер доступным здесь.
    printed_error = None if has_logging or _imports_logging(handler.body) else handler.name
    pending: list[ast.AST] = list(handler.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, ast.Call) and _trace_call(node, printed_error):
            return True
        # Тело вложенной функции или чужого обработчика не объясняет эту ошибку.
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if not isinstance(node, ast.ExceptHandler):
            pending.extend(ast.iter_child_nodes(node))
    return False


def _has_own_marker(handler: ast.ExceptHandler, markers: set[int]) -> bool:
    """Пометка вложенного обработчика или функции относится только к ним."""
    end = handler.end_lineno or handler.lineno
    own = {line for line in markers if handler.lineno <= line <= end}
    if not own:
        return False
    scopes = (ast.ExceptHandler, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for node in ast.walk(handler):
        if node is handler or not isinstance(node, scopes):
            continue
        last = node.end_lineno or node.lineno
        own.difference_update(range(node.lineno, last + 1))
    return bool(own)


def _silent_lines(source: str, filename: str) -> list[int]:
    tree = ast.parse(source, filename=filename)
    handlers = [
        node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and _broad(node.type)
    ]
    if not handlers:
        return []
    markers = {
        token.start[0]
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT and "# silent-ok:" in token.string
    }
    has_logging = _imports_logging(tree.body)
    violations = []
    for handler in handlers:
        if _has_own_marker(handler, markers):
            continue
        if not _has_trace(handler, has_logging):
            violations.append(handler.lineno)
    return sorted(violations)


def _complexity_violations(root: Path, paths: list[Path]) -> list[str]:
    """Использовать те же правила и пороги Ruff для проекта и временных примеров."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--no-cache",
            "--output-format=json",
            "--config",
            str(_ROOT / "pyproject.toml"),
            "--config",
            "lint.ignore=[]",
            "--select",
            ",".join(_COMPLEXITY),
            "--",
            *(str(path.relative_to(root)) for path in paths),
        ],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    assert result.returncode in (0, 1), (
        f"Ruff завершился с кодом {result.returncode}: {result.stderr}"
    )
    findings = json.loads(result.stdout)
    assert isinstance(findings, list), "Ruff не вернул список диагностик"
    assert result.returncode == int(bool(findings)), "Код Ruff расходится с диагностикой"
    problems = []
    for finding in findings:
        name = Path(finding["filename"]).relative_to(root.resolve()).as_posix()
        line = finding["location"]["row"]
        code = finding["code"]
        problems.append(f"{name}:{line}: {code}")
    return sorted(problems)


def _blind_error_lines(source: str) -> list[int]:
    """Как в grep-гейте, ищем совпадения отдельно в каждой строке исходника."""
    lines = source.splitlines()
    return [number for number, line in enumerate(lines, start=1) if _BLIND_ERROR.search(line)]


def _violations(root: Path) -> list[str]:
    problems = []
    for folder, limit in _LIMITS.items():
        paths = sorted(path for path in (root / folder).rglob("*.py") if path.is_file())
        assert paths, f"{folder}:1: нет файлов Python для проверки"
        if folder == _PRODUCT:
            problems.extend(_complexity_violations(root, paths))
        for path in paths:
            name = path.relative_to(root).as_posix()
            source = path.read_text(encoding="utf-8-sig")
            if path.stem in _FORBIDDEN:
                problems.append(f"{name}:1: запрещённое имя модуля")
            lines = len(source.splitlines())
            if lines > limit:
                problems.append(f"{name}:{limit + 1}: {lines} строк при лимите {limit}")
            for line in _silent_lines(source, name):
                problems.append(f"{name}:{line}: широкий except без диагностики")
            if folder == _PRODUCT:
                for line in _blind_error_lines(source):
                    problems.append(f"{name}:{line}: blind-error")
    return problems


def test_project_rules() -> None:
    problems = _violations(_ROOT)
    assert not problems, "\n".join(problems)


def _put(root: Path, name: str, source: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_complexity_reports_each_rule_with_location(tmp_path: Path) -> None:
    samples = {
        "complexity": "def probe(x):\n" + "    if x:\n        run()\n" * 10,
        "returns": "def probe(x):\n" + "    if x:\n        return x\n" * 6 + "    return 0\n",
        "branches": "def probe(x):\n" + "    if x:\n        run()\n" * 13,
        "arguments": "def probe(a, b, c, d, e, f, g, h, i):\n    pass\n",
        "statements": "def probe():\n" + "    run()\n" * 51,
    }
    for name, source in samples.items():
        _put(tmp_path, f"{_PRODUCT}/nested/{name}.py", "\n" + source)
    _put(tmp_path, "tests/test_probe.py", samples["arguments"])
    assert _violations(tmp_path) == [
        f"{_PRODUCT}/nested/arguments.py:2: PLR0913",
        f"{_PRODUCT}/nested/branches.py:2: C901",
        f"{_PRODUCT}/nested/branches.py:2: PLR0912",
        f"{_PRODUCT}/nested/complexity.py:2: C901",
        f"{_PRODUCT}/nested/returns.py:2: PLR0911",
        f"{_PRODUCT}/nested/statements.py:2: PLR0915",
    ]


def test_complexity_accepts_project_limits(tmp_path: Path) -> None:
    source = (
        "def complexity(x):\n"
        + "    if x:\n        run()\n" * 9
        + "\ndef returns(x):\n"
        + "    if x:\n        return x\n" * 5
        + "    return 0\n"
        + "\ndef branches(x):\n"
        + "    if x:\n        run()\n    else:\n        stop()\n" * 6
        + "\ndef arguments(a, b, c, d, e, f, g, h):\n    pass\n"
        + "\ndef statements():\n"
        + "    run()\n" * 50
    )
    _put(tmp_path, f"{_PRODUCT}/nested/limits.py", source)
    _put(tmp_path, "tests/test_probe.py", "")
    assert _violations(tmp_path) == []


def test_blind_error_reports_only_product_lines(tmp_path: Path) -> None:
    name = f"{_PRODUCT}/nested/errors.py"
    source = (
        "def probe():\n"
        "    raise ValueError('INVALID_GAP')\n"
        "    raise RuntimeError('123456789012345678901234')\n"
        "    raise Exception(message)\n"
        "    raise BaseException()\n"
        '    raise CustomException("bad")\n'
    )
    _put(tmp_path, name, source)
    _put(tmp_path, "tests/test_probe.py", source)
    assert _violations(tmp_path) == [f"{name}:{line}: blind-error" for line in range(2, 7)]


def test_blind_error_accepts_context_and_structured_errors(tmp_path: Path) -> None:
    source = (
        "def probe():\n"
        "    raise ValueError('1234567890123456789012345')\n"
        "    raise ValueError('fit22.rank_thresholds: EMPTY_TABLE')\n"
        "    raise ValueError(f'{operation} failed')\n"
        "    raise FitCsvError(line, 'INVALID_GAP')\n"
        "    raise ValueError(message)\n"
        "    raise\n"
    )
    _put(tmp_path, f"{_PRODUCT}/nested/context.py", source)
    _put(tmp_path, "tests/test_probe.py", "")
    assert _violations(tmp_path) == []


def test_project_rules_detect_injected_file(tmp_path: Path) -> None:
    product = "src/ahrefs_cases/nested/report.py"
    test = "tests/nested/test_report.py"
    _put(tmp_path, product, "# строка\n" * 500)
    _put(tmp_path, test, "# строка\n" * 1000)
    assert _violations(tmp_path) == []

    _put(tmp_path, product, "# строка\n" * 500 + "pass")
    _put(tmp_path, test, "# строка\n" * 1001)
    bad_source = "try:\n    run()\nexcept Exception:\n    pass\n"
    _put(tmp_path, "src/ahrefs_cases/nested/utils.py", bad_source)
    assert _violations(tmp_path) == [
        "src/ahrefs_cases/nested/report.py:501: 501 строк при лимите 500",
        "src/ahrefs_cases/nested/utils.py:1: запрещённое имя модуля",
        "src/ahrefs_cases/nested/utils.py:3: широкий except без диагностики",
        "tests/nested/test_report.py:1001: 1001 строк при лимите 1000",
    ]


@pytest.mark.parametrize("name", ["utils", "helpers", "common", "misc"])
def test_forbidden_module_names_are_exact(tmp_path: Path, name: str) -> None:
    _put(tmp_path, f"src/ahrefs_cases/{name}.py", "")
    _put(tmp_path, f"tests/test_{name}.py", "")
    assert _violations(tmp_path) == [f"src/ahrefs_cases/{name}.py:1: запрещённое имя модуля"]


@pytest.mark.parametrize(
    "clause",
    [
        "except: pass",
        "except BaseException: pass",
        "except (ValueError, Exception): pass",
        "except builtins.Exception: pass",
        "except Exception as exc: print('ошибка')",
        "except Exception: catalog.info('запись')",
        "except Exception: session.logout()",
        "except Exception: session.login()",
        "except Exception: response.error_code()",
        "except Exception: catalog.error('запись')",
        "except Exception: note = '# silent-ok: строка'",
        "except Exception:\n    def later():\n        raise RuntimeError",
    ],
)
def test_silent_handler_is_reported(clause: str) -> None:
    assert _silent_lines(f"try:\n    run()\n{clause}\n", "probe.py") == [3]


@pytest.mark.parametrize(
    "clause",
    [
        "except ValueError: pass",
        "except Exception: raise",
        "except BaseException as exc: raise RuntimeError from exc",
        "except Exception: logger.exception('сбой')",
        "except Exception: self.audit_log.info('сбой')",
        "except Exception: LOG.critical('сбой')",
        "except Exception: logging.getLogger(__name__).warning('сбой')",
        "except Exception: warnings.warn('сбой')",
        "except Exception as exc: print(f'сбой {exc}')",
        "except Exception:  # silent-ok: необязательная операция\n    pass",
    ],
)
def test_specific_or_diagnosed_handler_is_allowed(clause: str) -> None:
    assert _silent_lines(f"try:\n    run()\n{clause}\n", "probe.py") == []


@pytest.mark.parametrize("inner", ["Exception", "ValueError"])
def test_nested_marker_does_not_hide_outer_handler(inner: str) -> None:
    source = (
        "try:\n"
        "    run()\n"
        "except Exception:\n"
        "    try:\n"
        "        cleanup()\n"
        f"    except {inner}:  # silent-ok: необязательная очистка\n"
        "        pass\n"
    )
    assert _silent_lines(source, "probe.py") == [3]


def test_outer_marker_does_not_hide_nested_handler() -> None:
    source = (
        "try:\n"
        "    run()\n"
        "except Exception:  # silent-ok: проба\n"
        "    try:\n"
        "        cleanup()\n"
        "    except Exception:\n"
        "        pass\n"
    )
    assert _silent_lines(source, "probe.py") == [6]


def test_marker_does_not_cover_next_handler() -> None:
    source = (
        "try:\n    run()\nexcept Exception:  # silent-ok: проба\n    pass\n"
        "try:\n    run()\nexcept Exception:\n    pass\n"
    )
    assert _silent_lines(source, "probe.py") == [7]


def test_empty_tree_cannot_pass(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="src/ahrefs_cases:1"):
        _violations(tmp_path)
    _put(tmp_path, "src/ahrefs_cases/report.py", "")
    with pytest.raises(AssertionError, match="tests:1"):
        _violations(tmp_path)
