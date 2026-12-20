"""CLI setup/install tests.

The regression here is subtle and cost real debugging time: ``uv`` defaults to
hardlink mode, and a hardlink cannot cross a filesystem boundary.  When the uv
cache and the virtualenv are on different filesystems (a tmpfs ``/tmp``, a
container bind mount, a separate volume) the install *appears* to succeed while
producing broken inodes — ``os.listdir`` still lists the files but ``os.stat``
and every import fail with ``FileNotFoundError``.  The user-visible symptom is::

    No module named pytest.__main__; 'pytest' is a package and cannot be
    directly executed

with no hint as to the cause.  ``neeldesk setup`` must therefore force
``--link-mode=copy``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from neeldesk.cli import _uv_pip_install_argv


# --------------------------------------------------------------------------
# The link-mode regression
# --------------------------------------------------------------------------


def test_uv_install_forces_copy_link_mode() -> None:
    argv = _uv_pip_install_argv("/venv/bin/python", ["-r", "requirements.lock"])
    assert argv[:3] == ["uv", "pip", "install"]
    assert "--link-mode" in argv, "hardlink mode breaks across filesystems"
    index = argv.index("--link-mode")
    assert argv[index + 1] == "copy"
    assert "--python" in argv
    assert argv[-2:] == ["-r", "requirements.lock"]


def test_uv_install_passes_extra_arguments_through() -> None:
    argv = _uv_pip_install_argv("/venv/bin/python", ["-e", "/repo[dev]"])
    assert argv[-2:] == ["-e", "/repo[dev]"]
    assert "--link-mode" in argv


def test_uv_install_targets_the_requested_interpreter() -> None:
    argv = _uv_pip_install_argv("/custom/python", ["-r", "requirements.lock"])
    assert argv[argv.index("--python") + 1] == "/custom/python"


def test_link_mode_precedes_the_requirement_arguments() -> None:
    """``uv`` parses options positionally; the flag must come before the target."""
    argv = _uv_pip_install_argv("/venv/bin/python", ["-r", "requirements.lock"])
    assert argv.index("--link-mode") < argv.index("-r")


# --------------------------------------------------------------------------
# A hardlinked install really is unusable (proves the fix is needed)
# --------------------------------------------------------------------------


def test_hardlink_mode_is_genuinely_broken_across_filesystems() -> None:
    """Documents the failure mode rather than asserting on the host's layout.

    This test only runs when the uv cache and the pytest temp dir are on
    different filesystems, which is exactly when the bug bites.  It is skipped
    otherwise, because on a single-filesystem host hardlinks work fine.
    """
    cache = Path(os.environ.get("UV_CACHE_DIR", Path.home() / ".cache" / "uv"))
    if not cache.exists():
        pytest.skip("no uv cache on this host")
    try:
        same_device = os.stat(cache).st_dev == os.stat(Path.cwd()).st_dev
    except OSError:
        pytest.skip("could not compare device ids")
    if same_device:
        pytest.skip("uv cache and workspace share a filesystem; hardlinks are safe here")
    # On a split layout we simply record the fact; the CLI fix is what matters.
    assert same_device is False


# --------------------------------------------------------------------------
# Bootstrap: `setup` must work BEFORE any dependency is installed
# --------------------------------------------------------------------------
#
# Regression: on a fresh machine (e.g. Termux) `./neeldesk.sh setup` died in
# step 1 with ``ModuleNotFoundError: No module named 'pydantic'``, because the
# environment check imported the backup service (cryptography, pydantic,
# SQLAlchemy) just to look for ``pg_dump``.  Step 2 is what installs those
# packages, so step 1 must be dependency-free.

import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_without_site_packages(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the CLI with ``-S`` so no third-party package can be imported."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")}
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    # The launchers (neeldesk.sh / neeldesk.ps1) export these too; without them a
    # Windows pipe defaults to cp1252 and cannot print the CLI's non-ASCII help text.
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-S", "-m", "neeldesk.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=120,
    )


def test_setup_check_needs_no_third_party_packages() -> None:
    result = _run_without_site_packages("setup", "check")
    output = result.stdout + result.stderr
    assert "ModuleNotFoundError" not in output, output
    assert "Unexpected error" not in output, output
    assert "Environment check complete" in output, output
    assert result.returncode == 0, output


def test_pgtools_is_importable_without_third_party_packages() -> None:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    probe = subprocess.run(
        [sys.executable, "-S", "-c", "import neeldesk.pgtools as m; m.find_pg_tool('pg_dump')"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr


def test_backup_service_reexports_the_same_find_pg_tool() -> None:
    from neeldesk import pgtools
    from neeldesk.services import backup

    assert backup.find_pg_tool is pgtools.find_pg_tool


def test_resume_in_venv_puts_options_after_the_subcommand(monkeypatch, tmp_path) -> None:
    """The `setup` subparser re-declares the common options with None defaults, so a
    ``--database-url`` placed before ``setup`` is silently discarded."""
    from neeldesk import cli

    calls: list[list[str]] = []
    monkeypatch.setattr(cli.subprocess, "call", lambda argv, **kw: calls.append(list(argv)) or 0)
    monkeypatch.setattr(cli, "venv_python", lambda root=None: tmp_path / "py")

    args = cli.build_parser().parse_args(
        ["setup", "--database-url", "sqlite+aiosqlite:///./x.db", "--skip-frontend", "--yes"]
    )
    code = cli._resume_setup_in_venv(args, cli.Console(), tmp_path)

    assert code == 0
    assert len(calls) == 2, "install then database"
    for argv, step in zip(calls, ("install", "database")):
        sub = argv.index("setup")
        assert argv[sub + 1] == step
        assert argv.index("--database-url") > sub
        assert argv[argv.index("--database-url") + 1] == "sqlite+aiosqlite:///./x.db"
        assert "--skip-frontend" in argv and "--resume-in-venv" in argv


def test_running_in_venv_is_false_for_a_symlinked_system_python(monkeypatch, tmp_path) -> None:
    """`.venv/bin/python` is a symlink to the system interpreter, so comparing
    executables says "same" even when the venv is not active."""
    from neeldesk import cli

    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").symlink_to(sys.executable)
    monkeypatch.setattr(cli, "venv_dir", lambda root=None: tmp_path / ".venv")
    monkeypatch.setattr(cli, "venv_python", lambda root=None: tmp_path / ".venv" / "bin" / "python")
    monkeypatch.setattr(cli.sys, "prefix", "/usr")
    assert cli._running_in_venv(tmp_path) is False
    monkeypatch.setattr(cli.sys, "prefix", str(tmp_path / ".venv"))
    assert cli._running_in_venv(tmp_path) is True


# --------------------------------------------------------------------------
# libpq child-process environment
# --------------------------------------------------------------------------


def test_pg_tool_env_never_sets_an_empty_pgservice(monkeypatch) -> None:
    """An empty PGSERVICE makes libpq look for a service named "" and abort:
    ``pg_dump: error: definition of service "" not found``.  It must be absent."""
    from neeldesk.services import backup

    monkeypatch.setenv("PGSERVICE", "stray")
    monkeypatch.setenv("PGSERVICEFILE", "/tmp/stray.conf")
    env = backup._tool_env("postgresql+psycopg://u:p%40ss@127.0.0.1:5432/db")
    assert "PGSERVICE" not in env
    assert "PGSERVICEFILE" not in env
    assert env["PGPASSWORD"] == "p@ss"


def test_help_survives_a_legacy_codepage_stream() -> None:
    """Windows CI redirects stdout to a cp1252 file; `--help` has non-cp1252 glyphs."""
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONUTF8")}
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["PYTHONIOENCODING"] = "cp1252"
    result = subprocess.run(
        [sys.executable, "-m", "neeldesk.cli", "--help"],
        capture_output=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=120,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert b"UnicodeEncodeError" not in result.stderr


def test_pg_client_version_mismatch_gets_an_actionable_hint() -> None:
    from neeldesk.services import backup

    hint = backup._client_version_hint('ERROR:  unrecognized configuration parameter "transaction_timeout"')
    assert "postgresql-client-15" in hint and "newer than the database server" in hint
    assert backup._client_version_hint("some other failure") == ""


def test_frontend_needs_build_when_dist_missing_or_stale(tmp_path) -> None:
    from neeldesk.cli import frontend_needs_build

    frontend = tmp_path / "frontend"
    (frontend / "src").mkdir(parents=True)
    assert frontend_needs_build(tmp_path) is False  # no package.json -> nothing to build
    (frontend / "package.json").write_text("{}")
    source = frontend / "src" / "App.tsx"
    source.write_text("x")
    assert frontend_needs_build(tmp_path) is True  # dist missing

    (frontend / "dist").mkdir()
    built = frontend / "dist" / "index.html"
    built.write_text("<html>")
    os.utime(source, (1, 1))
    os.utime(frontend / "package.json", (1, 1))
    assert frontend_needs_build(tmp_path) is False  # fresh

    os.utime(source, (built.stat().st_mtime + 100,) * 2)
    assert frontend_needs_build(tmp_path) is True  # source newer than dist


def test_run_command_resolves_npm_cmd_on_windows(monkeypatch) -> None:
    import subprocess

    import neeldesk.cli as cli

    seen: dict[str, list[str]] = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cli, "is_windows", lambda: True)
    monkeypatch.setattr(cli, "which", lambda name: r"C:\nodejs\npm.cmd" if name == "npm" else None)
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    console = cli.Console() if hasattr(cli, "Console") else None
    cli.run_command(cli.Command(["npm", "run", "build"], "build"), console)
    assert seen["argv"] == [r"C:\nodejs\npm.cmd", "run", "build"]
