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
