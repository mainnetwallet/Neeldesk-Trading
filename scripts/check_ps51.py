#!/usr/bin/env python3
"""Static validator for the NEELDESK PowerShell wrapper (runs without PowerShell).

There is no ``pwsh``/``powershell`` on this host, so this script approximates the
parts of a PowerShell parse that matter for PS 5.1 compatibility:

1. **Lexing** — strips comments (``#`` line comments and ``<# ... #>`` block
   comments) and single/double-quoted strings (including here-strings
   ``@'...'@`` / ``@"..."@``) so that forbidden tokens appearing in prose are not
   false positives.
2. **Forbidden PS7-only syntax** — ``&&``, ``||``, ``??``, ``?:``, ``-Parallel``,
   ``ForEach-Object -Parallel``.  ``||`` is legitimate *inside* a double-quoted
   string or comment, which the lexer removes.
3. **Structural balance** — every ``{`` has a matching ``}``, ``(`` matches
   ``)``, ``[`` matches ``]``; no closing token is ever orphaned; the file does
   not end inside an open construct.

Explicitly out of scope: this is *not* a PowerShell parser. It cannot prove that
the script runs. Real Windows PowerShell 5.1 execution is verified in CI on
``windows-latest`` (see ``.github/workflows/ci.yml``), which parses the file with
``[System.Management.Automation.Language.Parser]::ParseFile`` and runs
``.\neeldesk.ps1 --help``.

Usage::

    python scripts/check_ps51.py neeldesk.ps1
    python scripts/check_ps51.py neeldesk.ps1 --quiet
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

#: Tokens that must never appear in executable PowerShell 5.1 code.
FORBIDDEN: tuple[tuple[str, str], ...] = (
    ("&&", "pipeline chain operator (PowerShell 7+ only)"),
    ("||", "pipeline chain operator (PowerShell 7+ only)"),
    ("??", "null-coalescing operator (PowerShell 7+ only)"),
    ("?", "ternary conditional (PowerShell 7+ only; use if/else)"),
    ("-Parallel", "ForEach-Object -Parallel (PowerShell 7+ only)"),
)

#: Additional patterns checked against the *stripped* source.
FORBIDDEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\.ForEach\(\s*\{[^}]*\}\)\s*-Parallel", re.I), "ForEach method -Parallel"),
    (re.compile(r"-Parallel\b", re.I), "ForEach-Object -Parallel"),
    (re.compile(r"\?\?"), "null-coalescing ?? operator"),
    (re.compile(r"\?\.\w"), "null-conditional ?. operator"),
    (re.compile(r"&&"), "&& pipeline chain"),
    (re.compile(r"\|\|"), "|| pipeline chain"),
)


@dataclass
class LexResult:
    code: str
    line_count: int
    issues: list[str] = field(default_factory=list)


def strip_comments_and_strings(source: str) -> LexResult:
    """Return ``source`` with comments and string literals blanked out.

    Newlines are preserved so line numbers in findings still match the file.
    Here-strings, single/double quotes and nested block comments are handled.
    """
    out: list[str] = []
    issues: list[str] = []
    i = 0
    n = len(source)
    line = 1
    line_count = source.count("\n") + 1

    def blank(count: int) -> None:
        """Emit ``count`` spaces (or newlines) to preserve positions."""
        for _ in range(count):
            out.append("\n")
            nonlocal line
            line += 1

    while i < n:
        char = source[i]

        # -- block comment <# ... #> (may nest) ----------------------------
        if source.startswith("<#", i):
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if source.startswith("<#", j):
                    depth += 1
                    j += 2
                elif source.startswith("#>", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            if depth > 0:
                issues.append(f"unterminated block comment starting at line {line}")
            segment = source[i:j]
            out.append("\n" * segment.count("\n"))
            out.append(" " * (len(segment) - segment.count("\n")))
            line += segment.count("\n")
            i = j
            continue

        # -- line comment # ... -------------------------------------------
        if char == "#":
            j = source.find("\n", i)
            if j == -1:
                j = n
            out.append(" " * (j - i))
            i = j
            continue

        # -- here-string @' ... '@ or @" ... "@ ----------------------------
        if char == "@" and i + 1 < n and source[i + 1] in ("'", '"'):
            quote_char = source[i + 1]
            terminator = quote_char + "@"
            # A here-string opener must end its line.
            header_end = source.find("\n", i)
            if header_end == -1:
                issues.append(f"here-string opened at line {line} never closes")
                break
            close = source.find(terminator, header_end)
            if close == -1:
                issues.append(f"unterminated here-string opened at line {line}")
                close = n
            segment = source[i : close + 2]
            out.append("\n" * segment.count("\n"))
            out.append(" " * (len(segment) - segment.count("\n")))
            line += segment.count("\n")
            i = close + 2
            continue

        # -- single-quoted string ('' escapes a quote) ---------------------
        if char == "'":
            j = i + 1
            while j < n:
                if source[j] == "'":
                    if j + 1 < n and source[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            else:
                issues.append(f"unterminated single-quoted string at line {line}")
            segment = source[i:j]
            out.append("\n" * segment.count("\n"))
            out.append(" " * (len(segment) - segment.count("\n")))
            line += segment.count("\n")
            i = j
            continue

        # -- double-quoted string (backtick escapes, "" escapes) -----------
        if char == '"':
            j = i + 1
            while j < n:
                if source[j] == "`":
                    j += 2
                    continue
                if source[j] == '"':
                    if j + 1 < n and source[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            else:
                issues.append(f"unterminated double-quoted string at line {line}")
            segment = source[i:j]
            out.append("\n" * segment.count("\n"))
            out.append(" " * (len(segment) - segment.count("\n")))
            line += segment.count("\n")
            i = j
            continue

        out.append(char)
        if char == "\n":
            line += 1
        i += 1

    return LexResult(code="".join(out), line_count=line_count, issues=issues)


def check_balance(code: str) -> list[str]:
    """Verify (), [], {} open/close in the correct order and are balanced."""
    problems: list[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[tuple[str, int]] = []
    line = 1
    for char in code:
        if char == "\n":
            line += 1
        elif char in "([{":
            stack.append((char, line))
        elif char in ")]}":
            if not stack:
                problems.append(f"line {line}: closing '{char}' with nothing open")
                continue
            opener, opener_line = stack.pop()
            if opener != pairs[char]:
                problems.append(
                    f"line {line}: closing '{char}' does not match '{opener}' "
                    f"opened at line {opener_line}"
                )
    for opener, opener_line in stack:
        problems.append(f"line {opener_line}: '{opener}' is never closed")
    return problems


def check_forbidden(code: str) -> list[str]:
    """Report forbidden PS7-only constructs in already-stripped code."""
    problems: list[str] = []
    for index, line in enumerate(code.splitlines(), start=1):
        for pattern, description in FORBIDDEN_PATTERNS:
            if description.lower().startswith("null-coalescing") and pattern.pattern == r"\?\?":
                if "??" not in line:
                    continue
            if pattern.search(line):
                # A lone '?' is only a problem as a ternary; report the others.
                if pattern.pattern == r"-Parallel\b" and "-Parallel" not in line:
                    continue
                problems.append(f"line {index}: forbidden {description}: {line.strip()[:80]}")
    return problems


def check_ternary(code: str) -> list[str]:
    """Detect ``$x ? a : b`` ternary usage (PS7-only) heuristically."""
    problems: list[str] = []
    ternary = re.compile(r"\$[\w:\.\[\]]+\s*\?\s*[^:]+\s*:")
    for index, line in enumerate(code.splitlines(), start=1):
        if ternary.search(line):
            problems.append(f"line {index}: possible ternary '? :' (PS7-only): {line.strip()[:80]}")
    return problems


def check_here_strings(source: str) -> list[str]:
    """A here-string terminator must start the line (PowerShell requirement)."""
    problems: list[str] = []
    for index, line in enumerate(source.splitlines(), start=1):
        stripped = line.strip()
        if stripped in ("'@", '"@') and not line.startswith(stripped):
            problems.append(f"line {index}: here-string terminator must be at column 0")
    return problems


def check_encoding_and_eol(raw: bytes) -> list[str]:
    """UTF-8 (optional BOM) and CRLF line endings, per .gitattributes."""
    problems: list[str] = []
    body = raw
    if raw.startswith(b"\xef\xbb\xbf"):
        body = raw[3:]
    try:
        body.decode("utf-8")
    except UnicodeDecodeError as exc:
        problems.append(f"file is not valid UTF-8: {exc}")
    text = body.decode("utf-8", errors="replace")
    if "\r\n" not in text and "\n" in text:
        problems.append("file uses LF line endings; .gitattributes requires CRLF for *.ps1")
    lone_lf = len(re.findall(r"(?<!\r)\n", text))
    if lone_lf:
        problems.append(f"{lone_lf} line(s) use bare LF inside a CRLF file")
    return problems


def validate(path: Path) -> tuple[list[str], list[str]]:
    """Return ``(errors, warnings)`` for one PowerShell file."""
    errors: list[str] = []
    warnings: list[str] = []
    raw = path.read_bytes()
    errors.extend(check_encoding_and_eol(raw))
    source = raw.decode("utf-8-sig", errors="replace")

    lexed = strip_comments_and_strings(source)
    if lexed.issues:
        warnings.extend(lexed.issues)

    errors.extend(check_balance(lexed.code))
    errors.extend(check_forbidden(lexed.code))
    errors.extend(check_ternary(lexed.code))
    warnings.extend(check_here_strings(source))

    # Sanity: the script must declare CmdletBinding and forward arguments.
    if "[CmdletBinding()]" not in source:
        warnings.append("expected [CmdletBinding()] near the top of the script")
    if "@args" not in source:
        warnings.append("expected '$args' forwarding to the Python CLI")
    if "$LASTEXITCODE" not in source:
        warnings.append("expected 'exit $LASTEXITCODE' to pass the exit code through")
    return errors, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", type=Path, help="PowerShell files to validate")
    parser.add_argument("--quiet", action="store_true", help="only print the verdict")
    args = parser.parse_args(argv)

    failed = False
    for path in args.paths:
        if not path.is_file():
            print(f"[fail] {path}: not found")
            failed = True
            continue
        errors, warnings = validate(path)
        if not args.quiet:
            print(f"== {path} ==")
            print(f"   lines: {path.read_text(encoding='utf-8-sig', errors='replace').count(chr(10)) + 1}")
            for warning in warnings:
                print(f"   [warn] {warning}")
        for error in errors:
            print(f"[fail] {path}: {error}")
            failed = True
        if not errors:
            print(
                f"[ok] {path}: no PS7-only syntax, balanced braces/parens/brackets, "
                f"UTF-8 + CRLF"
            )
    if failed:
        print(
            "\nNOTE: passing this checker proves the file contains no PS7-only tokens and "
            "is structurally balanced. It does NOT execute the script. Real Windows "
            "PowerShell 5.1 execution is verified in CI on windows-latest."
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())