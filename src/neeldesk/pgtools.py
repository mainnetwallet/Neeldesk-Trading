"""Locate PostgreSQL client tools using only the standard library.

`neeldesk setup` runs its environment check *before* any third-party package
(pydantic, SQLAlchemy, cryptography...) is installed, so everything it imports
at that point must be dependency-free.  This module exists for that reason.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def find_pg_tool(name: str) -> str | None:
    """Locate ``pg_dump``/``pg_restore`` on PATH, then in the usual install dirs.

    The spec forbids assuming PostgreSQL is installed: a missing tool is reported
    as an actionable error, never as a traceback.
    """
    found = shutil.which(name)
    if found:
        return found
    roots: list[Path] = []
    if os.name == "nt":  # pragma: no cover - Windows search path
        for base in (
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            root = Path(base)
            for vendor in ("PostgreSQL", "pgAdmin 4", "EDB"):
                vendor_dir = root / vendor
                if vendor_dir.is_dir():
                    roots.append(vendor_dir)
        roots.extend([Path(r"C:\PostgreSQL"), Path.home() / "scoop" / "apps" / "postgresql" / "current"])
    else:
        roots.extend(
            [
                Path("/usr/lib/postgresql"),
                Path("/usr/pgsql"),
                Path("/opt/homebrew/opt"),
                Path("/usr/local/opt"),
            ]
        )
    candidates: list[Path] = []
    for root in roots:
        try:
            if not root.is_dir():
                continue
            # Versioned layouts: <root>/<version>/bin/<tool>
            candidates.extend(sorted(root.glob(f"*/bin/{name}"), reverse=True))
            candidates.extend(sorted(root.glob(f"bin/{name}"), reverse=True))
            if os.name == "nt":  # pragma: no cover
                candidates.extend(sorted(root.glob(f"{name}.exe"), reverse=True))
        except OSError:  # pragma: no cover
            continue
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


__all__ = ["find_pg_tool"]
