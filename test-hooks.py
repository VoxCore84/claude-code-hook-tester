#!/usr/bin/env python3
"""
Universal Hook Test Harness for Claude Code

Validates Claude Code hooks offline by sending mock JSON payloads to each
hook's stdin and checking exit codes, output format, and crash-free execution.

Auto-discovers hooks from .claude/hooks/ and maps them to lifecycle events
by reading settings.local.json (or settings.json). Falls back to a
hook-manifest.json or filename heuristics when no settings file is found.

Usage:
    python test-hooks.py                        # auto-discover from project root
    python test-hooks.py --hooks-dir ./hooks     # explicit hooks directory
    python test-hooks.py --json                  # CI-friendly JSON output
    python test-hooks.py --verbose               # show stdout/stderr from each hook

Exit codes:
    0 -- all hooks passed
    1 -- one or more hooks failed
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

__version__ = "1.0.0"

# ---------------------------------------------------------------------------
# Default mock payloads for every Claude Code lifecycle event
# ---------------------------------------------------------------------------

DEFAULT_PAYLOADS: dict[str, dict[str, Any]] = {
    "PreToolUse": {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "echo hello"},
        "session_id": "test-session-000",
    },
    "PostToolUse": {
        "hook_event_name": "PostToolUse",
        "tool_name": "Edit",
        "tool_input": {
            "file_path": "/tmp/test-hook-harness.txt",
            "old_string": "foo",
            "new_string": "bar",
        },
        "tool_response": {"success": True},
        "session_id": "test-session-000",
    },
    "PostToolUseFailure": {
        "hook_event_name": "PostToolUseFailure",
        "tool_name": "Bash",
        "tool_input": {"command": "false"},
        "error": {"message": "Command failed with exit code 1"},
        "session_id": "test-session-000",
    },
    "UserPromptSubmit": {
        "hook_event_name": "UserPromptSubmit",
        "prompt": "Fix the login validation bug in auth.py",
        "session_id": "test-session-000",
    },
    "PreCompact": {
        "hook_event_name": "PreCompact",
        "trigger": "auto",
        "session_id": "test-session-000",
    },
    "SessionStart": {
        "hook_event_name": "SessionStart",
        "source": "compact",
        "session_id": "test-session-000",
    },
    "Stop": {
        "hook_event_name": "Stop",
        "stop_reason": "end_turn",
        "transcript_suffix": "That should do it.",
        "session_id": "test-session-000",
    },
    "Notification": {
        "hook_event_name": "Notification",
        "message": "Waiting for input",
        "session_id": "test-session-000",
    },
    "SubagentStop": {
        "hook_event_name": "SubagentStop",
        "session_id": "test-session-000",
    },
    "SessionEnd": {
        "hook_event_name": "SessionEnd",
        "session_id": "test-session-000",
        "reason": "exit",
    },
}

# ---------------------------------------------------------------------------
# Filename-based heuristics for event inference (last resort)
# ---------------------------------------------------------------------------

FILENAME_HEURISTICS: dict[str, str] = {
    "pre": "PreToolUse",
    "pretool": "PreToolUse",
    "safety": "PreToolUse",
    "guard": "PreToolUse",
    "block": "PreToolUse",
    "post": "PostToolUse",
    "posttool": "PostToolUse",
    "reminder": "PostToolUse",
    "verify": "PostToolUse",
    "verifier": "PostToolUse",
    "sync": "PostToolUse",
    "stat": "PostToolUse",
    "stats": "PostToolUse",
    "failure": "PostToolUseFailure",
    "fail": "PostToolUseFailure",
    "error": "PostToolUseFailure",
    "prompt": "UserPromptSubmit",
    "inject": "UserPromptSubmit",
    "context": "UserPromptSubmit",
    "compact": "PreCompact",
    "precompact": "PreCompact",
    "snapshot": "PreCompact",
    "sessionstart": "SessionStart",
    "reinject": "SessionStart",
    "start": "SessionStart",
    "stop": "Stop",
    "wrapup": "Stop",
    "wrap": "Stop",
    "notification": "Notification",
    "toast": "Notification",
    "notify": "Notification",
    "subagent": "SubagentStop",
    "agent": "SubagentStop",
    "sessionend": "SessionEnd",
    "end": "SessionEnd",
    "cleanup": "SessionEnd",
}

# ---------------------------------------------------------------------------
# Terminal colors (disabled when not a TTY or on Windows without ANSI support)
# ---------------------------------------------------------------------------

_COLOR_ENABLED = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

if _COLOR_ENABLED and sys.platform == "win32":
    # Enable ANSI escape codes on Windows 10+
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
    except Exception:
        _COLOR_ENABLED = False


def _c(code: str, text: str) -> str:
    if not _COLOR_ENABLED:
        return text
    return f"\033[{code}m{text}\033[0m"


def green(text: str) -> str:
    return _c("32", text)


def red(text: str) -> str:
    return _c("31", text)


def yellow(text: str) -> str:
    return _c("33", text)


def cyan(text: str) -> str:
    return _c("36", text)


def dim(text: str) -> str:
    return _c("2", text)


def bold(text: str) -> str:
    return _c("1", text)


# ---------------------------------------------------------------------------
# Settings file parsing -- extract script-to-event mapping
# ---------------------------------------------------------------------------

def parse_settings_file(settings_path: Path) -> dict[str, list[str]]:
    """
    Parse a Claude Code settings file and return a mapping of
    script filename -> list of event names that wire to it.

    Handles the nested structure:
        hooks.<EventName>[].hooks[].command = "python path/to/script.py"
    """
    mapping: dict[str, list[str]] = {}

    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return mapping

    hooks_section = data.get("hooks", {})
    if not isinstance(hooks_section, dict):
        return mapping

    for event_name, event_entries in hooks_section.items():
        if not isinstance(event_entries, list):
            continue
        for entry in event_entries:
            hook_list = entry.get("hooks", [])
            if not isinstance(hook_list, list):
                continue
            for hook_def in hook_list:
                command = hook_def.get("command", "")
                if not command:
                    continue
                # Extract script filename from command string.
                # Commands look like:
                #   python "$CLAUDE_PROJECT_DIR/.claude/hooks/sql-safety.py"
                #   python /absolute/path/to/hook.py
                #   python3 ./hooks/my-hook.py --flag
                # We want just the .py filename.
                match = re.search(r'[\\/]?([^\\/"\s]+\.py)', command)
                if match:
                    script_name = match.group(1)
                    mapping.setdefault(script_name, [])
                    if event_name not in mapping[script_name]:
                        mapping[script_name].append(event_name)

    return mapping


def parse_manifest(manifest_path: Path) -> dict[str, list[str]]:
    """
    Parse a hook-manifest.json that maps script names to events.

    Expected format:
        {
            "sql-safety.py": ["PreToolUse"],
            "edit-verifier.py": ["PostToolUse"],
            "my-hook.py": ["Stop", "SessionEnd"]
        }
    """
    mapping: dict[str, list[str]] = {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        for script_name, events in data.items():
            if isinstance(events, str):
                events = [events]
            if isinstance(events, list):
                mapping[script_name] = [e for e in events if isinstance(e, str)]
    except (json.JSONDecodeError, OSError):
        pass
    return mapping


def infer_event_from_filename(filename: str) -> str:
    """
    Best-effort event inference from a hook script's filename.
    Splits on hyphens, underscores, and case boundaries, then checks
    against known keyword mappings.
    """
    stem = Path(filename).stem.lower()
    # Split into tokens
    tokens = re.split(r'[-_]+', stem)

    # Try multi-token combinations first (e.g., "pre_tool" -> "pretool")
    for i in range(len(tokens)):
        for j in range(i + 1, min(i + 3, len(tokens) + 1)):
            combined = "".join(tokens[i:j])
            if combined in FILENAME_HEURISTICS:
                return FILENAME_HEURISTICS[combined]

    # Try single tokens
    for token in tokens:
        if token in FILENAME_HEURISTICS:
            return FILENAME_HEURISTICS[token]

    # Ultimate fallback
    return "PostToolUse"


# ---------------------------------------------------------------------------
# Hook testing
# ---------------------------------------------------------------------------

def load_payloads(payloads_path: Path | None) -> dict[str, dict[str, Any]]:
    """Load custom payloads from a JSON file, merged on top of defaults."""
    payloads = dict(DEFAULT_PAYLOADS)
    if payloads_path and payloads_path.exists():
        try:
            custom = json.loads(payloads_path.read_text(encoding="utf-8"))
            if isinstance(custom, dict):
                for event_name, payload in custom.items():
                    if isinstance(payload, dict):
                        payloads[event_name] = payload
        except (json.JSONDecodeError, OSError) as e:
            print(f"  {yellow('WARN')} Could not load {payloads_path}: {e}")
    return payloads


def test_hook(
    script_path: Path,
    event_type: str,
    payloads: dict[str, dict[str, Any]],
    project_dir: Path,
    timeout: int = 10,
    verbose: bool = False,
) -> dict[str, Any]:
    """
    Run a single hook script with a mock payload and collect results.

    Returns a result dict with keys:
        script, event, exists, runs, exit_code, duration_ms,
        stdout, stderr, stdout_valid_json, blocked, errors, warnings
    """
    result: dict[str, Any] = {
        "script": script_path.name,
        "event": event_type,
        "exists": script_path.exists(),
        "runs": False,
        "exit_code": None,
        "duration_ms": None,
        "stdout": "",
        "stderr": "",
        "stdout_valid_json": None,
        "blocked": False,
        "errors": [],
        "warnings": [],
    }

    if not result["exists"]:
        result["errors"].append("File not found")
        return result

    payload = payloads.get(event_type, {"hook_event_name": event_type, "session_id": "test-session-000"})

    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project_dir)}

    try:
        start = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=str(project_dir),
        )
        elapsed = (time.perf_counter() - start) * 1000

        result["runs"] = True
        result["exit_code"] = proc.returncode
        result["duration_ms"] = round(elapsed, 1)
        result["stdout"] = proc.stdout
        result["stderr"] = proc.stderr

        # Exit code semantics for Claude Code hooks:
        #   0 = pass-through (no modification)
        #   2 = BLOCK the tool call (hook is rejecting)
        #   anything else = error
        if proc.returncode == 2:
            result["blocked"] = True
            reason = proc.stderr.strip()[:200] if proc.stderr.strip() else "(no reason given)"
            result["warnings"].append(f"Hook BLOCKED with reason: {reason}")
        elif proc.returncode != 0:
            stderr_snippet = proc.stderr.strip()[:300] if proc.stderr.strip() else "(no stderr)"
            result["errors"].append(f"Exit code {proc.returncode}: {stderr_snippet}")

        # Check if stdout is valid JSON (hooks can optionally return JSON)
        stdout_stripped = proc.stdout.strip()
        if stdout_stripped:
            try:
                json.loads(stdout_stripped)
                result["stdout_valid_json"] = True
            except json.JSONDecodeError:
                result["stdout_valid_json"] = False
                # Non-JSON stdout is not an error -- hooks can print plain text.
                # But we note it for verbose mode.

        # Slow hook warning
        if elapsed > 5000:
            result["warnings"].append(f"Slow execution: {elapsed:.0f}ms (>5s)")

    except subprocess.TimeoutExpired:
        result["errors"].append(f"TIMEOUT (>{timeout}s)")
    except PermissionError:
        result["errors"].append("Permission denied (not executable or Python not found)")
    except FileNotFoundError:
        result["errors"].append(f"Python interpreter not found: {sys.executable}")
    except Exception as e:
        result["errors"].append(f"Exception: {type(e).__name__}: {e}")

    return result


# ---------------------------------------------------------------------------
# Discovery pipeline
# ---------------------------------------------------------------------------

def discover_hooks(hooks_dir: Path) -> list[Path]:
    """Find all Python scripts in the hooks directory, excluding this tester."""
    if not hooks_dir.exists():
        return []
    scripts = sorted(hooks_dir.glob("*.py"))
    # Exclude common non-hook files
    excluded = {"__init__.py", "conftest.py", "test-hooks.py", "test_hooks.py"}
    return [s for s in scripts if s.name not in excluded and s.name != Path(__file__).name]


def build_event_map(
    hooks_dir: Path,
    settings_path: Path | None,
    manifest_path: Path | None,
    scripts: list[Path],
) -> dict[str, list[str]]:
    """
    Build a script-name -> event-list mapping using the priority chain:
        1. settings.local.json / settings.json (authoritative)
        2. hook-manifest.json (manual override)
        3. filename heuristics (best effort)
    """
    # Layer 1: settings file
    settings_map: dict[str, list[str]] = {}
    if settings_path:
        for candidate in [settings_path]:
            if candidate.exists():
                settings_map = parse_settings_file(candidate)
                break
    else:
        # Auto-detect settings files relative to hooks dir
        project_root = hooks_dir.parent.parent  # .claude/hooks/ -> project root
        for name in ["settings.local.json", "settings.json"]:
            candidate = project_root / ".claude" / name
            if candidate.exists():
                settings_map = parse_settings_file(candidate)
                break

    # Layer 2: manifest file
    manifest_map: dict[str, list[str]] = {}
    if manifest_path and manifest_path.exists():
        manifest_map = parse_manifest(manifest_path)
    else:
        # Check hooks dir and project root for manifest
        for candidate in [
            hooks_dir / "hook-manifest.json",
            hooks_dir.parent.parent / "hook-manifest.json",
        ]:
            if candidate.exists():
                manifest_map = parse_manifest(candidate)
                break

    # Merge: settings wins, then manifest, then heuristics
    final_map: dict[str, list[str]] = {}
    for script in scripts:
        name = script.name
        if name in settings_map:
            final_map[name] = settings_map[name]
        elif name in manifest_map:
            final_map[name] = manifest_map[name]
        else:
            final_map[name] = [infer_event_from_filename(name)]

    return final_map


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------

def print_results_table(
    results: list[dict[str, Any]],
    event_map: dict[str, list[str]],
    settings_found: bool,
    verbose: bool,
) -> tuple[int, int, int]:
    """Print colorized results table. Returns (passed, failed, warnings)."""
    print()
    print(bold("=" * 66))
    print(bold("  Hook Test Harness for Claude Code"))
    print(bold("=" * 66))
    print()

    passed = failed = warned = 0

    for r in results:
        name = r["script"]
        event = r["event"]
        exit_code = r["exit_code"]
        duration = r.get("duration_ms")
        has_errors = bool(r["errors"])
        has_warnings = bool(r["warnings"])
        is_heuristic = name not in (event_map if settings_found else {})

        # Determine status
        if has_errors:
            failed += 1
            icon = red("FAIL")
        elif has_warnings:
            warned += 1
            icon = yellow("WARN")
        elif not settings_found and is_heuristic:
            warned += 1
            icon = yellow("GUES")
        else:
            passed += 1
            icon = green(" OK ")

        # Format exit code
        exit_str = f"exit={exit_code}" if exit_code is not None else "exit=---"

        # Format duration
        dur_str = f"{duration:.0f}ms" if duration is not None else "---"

        print(f"  [{icon}] {name:35s} {event:22s} {exit_str:10s} {dim(dur_str)}")

        if has_errors:
            for err in r["errors"]:
                print(f"         {red('->')} {err}")
        if has_warnings:
            for warn in r["warnings"]:
                print(f"         {yellow('->')} {warn}")

        if verbose:
            if r["stdout"].strip():
                label = green("JSON") if r["stdout_valid_json"] else dim("text")
                print(f"         stdout [{label}]: {r['stdout'].strip()[:200]}")
            if r["stderr"].strip() and not has_errors:
                print(f"         stderr: {dim(r['stderr'].strip()[:200])}")

    # Summary
    total = passed + failed + warned
    print()
    print(f"  {bold('Results')}: {green(f'{passed} passed')}, ", end="")
    if failed:
        print(f"{red(f'{failed} failed')}, ", end="")
    else:
        print(f"{dim('0 failed')}, ", end="")
    if warned:
        print(f"{yellow(f'{warned} warnings')}", end="")
    else:
        print(f"{dim('0 warnings')}", end="")
    print(f" out of {total} hooks")

    if not settings_found:
        print()
        print(f"  {yellow('NOTE')}: No settings file found. Events inferred from filenames.")
        print(f"         Create {cyan('hook-manifest.json')} for explicit mapping.")

    print()
    return passed, failed, warned


def print_results_json(results: list[dict[str, Any]]) -> None:
    """Print results as a JSON object for CI consumption."""
    output = {
        "version": __version__,
        "total": len(results),
        "passed": sum(1 for r in results if not r["errors"] and not r["warnings"]),
        "failed": sum(1 for r in results if r["errors"]),
        "warnings": sum(1 for r in results if r["warnings"] and not r["errors"]),
        "results": [
            {
                "script": r["script"],
                "event": r["event"],
                "status": "fail" if r["errors"] else ("warn" if r["warnings"] else "pass"),
                "exit_code": r["exit_code"],
                "duration_ms": r.get("duration_ms"),
                "blocked": r["blocked"],
                "stdout_valid_json": r["stdout_valid_json"],
                "errors": r["errors"],
                "warnings": r["warnings"],
            }
            for r in results
        ],
    }
    print(json.dumps(output, indent=2))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Universal Hook Test Harness for Claude Code",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python test-hooks.py                           # auto-discover hooks\n"
            "  python test-hooks.py --hooks-dir ./my-hooks    # custom hooks directory\n"
            "  python test-hooks.py --json                    # CI-friendly JSON output\n"
            "  python test-hooks.py --verbose                 # show hook stdout/stderr\n"
            "  python test-hooks.py --payloads my-payloads.json  # custom test payloads\n"
        ),
    )
    parser.add_argument(
        "--hooks-dir",
        type=Path,
        default=None,
        help="Path to hooks directory (default: .claude/hooks/ relative to project root)",
    )
    parser.add_argument(
        "--settings",
        type=Path,
        default=None,
        help="Path to settings.local.json or settings.json for hook wiring",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Path to hook-manifest.json for manual script-to-event mapping",
    )
    parser.add_argument(
        "--payloads",
        type=Path,
        default=None,
        help="Path to custom payloads JSON file (merged on top of built-in defaults)",
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=None,
        help="Project root directory (sets CLAUDE_PROJECT_DIR env var for hooks)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=10,
        help="Per-hook timeout in seconds (default: 10)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output results as JSON (for CI pipelines)",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Show stdout/stderr from each hook",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    args = parser.parse_args()

    # Resolve project directory
    if args.project_dir:
        project_dir = args.project_dir.resolve()
    elif "CLAUDE_PROJECT_DIR" in os.environ:
        project_dir = Path(os.environ["CLAUDE_PROJECT_DIR"]).resolve()
    else:
        project_dir = Path.cwd()

    # Resolve hooks directory
    if args.hooks_dir:
        hooks_dir = args.hooks_dir.resolve()
    else:
        hooks_dir = project_dir / ".claude" / "hooks"

    if not hooks_dir.exists():
        if args.json_output:
            print(json.dumps({"error": f"Hooks directory not found: {hooks_dir}", "total": 0}))
        else:
            print(f"\n  {red('ERROR')}: Hooks directory not found: {hooks_dir}")
            print(f"         Use --hooks-dir to specify the location.\n")
        return 1

    # Discover hook scripts
    scripts = discover_hooks(hooks_dir)
    if not scripts:
        if args.json_output:
            print(json.dumps({"error": "No hook scripts found", "total": 0}))
        else:
            print(f"\n  {yellow('NOTE')}: No .py hook scripts found in {hooks_dir}\n")
        return 0

    # Build event mapping
    event_map = build_event_map(hooks_dir, args.settings, args.manifest, scripts)

    # Check if we found a settings file (for messaging)
    settings_found = False
    if args.settings and args.settings.exists():
        settings_found = True
    else:
        for name in ["settings.local.json", "settings.json"]:
            candidate = hooks_dir.parent / name  # .claude/<name>
            if candidate.exists():
                settings_found = True
                break

    # Load payloads
    payloads = load_payloads(args.payloads)

    # Run tests
    all_results: list[dict[str, Any]] = []
    for script in scripts:
        events = event_map.get(script.name, ["PostToolUse"])
        for event in events:
            result = test_hook(script, event, payloads, project_dir, args.timeout, args.verbose)
            all_results.append(result)

    # Output
    if args.json_output:
        print_results_json(all_results)
        has_failures = any(r["errors"] for r in all_results)
    else:
        _passed, _failed, _warned = print_results_table(all_results, event_map, settings_found, args.verbose)
        has_failures = _failed > 0

    return 1 if has_failures else 0


if __name__ == "__main__":
    sys.exit(main())
