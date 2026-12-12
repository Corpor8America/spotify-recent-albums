"""Logging for spotify_core.

A stdlib ``logging`` logger ("spotify_core") feeds three handlers:

* a console StreamHandler (stdout, so ``docker logs`` keeps working);
* a RingBufferHandler that keeps the last 500 formatted lines in memory for
  the dashboard's "Recent activity" panel;
* a rotating file handler under ``DATA_DIR/logs`` so logs survive container
  restarts and redeploys. Files roll over daily and the most recent
  ``LOG_RETENTION_DAYS`` (default 14) are kept on disk. ``list_log_files``
  and ``read_log_file`` expose current and rotated daily files so past
  logs can be viewed or downloaded.

Structured fields can be attached via ``log(message, artist_id=..., ...)``
and are rendered as a JSON suffix on every handler.
"""

import json
import logging
import logging.handlers
import os
import re
import sys
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path

_logger = logging.getLogger("spotify_core")

_ring_buffer = []
_ring_lock = threading.Lock()
_configure_lock = threading.Lock()
_configured = False

_file_path = None

DEFAULT_LOG_RETENTION_DAYS = 14
LOG_FILENAME = "spotify-recent-albums.log"

# Current daily file ("spotify-recent-albums.log") or a rotated backup
# ("spotify-recent-albums.log.YYYY-MM-DD"). The strict pattern keeps any
# other name -- in particular path separators and ".." -- out of reads.
_LOG_FILE_RE = re.compile(re.escape(LOG_FILENAME) + r"(?:\.(\d{4}-\d{2}-\d{2}))?")


class StructuredFormatter(logging.Formatter):
    """Formatter that appends structured ``fields`` as a JSON suffix."""

    def format(self, record):
        message = super().format(record)
        fields = getattr(record, "fields", None)
        if fields:
            try:
                message = f"{message} {json.dumps(fields, ensure_ascii=False, sort_keys=True)}"
            except (TypeError, ValueError):
                pass
        return message


class RingBufferHandler(logging.Handler):
    """Keeps the most recent log lines in memory for the dashboard."""

    def __init__(self):
        super().__init__()
        self.setFormatter(StructuredFormatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record):
        try:
            line = self.format(record)
        except Exception:
            self.handleError(record)
            return
        with _ring_lock:
            _ring_buffer.append(line)
            del _ring_buffer[:-500]


def _file_logging_enabled():
    raw = os.environ.get("LOG_TO_FILE", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _retention_days(retention_days):
    if retention_days is not None:
        return max(1, int(retention_days))
    raw = os.environ.get("LOG_RETENTION_DAYS")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_LOG_RETENTION_DAYS


def _resolve_log_dir(log_dir):
    """Pick the directory for persistent logs.

    Precedence: explicit argument, ``LOG_DIR``, ``DATA_DIR``/logs, then the
    current AppContext's data directory. Returns None when none is usable.
    """
    if log_dir is not None:
        return Path(log_dir)
    env_dir = os.environ.get("LOG_DIR")
    if env_dir:
        return Path(env_dir)
    data_dir = os.environ.get("DATA_DIR")
    if data_dir:
        return Path(data_dir) / "logs"
    try:
        # Imported lazily: context imports api, which imports this module.
        from .context import get_context

        return Path(get_context().data_dir) / "logs"
    except Exception:
        return None


def _seed_ring_from_tail(path, max_lines=200, max_bytes=256 * 1024):
    """Show recent persisted lines on the dashboard after a restart."""
    try:
        file_size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, file_size - max_bytes))
            data = f.read()
    except OSError:
        return

    lines = data.decode("utf-8", errors="replace").splitlines()
    if file_size > max_bytes and lines:
        # First line is probably a partial record.
        lines = lines[1:]

    seeded = []
    for line in lines[-max_lines:]:
        # File lines are "YYYY-MM-DD HH:MM:SS  message"; the ring buffer
        # renders "HH:MM:SS  message".
        if len(line) > 11 and line[4] == "-" and line[10] == " ":
            line = line[11:]
        seeded.append(line)

    with _ring_lock:
        if not _ring_buffer and seeded:
            _ring_buffer.extend(seeded)
            del _ring_buffer[:-500]


