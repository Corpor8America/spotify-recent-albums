"""Backup parsing/validation for persisted state and configuration.

Backups are plain JSON files matching the on-disk formats written by
``JsonFileStore``: ``spotify-state.json`` (a serialized ``State``) and
``app-config.json`` (a flat settings mapping). A combined ZIP backup
contains both files. Validation happens fully in memory; nothing is
written unless the payload is safe to restore.
"""

import io
import json
import math
import re
import zipfile

from .config import default_config
from .models import State


class BackupValidationError(ValueError):
    """An uploaded backup cannot be safely restored.

    Messages are internally generated (never echo raw file contents or
    parser internals) so they can be shown to the caller.
    """


# --- JSON --------------------------------------------------------------------


def _reject_json_constant(value):
    raise BackupValidationError("JSON contains an invalid numeric value")


def _json_loads(raw):
    """Parse JSON from ``raw`` (bytes or str); reject invalid input."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as e:
            raise BackupValidationError("file must contain UTF-8 JSON") from e
    if not isinstance(raw, str):
        raise BackupValidationError("file must contain valid JSON")
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except BackupValidationError:
        raise
    except (json.JSONDecodeError, ValueError) as e:
        raise BackupValidationError("file must contain valid JSON") from e


def json_download(payload) -> str:
    """Serialize ``payload`` as pretty JSON for download."""
    return json.dumps(payload, indent=2) + "\n"


# --- shared checks -------------------------------------------------------------


def _fail(message):
    raise BackupValidationError(message)


def _require_mapping(value, field):
    if not isinstance(value, dict):
        _fail(f"{field} must be a JSON object")


def _check_string(entry, key, field):
    if key in entry and not isinstance(entry[key], str):
        _fail(f"{field} must be a string")


def _check_bool(entry, key, field):
    if key in entry and not isinstance(entry[key], bool):
        _fail(f"{field} must be true or false")


# --- state ---------------------------------------------------------------------

_ARTIST_STRING_FIELDS = ("name", "last_checked", "scanned_with", "musicbrainz_id", "mb_active_checked")

_ALBUM_STRING_FIELDS = ("name", "artist", "artist_id", "type", "release_date", "url", "first_seen")

_MUSICBRAINZ_STRING_FIELDS = ("name", "artist", "artist_id", "release_date", "first_seen")


def _validate_str_list(value, field):
    if not isinstance(value, list):
        _fail(f"{field} must be a list of strings")
    for item in value:
        if not isinstance(item, str):
            _fail(f"{field} must be a list of strings")


def _validate_artist(entry, field):
    _require_mapping(entry, field)
    for key in _ARTIST_STRING_FIELDS:
        _check_string(entry, key, f"{field}.{key}")
    _check_bool(entry, "mb_active", f"{field}.mb_active")


def _validate_album(entry, field):
    _require_mapping(entry, field)
    for key in _ALBUM_STRING_FIELDS:
        _check_string(entry, key, f"{field}.{key}")
    if "total_tracks" in entry:
        value = entry["total_tracks"]
        if isinstance(value, bool) or not isinstance(value, int):
            _fail(f"{field}.total_tracks must be an integer")
    _check_bool(entry, "auto_excluded", f"{field}.auto_excluded")
    _check_bool(entry, "added_to_playlist", f"{field}.added_to_playlist")
    if "manual_override" in entry and entry["manual_override"] is not None \
            and not isinstance(entry["manual_override"], bool):
        _fail(f"{field}.manual_override must be true, false, or null")
    if "track_uris" in entry and entry["track_uris"] is not None:
        _validate_str_list(entry["track_uris"], f"{field}.track_uris")


def _validate_musicbrainz(entry, field):
    _require_mapping(entry, field)
    for key in _MUSICBRAINZ_STRING_FIELDS:
        _check_string(entry, key, f"{field}.{key}")
    _check_bool(entry, "manual_excluded", f"{field}.manual_excluded")


def _validate_in_progress(value):
    field = "in_progress"
    _require_mapping(value, field)
    for key in ("due_ids", "processed_ids"):
        if key in value and value[key] is not None:
            _validate_str_list(value[key], f"{field}.{key}")
    if value.get("playlist_track_uris") is not None:
        _validate_str_list(value["playlist_track_uris"], f"{field}.playlist_track_uris")


def _validate_state(payload):
    _require_mapping(payload, "state backup")

    artists = payload.get("artists")
    if artists is not None:
        _require_mapping(artists, "artists")
        for entry in artists.values():
            _validate_artist(entry, "artists entry")

    known_albums = payload.get("known_albums")
    if known_albums is not None:
        _require_mapping(known_albums, "known_albums")
        for entry in known_albums.values():
            _validate_album(entry, "known_albums entry")

    if payload.get("in_progress") is not None:
        _validate_in_progress(payload["in_progress"])

    rate_limits = payload.get("rate_limits")
    if rate_limits is not None:
        _require_mapping(rate_limits, "rate_limits")
        for value in rate_limits.values():
            if isinstance(value, bool) or not isinstance(value, int):
                _fail("rate_limits values must be integers")

    musicbrainz_upcoming = payload.get("musicbrainz_upcoming")
    if musicbrainz_upcoming is not None:
        _require_mapping(musicbrainz_upcoming, "musicbrainz_upcoming")
        for entry in musicbrainz_upcoming.values():
            _validate_musicbrainz(entry, "musicbrainz_upcoming entry")


def parse_state_backup(raw) -> State:
    """Parse + validate an uploaded state backup into a ``State``.

    Raises ``BackupValidationError``; nothing is saved on failure.
    Unknown keys are ignored, missing keys keep model defaults.
    """
    payload = _json_loads(raw)
    _validate_state(payload)
    try:
        return State.from_dict(payload)
    except (ValueError, TypeError, KeyError, AttributeError) as e:
        # Defensive: _validate_state should have caught anything malformed.
        raise BackupValidationError("state backup contains invalid data") from e


def state_backup(state: State) -> str:
    """Serialize ``state`` as a downloadable backup document."""
    return json_download(state.to_dict())


# --- config --------------------------------------------------------------------

_CONFIG_STRING_KEYS = [
    key for key, value in default_config().items() if isinstance(value, str)
]

_CONFIG_BOOL_KEYS = [
    key for key, value in default_config().items() if isinstance(value, bool)
]

_SPOTIFY_ID_RE = re.compile(r"[A-Za-z0-9]{15,}")


def _validate_cron(expr):
    if not isinstance(expr, str):
        _fail("cron_schedule must be a valid 5-field cron expression")
    parts = expr.split()
    if len(parts) != 5:
        _fail("cron_schedule must have 5 fields (minute hour day month day-of-week)")
    try:
        from apscheduler.triggers.cron import CronTrigger

        CronTrigger(minute=parts[0], hour=parts[1], day=parts[2], month=parts[3], day_of_week=parts[4])
    except Exception as e:
        raise BackupValidationError(
            "cron_schedule must be a valid 5-field cron expression"
        ) from e


def validate_config_payload(payload) -> dict:
    """Validate a settings backup mapping; return a shallow copy.

    Only known keys are type/value checked; unknown keys are preserved
    for forward compatibility. Missing keys are left to ``load_config``
    defaults at read time. Raises ``BackupValidationError``.
    """
    _require_mapping(payload, "settings backup")
    result = payload.copy()

    for key in _CONFIG_STRING_KEYS:
        if key in result and not isinstance(result[key], str):
            _fail(f"{key} must be a string")

    for key in _CONFIG_BOOL_KEYS:
        _check_bool(result, key, key)

    if "interval_days" in result:
        value = result["interval_days"]
        if isinstance(value, bool) or not isinstance(value, int):
            _fail("interval_days must be an integer")
        if value < 1:
            _fail("interval_days must be >= 1")

    if "days_lookback" in result:
        value = result["days_lookback"]
        if isinstance(value, bool) or not isinstance(value, int):
            _fail("days_lookback must be an integer")
        if value < 0:
            _fail("days_lookback must be >= 0")

    if "smtp_port" in result:
        value = result["smtp_port"]
        if isinstance(value, bool) or not isinstance(value, int):
            _fail("smtp_port must be an integer")
        if value < 1 or value > 65535:
            _fail("smtp_port must be between 1 and 65535")

    if "min_request_interval" in result:
        value = result["min_request_interval"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _fail("min_request_interval must be a number")
        if not math.isfinite(value):
            _fail("min_request_interval must be a finite number")
        if value < 0:
            _fail("min_request_interval must be >= 0")

    if "cron_schedule" in result:
        _validate_cron(result["cron_schedule"])

    playlist_id = result.get("spotify_playlist_id")
    if playlist_id and not _SPOTIFY_ID_RE.fullmatch(playlist_id):
        _fail("spotify_playlist_id must be alphanumeric (or empty)")

    if result.get("notification_email") and "@" not in result["notification_email"]:
        _fail("notification_email must be a valid email address")

    if result.get("smtp_from") and "@" not in result["smtp_from"]:
        _fail("smtp_from must be a valid email address")

    return result


def parse_config_backup(raw) -> dict:
    """Parse + validate an uploaded settings backup.

    Raises ``BackupValidationError``; nothing is saved on failure.
    """
    return validate_config_payload(_json_loads(raw))


def config_backup(config: dict) -> str:
    """Serialize ``config`` as a downloadable backup document."""
    return json_download(config)


# --- combined ZIP ----------------------------------------------------------------

ZIP_STATE_MEMBER = "spotify-state.json"
ZIP_CONFIG_MEMBER = "app-config.json"

_ZIP_MEMBERS = (ZIP_STATE_MEMBER, ZIP_CONFIG_MEMBER)


def zip_backup(state: State, config: dict) -> bytes:
    """Build a single combined backup archive containing state + settings."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(ZIP_STATE_MEMBER, state_backup(state))
        archive.writestr(ZIP_CONFIG_MEMBER, config_backup(config))
    return buffer.getvalue()


def parse_zip_backup(raw) -> tuple[State, dict]:
    """Parse + validate a combined ZIP backup into ``(state, config)``.

    Only the two known member files are read (nothing is extracted).
    Both payloads are fully validated before anything is returned or
    saved. Raises ``BackupValidationError``.
    """
    if isinstance(raw, bytearray):
        raw = bytes(raw)
    if not isinstance(raw, bytes):
        raise BackupValidationError("file must contain a ZIP backup")

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = archive.namelist()
            for member in _ZIP_MEMBERS:
                if member not in names:
                    raise BackupValidationError(
                        f"ZIP backup must contain {member}"
                    )
                if names.count(member) > 1:
                    raise BackupValidationError(
                        f"ZIP backup contains duplicate {member}"
                    )
            state_raw = archive.read(ZIP_STATE_MEMBER)
            config_raw = archive.read(ZIP_CONFIG_MEMBER)
    except BackupValidationError:
        raise
    except (OSError, ValueError, KeyError, RuntimeError, NotImplementedError, zipfile.BadZipFile) as e:
        raise BackupValidationError("file must contain a valid ZIP backup") from e

    restored_state = parse_state_backup(state_raw)
    restored_config = parse_config_backup(config_raw)
    return restored_state, restored_config
