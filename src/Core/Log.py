"""
Core/Log.py
Lightweight debug logger for the launcher.

Usage:
    from Core.Log import init_log, log, fatal

    init_log(log_dir, launcher_version)

    log("INFO",      "Ryujinx version", ryujinx_version)
    log("WARNING",   "Version detection failed, falling back to", "1.1.1403")
    log("ERROR",     "Config file not found", CONFIG_FILE)
    log("EXCEPTION", "AppImage mount failed", e)

    fatal("Ryujinx Missing", "Could not find Ryujinx.exe")   # logs, alerts, exits

Output format:
    [2026-04-03 12-00-00] [INFO]      Ryujinx version: 1.3.3
    [2026-04-03 12-00-00] [WARNING]   Version detection failed, falling back to: 1.1.1403
    [2026-04-03 12-00-00] [ERROR]     Config file not found: ~/.config/Ryujinx/Config.json
    [2026-04-03 12-00-00] [EXCEPTION] AppImage mount failed: <traceback>

One log file per launcher, overwritten at every start:
    <Emulator.log_dir()>/<Name>Launcher.log
<Name>Launcher.jsonl, next to it, holds the same lines as JSON (kind=raw) plus
the event() calls (kind=event), all with the run_id of this start. Vector sends
that one to VictoriaLogs, see docs/logs.md.
Timestamped files left by older versions (<Name>Launcher_<version>_<datetime>.log)
are deleted.
"""

import glob
import json
import os
import sys
import traceback
from datetime import datetime, timedelta
from tkinter import messagebox

# ============================================================================
# MODULE STATE
# ============================================================================
_log_file  = None   # Open file handle
_json_file = None   # Same, for Vector
_common    = {}     # Fields of every JSON line: job, emulator, run_id
_last_time = None
_LEVELS    = {"WARNING": "warn", "ERROR": "error", "EXCEPTION": "error"}
_has_console = sys.stdout is not None and hasattr(sys.stdout, 'write')

# ============================================================================
# INIT
# ============================================================================
def init_log(log_dir, launcher_version, name="RyujinxLauncher"):
    """
    Initialize the logger. Must be called once before any log() calls.

    Args:
        log_dir (str):          Directory where the log file will be created.
                                Created automatically if it does not exist.
        launcher_version (str): Launcher version string (e.g. "1.2.0").
                                Logged by the caller, not part of the filename.
        name (str):             Log file name without extension (e.g. "RyujinxLauncher").
    """
    global _log_file, _json_file, _common

    try:
        os.makedirs(log_dir, exist_ok=True)

        log_path = os.path.join(log_dir, f"{name}.log")
        _log_file = open(log_path, 'w', encoding='utf-8', buffering=1)  # line-buffered

        # Older versions wrote one timestamped file per run
        for old in glob.glob(os.path.join(glob.escape(log_dir), f"{glob.escape(name)}_*.log")):
            try:
                os.remove(old)
            except OSError:
                pass

    except Exception as e:
        # Logger must never crash the launcher - silently fall back to console only
        _log_file = None
        _print_console(f"[WARNING] Could not create log file: {e}")
        return

    _common = {"job": "retro-launcher", "emulator": name.removesuffix("Launcher").lower(),
               "run_id": datetime.now().strftime("%Y%m%d-%H%M%S")}
    try:
        _json_file = open(os.path.join(log_dir, f"{name}.jsonl"), 'w', encoding='utf-8', buffering=1)
    except OSError as e:
        _json_file = None
        log("WARNING", "Could not create the JSON log", e)

# ============================================================================
# PUBLIC API
# ============================================================================
def log(level, message, *values):
    """
    Write a log entry.

    Args:
        level   (str): "INFO" | "WARNING" | "ERROR" | "EXCEPTION"
        message (str): Description of what happened.
        *values:       Optional extra values appended after a colon.
                       For EXCEPTION, pass the exception object as the first value
                       to include a full traceback.

    Examples:
        log("INFO",      "Ryujinx version", ryujinx_version)
        log("WARNING",   "Version detection failed, falling back to", "1.1.1403")
        log("ERROR",     "Config file not found", CONFIG_FILE)
        log("EXCEPTION", "AppImage mount failed", e)
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
    level_tag = f"[{level:<9}]"  # Padded to align columns: INFO, WARNING, ERROR, EXCEPTION

    # Build the main line
    if values:
        values_str = ", ".join(str(v) for v in values)
        line = f"[{timestamp}] {level_tag} {message}: {values_str}"
    else:
        line = f"[{timestamp}] {level_tag} {message}"

    # For exceptions, append the full traceback on following lines
    if level == "EXCEPTION" and values and isinstance(values[0], BaseException):
        tb = traceback.format_exc()
        if tb and tb.strip() != "NoneType: None":
            line = f"{line}\n{tb.rstrip()}"

    _write(line)
    _write_json("raw", _LEVELS.get(level, "info"), line)


def event(name, message, level="info", **fields):
    """
    Write a structured event, only to the JSON log. Names and values in English.

        event("player", "Player 1: RL Default", player=1, profile="RL Default")
    """
    _write_json("event", level, message, event=name, **fields)


def fatal(title, message, log_message=None, *values):
    """
    Log an error, show a blocking error dialog, and exit the launcher.

    This is the standard "we cannot continue" path — every unrecoverable
    setup failure (missing binary, corrupt config, mount failure) uses it.

    Args:
        title       (str): Dialog title.
        message     (str): Dialog body text.
        log_message (str): Optional ERROR line written before the dialog.
        *values:           Optional extra values for the log line.
    """
    if log_message:
        log("ERROR", log_message, *values)
    messagebox.showerror(title, message)
    sys.exit(1)

# ============================================================================
# INTERNAL HELPERS
# ============================================================================
def _write(line):
    """Write a line to the log file and/or console."""
    if _log_file:
        try:
            _log_file.write(line + "\n")
        except Exception:
            pass  # Never crash the launcher due to logging

    if _has_console:
        _print_console(line)

def _write_json(kind, level, message, **fields):
    """One JSON line. Its time always grows, so lines keep their order once sent."""
    global _last_time
    if not _json_file:
        return
    try:
        now = datetime.now().astimezone()
        if _last_time and now <= _last_time:
            now = _last_time + timedelta(microseconds=1)
        _last_time = now
        _json_file.write(json.dumps(
            {"ts": now.isoformat(timespec="microseconds"), **_common, "kind": kind,
             "level": level, "msg": message, **fields}, ensure_ascii=True, default=str) + "\n")
    except Exception:
        pass  # Never crash the launcher due to logging


def _print_console(line):
    """Print to console, suppressing errors if console is unavailable."""
    try:
        print(line)
    except Exception:
        pass
