"""检查安装后的命令入口和命令行为。"""

import subprocess
import sys
from importlib.metadata import distribution

import pytest

from mei.cli import main


def test_console_entry_point(capsys):
    entry = distribution("mei").entry_points.select(group="console_scripts", name="mei")
    assert entry["mei"].load() is main
    assert main([]) == 0
    assert ".ghpkg" in capsys.readouterr().out


def test_module_entry_point(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "mei", "--version"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == f"mei {distribution('mei').version}"
    assert not result.stderr


@pytest.mark.parametrize(
    ("option", "code", "message"), [("--help", 0, "--version"), ("--unknown", 2, "--unknown")]
)
def test_help_and_invalid_options(option, code, message, capsys):
    with pytest.raises(SystemExit) as exc:
        main([option])
    captured = capsys.readouterr()
    assert exc.value.code == code
    assert message in (captured.out if code == 0 else captured.err)
