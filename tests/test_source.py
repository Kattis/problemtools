import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from problemtools.languages import Language
from problemtools.model.includes import LanguageIncludes
from problemtools.model.paths import relpath
from problemtools.model.program_files import ProgramFile, ProgramFiles
from problemtools.run import SourceCode


def test_concurrent_compiles_with_same_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    language = Language(
        'python',
        {
            'name': 'Python',
            'priority': 1,
            'files': '*.py',
            'compile': 'python3 -m py_compile "{mainfile}"',
            'run': 'python3 "{mainfile}"',
        },
    )
    name = 'fft.py'
    programs = []
    for verdict in ('accepted', 'wrong_answer'):
        source = ProgramFile(relpath(Path(name)), f'print("{verdict}")'.encode(), False)
        programs.append(SourceCode(name, ProgramFiles([source]), language, LanguageIncludes()))

    # Both workers must reach directory creation before either can claim the name.
    barrier = Barrier(2, timeout=5)
    mkdir = Path.mkdir

    def concurrent_mkdir(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        if path == tmp_path / name and not exist_ok:
            barrier.wait()
        mkdir(path, mode, parents, exist_ok)

    monkeypatch.setattr(Path, 'mkdir', concurrent_mkdir)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda program: program.compile(tmp_path), programs))

    for result, expected in zip(results, ('accepted', 'wrong_answer'), strict=True):
        assert result.executable is not None, result.errmsg
        assert subprocess.check_output(result.executable.get_runcmd(), text=True).strip() == expected
