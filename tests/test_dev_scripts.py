"""Dev-скрипты в scripts/ должны компилироваться (иначе ломается make smoke)."""

import py_compile
from pathlib import Path

import pytest

_SCRIPTS = sorted((Path(__file__).resolve().parent.parent / "scripts").glob("*.py"))


@pytest.mark.parametrize("path", _SCRIPTS, ids=lambda p: p.name)
def test_script_compiles(path: Path, tmp_path: Path) -> None:
    py_compile.compile(str(path), cfile=str(tmp_path / "out.pyc"), doraise=True)
