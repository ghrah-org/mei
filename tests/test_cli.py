"""检查安装后的命令入口和命令行为。"""

import json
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


def test_standalone_manifest_does_not_import_toolchain(tmp_path):
    manifest = tmp_path / "component.toml"
    manifest.write_text(
        'kind = "component"\nschema = 3\nid = "demo"\nversion = "1.0.0"\n'
        'license = "mit OR apache-2.0"\n[artifacts.data]\nkind = "assets"\npath = "data"\n'
    )
    (tmp_path / "data").write_text("demo")
    code = (
        "import sys\n"
        "from mei.cli import main\n"
        "status = main(['metadata', '--component-manifest', 'component.toml'])\n"
        "assert 'ghrah_toolchain' not in sys.modules\n"
        "raise SystemExit(status)\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout)["data"]["license"] == "MIT OR Apache-2.0"
