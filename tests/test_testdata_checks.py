from pathlib import Path

import pytest

from problemtools.checks.testdata import _check_answer_precision
from problemtools.metadata import load_metadata
from problemtools.model import load_files, load_testdata
from tests.conftest import RecordingDiagnostics


@pytest.mark.parametrize(
    'flags, answer, warns',
    [
        ('float_absolute_tolerance 0.1', '9007199254740993 9007199254740995', True),
        ('float_absolute_tolerance 1e-8', '1.00000000000000001e10', True),
        ('float_absolute_tolerance 0.1', '9007199254740992', False),
        ('float_absolute_tolerance 1', '9007199254740993', False),
        ('float_absolute_tolerance 1e-9', '0.1', False),
        ('float_tolerance 1e-9', '9007199254740993', False),
        ('float_absolute_tolerance 0.1 float_relative_tolerance 1e-9', '9007199254740993', False),
        ('float_absolute_tolerance 0.1', 'nan inf 9_007199254740993', False),
        ('float_absolute_tolerance', '9007199254740993', False),
        ('', '9007199254740993', False),
    ],
)
def test_answer_precision(tmp_path: Path, flags: str, answer: str, warns: bool) -> None:
    (tmp_path / 'problem.yaml').write_text('name: Test\n')
    group = tmp_path / 'data' / 'secret'
    group.mkdir(parents=True)
    (group / 'testdata.yaml').write_text(f'output_validator_flags: "{flags}"\n')
    (group / 'case.in').write_text('1\n')
    (group / 'case.ans').write_text(f'Label\n{answer}\n')
    data = load_testdata(load_files(tmp_path), load_metadata(tmp_path))
    diag = RecordingDiagnostics()
    _check_answer_precision(data.get_all_testcases()[0], diag)
    if warns:
        assert diag.warnings == 1
        assert 'secret/case' in diag.messages[0][1]
        assert 'line 2' in diag.messages[0][1]
    else:
        assert not diag.messages