def configure_logging(log_dir=None, retention_days=None):
    """Idempotently attach the ring buffer, console, and file handlers.

    ``log_dir`` overrides the default log directory (mainly for tests).
    ``retention_days`` overrides ``LOG_RETENTION_DAYS``.
    """
    global _configured, _file_path

    with _configure_lock:
        if _configured:
            return

        _logger.addHandler(RingBufferHandler())
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("%(message)s"))
        _logger.addHandler(console)
        _logger.setLevel(logging.INFO)
        _logger.propagate = False

        directory = _resolve_log_dir(log_dir)
        if _file_logging_enabled() and directory is not None:
            path = directory / LOG_FILENAME
            try:
                directory.mkdir(parents=True, exist_ok=True)
                handler = logging.handlers.TimedRotatingFileHandler(
                    path,
                    when="midnight",
                    interval=1,
                    backupCount=_retention_days(retention_days),
                    encoding="utf-8",
                    delay=True,
                    utc=True,
                )
                handler.setFormatter(
                    StructuredFormatter(
                        "%(asctime)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
                    )
                )
                _logger.addHandler(handler)
                _file_path = path
                _seed_ring_from_tail(path)
            except OSError as exc:
                _logger.warning(
                    "Persistent file logging disabled: cannot open %s (%s)", path, exc
                )

        _configured = True


def reset_logging():
    """Detach and close every handler. Intended for tests and reconfiguration."""
    global _configured, _file_path

    with _configure_lock:
        for handler in list(_logger.handlers):
            _logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
        _file_path = None
        _configured = False


def log(message, **fields):
    """Log an informational message; ``fields`` become structured context."""
    configure_logging()
    _logger.info(message, extra={"fields": fields})


def log_exception(message, **fields):
    """Log a message followed by the current exception traceback."""
    configure_logging()
    detail = f"{message}\n{traceback.format_exc()}"
    _logger.error(detail, extra={"fields": fields})


def get_recent_logs():
    with _ring_lock:
        return list(_ring_buffer)


def get_log_file_path():
    """Return the persistent log path, if file logging is active."""
    return _file_path


def get_persisted_logs():
    """Return the current daily log file as text, or None if unavailable."""
    path = _file_path
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _log_dir():
    """Directory holding persistent logs, if it can be determined."""
    if _file_path is not None:
        return _file_path.parent
    return _resolve_log_dir(None)


def get_log_dir():
    """Return the persistent log directory path, or None."""
    directory = _log_dir()
    return Path(directory) if directory is not None else None


def get_log_retention_days():
    """Number of rotated daily backups kept, per the handler backup count."""
    for handler in _logger.handlers:
        if isinstance(handler, logging.handlers.TimedRotatingFileHandler):
            return handler.backupCount
    return _retention_days(None)


def _format_size(size_bytes):
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"  # pragma: no cover - loop returns first


def _format_mtime(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def list_log_files():
    """Return current and rotated daily logs, newest first.

    Each entry has ``name``, ``is_current``, ``date`` (rotation date as
    ``YYYY-MM-DD`` for rotated files, ``None`` for the current file),
    ``size_bytes``, ``size_display``, and ``modified_display``.
    """
    directory = _log_dir()
    if directory is None:
        return []
    try:
        directory = Path(directory)
        if not directory.is_dir():
            return []
        entries = list(directory.iterdir())
    except OSError:
        return []

    files = []
    for entry in entries:
        match = _LOG_FILE_RE.fullmatch(entry.name)
        if match is None:
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            continue
        rotation_date = match.group(1)
        files.append({
            "name": entry.name,
            "is_current": rotation_date is None,
            "date": rotation_date,
            "size_bytes": stat.st_size,
            "size_display": _format_size(stat.st_size),
            "modified_display": _format_mtime(stat.st_mtime),
        })

    # The current day's file first, then rotated backups newest first.
    # Rotated names embed YYYY-MM-DD, which sorts chronologically.
    current = [f for f in files if f["is_current"]]
    rotated = sorted(
        (f for f in files if not f["is_current"]),
        key=lambda f: f["name"],
        reverse=True,
    )
    return current + rotated


def _resolve_log_file(name):
    """Return the on-disk path for a known log file name, or None."""
    if not isinstance(name, str) or _LOG_FILE_RE.fullmatch(name) is None:
        return None
    directory = _log_dir()
    if directory is None:
        return None
    try:
        entries = list(Path(directory).iterdir())
    except OSError:
        return None
    for entry in entries:
        if entry.name != name:
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                return None
        except OSError:
            return None
        return entry
    return None


def read_log_file(name):
    """Return a current or rotated log file as text, or None if unavailable."""
    path = _resolve_log_file(name)
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def clear_logs():
    with _ring_lock:
        _ring_buffer.clear()
