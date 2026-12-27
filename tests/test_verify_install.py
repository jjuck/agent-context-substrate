from pathlib import Path
import os
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify_install.py"
PACKAGE = "agent_context_substrate"
HOOK = "assets/codex_plugin/hooks/stop.py"
MANIFEST = "assets/codex_plugin/.codex-plugin/plugin.json"
UI = "assets/ui/index.html"


@pytest.fixture
def installed_package(tmp_path):
    checkout = tmp_path / "private-checkout"
    site = tmp_path / "private-site"
    dist_info = site / "agent_context_substrate-0.2.3.dist-info"
    dist_info.mkdir(parents=True)
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text(
        '[project]\nname = "agent-context-substrate"\nversion = "0.2.3"\nrequires-python = ">=3.11"\n'
        'license = "MIT"\n[project.scripts]\nagent-context-substrate = "agent_context_substrate.cli:main"\n',
        encoding="utf-8",
    )
    for root in (checkout / "src" / PACKAGE, site / PACKAGE):
        for name in ("__init__.py", "cli.py", HOOK, MANIFEST, UI):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: agent-context-substrate\nVersion: 0.2.3\n"
        "Requires-Python: >=3.11\nLicense-Expression: MIT\n",
        encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(
        "[console_scripts]\nagent-context-substrate = agent_context_substrate.cli:main\n", encoding="utf-8"
    )
    (dist_info / "WHEEL").write_text("Wheel-Version: 1.0\n", encoding="utf-8")
    (dist_info / "RECORD").write_text(
        "".join(f"{PACKAGE}/{name},,\n" for name in ("__init__.py", "cli.py", HOOK, MANIFEST, UI)),
        encoding="utf-8",
    )
    return checkout, site, dist_info


def _verify(checkout, *python_paths, args=()):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(checkout), *args],
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONPATH": os.pathsep.join(map(str, python_paths))},
        cwd=checkout.parent,
        capture_output=True,
        text=True,
        check=False,
    )


def test_verify_install_accepts_matching_wheel_with_runtime_bytecode(installed_package):
    checkout, site, _ = installed_package
    bytecode = site / PACKAGE / "__pycache__" / "cli.cpython-311.pyc"
    bytecode.parent.mkdir()
    bytecode.write_bytes(b"ignored runtime cache")
    result = _verify(checkout, site)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verified installed wheel metadata and 5 package files." in result.stdout


def test_installed_pytest_keeps_the_wheel_when_a_test_imports_from_src(installed_package):
    checkout, site, _ = installed_package
    test = checkout / "test_import.py"
    test.write_text(
        "import sys, pathlib\n"
        "sys.path.insert(0, str(pathlib.Path('src').resolve()))\n"
        "from agent_context_substrate import cli\n"
        "def test_import():\n"
        "    assert 'private-site' in pathlib.Path(cli.__file__).parts\n",
        encoding="utf-8",
    )
    result = _verify(checkout, site, args=("--pytest", "-q", "test_import.py"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "Verified installed module origins" in result.stdout


def test_installed_pytest_detects_a_submodule_loaded_outside_the_wheel(installed_package):
    checkout, site, _ = installed_package
    (checkout / "test_mixed.py").write_text(
        "import sys\n"
        "def test_mixed():\n"
        "    sys.modules['agent_context_substrate.injected'] = sys.modules[__name__]\n",
        encoding="utf-8",
    )
    result = _verify(checkout, site, args=("--pytest", "-q"))
    assert result.returncode == 1
    assert "1 passed" in result.stdout
    assert "outside the verified installation after pytest" in result.stdout


def test_verify_install_detects_stale_missing_and_unrecorded_assets(installed_package):
    checkout, site, dist_info = installed_package
    (site / PACKAGE / HOOK).write_bytes(b"# stale hook")
    (site / PACKAGE / UI).unlink()
    (site / PACKAGE / "old_module.py").touch()
    record = dist_info / "RECORD"
    record.write_text(record.read_text(encoding="utf-8").replace(f"{PACKAGE}/{MANIFEST},,\n", ""), encoding="utf-8")
    result = _verify(checkout, site)
    assert result.returncode == 1
    assert f"File differs from source: {HOOK}" in result.stdout
    assert f"Missing from installed files or metadata: {UI}" in result.stdout
    assert f"Missing from installed files or metadata: {MANIFEST}" in result.stdout
    assert "Unexpected installed package files: 1" in result.stdout
    assert str(checkout) not in result.stdout + result.stderr
    assert str(site) not in result.stdout + result.stderr


def test_verify_install_detects_editable_and_shadowed_import(installed_package):
    checkout, site, dist_info = installed_package
    (dist_info / "direct_url.json").write_text(
        '{"url": "file:///private-checkout", "dir_info": {"editable": true}}', encoding="utf-8"
    )
    result = _verify(checkout, checkout / "src", site)
    assert result.returncode == 1
    assert "A non-editable wheel installation is required." in result.stdout
    assert "The active Python import resolves outside the installed distribution." in result.stdout
    assert "private-checkout" not in result.stdout + result.stderr
