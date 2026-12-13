import io
import json
import unittest
import zipfile
from unittest.mock import patch

import spotify_core as core
from app import create_app
from spotify_core import backup
from spotify_core.models import Album, Artist, MusicBrainzAlbum, ScanProgress, State
from tests.support import ContextTestCase


def sample_album(album_id, name="Album", manual_override=None):
    return Album(
        id=album_id,
        name=name,
        artist="Test Artist",
        artist_id="art1",
        album_type="album",
        release_date="2026-07-01",
        url=f"https://open.spotify.com/album/{album_id}",
        total_tracks=10,
        first_seen="2026-08-01T00:00:00+00:00",
        auto_excluded=False,
        manual_override=manual_override,
        added_to_playlist=True,
        track_uris=["spotify:track:1"],
    )


def sample_state():
    return State(
        artists={
            "art1": Artist(
                id="art1",
                name="Radiohead",
                last_checked="2026-08-01T00:00:00+00:00",
                scanned_with="1.17.0",
                musicbrainz_id="mb-artist-1",
                mb_active=False,
                mb_active_checked="2026-08-02T00:00:00+00:00",
            ),
        },
        known_albums={
            "alb_included": sample_album("alb_included", "Included", manual_override=True),
            "alb_excluded": sample_album("alb_excluded", "Excluded", manual_override=False),
            "alb_auto": sample_album("alb_auto", "Auto"),
        },
        in_progress=ScanProgress(
            due_ids=["art1"], processed_ids=[], playlist_track_uris=["spotify:track:1"],
        ),
        rate_limits={"GET /me/following": 1234567890},
        musicbrainz_upcoming={
            "rg1": MusicBrainzAlbum(
                id="rg1",
                name="Upcoming",
                artist="Radiohead",
                artist_id="art1",
                release_date="2099-01-01",
                first_seen="2026-08-01T00:00:00+00:00",
                manual_excluded=True,
            ),
        },
    )


def upload_json(client, url, payload, filename="backup.json", raw=None):
    if raw is None:
        raw = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload).encode("utf-8")
    return client.post(url, data={"file": (io.BytesIO(bytes(raw)), filename, "application/json")})


def make_zip(state_raw, config_raw, state_name=backup.ZIP_STATE_MEMBER, config_name=backup.ZIP_CONFIG_MEMBER):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(state_name, state_raw)
        archive.writestr(config_name, config_raw)
    return buffer.getvalue()


class CombinedZipBackupTests(unittest.TestCase):
    def test_roundtrip_and_archive_members(self):
        original = sample_state()
        config = {
            "spotify_client_id": "client-id",
            "interval_days": 4,
            "flask_secret_key": "session-secret",
        }
        raw = backup.zip_backup(original, config)

        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            self.assertEqual(set(archive.namelist()), {backup.ZIP_STATE_MEMBER, backup.ZIP_CONFIG_MEMBER})

        restored_state, restored_config = backup.parse_zip_backup(raw)
        self.assertEqual(restored_state.to_dict(), original.to_dict())
        self.assertEqual(restored_config, config)

    def test_rejects_invalid_archive_or_member_payloads(self):
        valid_state = backup.state_backup(sample_state())
        valid_config = backup.config_backup({"interval_days": 3})
        bad_archives = [
            b"",
            b"not a zip",
            make_zip(valid_state, valid_config, state_name="wrong-state.json"),
            make_zip(valid_state, valid_config, config_name="wrong-config.json"),
            make_zip(b"not json", valid_config),
            make_zip(valid_state, b"not json"),
            make_zip(valid_state, backup.config_backup({"interval_days": 0})),
            make_zip(backup.state_backup(State()).encode("utf-8") + b"x", valid_config),
        ]
        for raw in bad_archives:
            with self.subTest(raw=raw[:50]), self.assertRaises(backup.BackupValidationError):
                backup.parse_zip_backup(raw)

    def test_rejects_duplicate_members(self):
        valid_state = backup.state_backup(State())
        valid_config = backup.config_backup({})
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(backup.ZIP_STATE_MEMBER, valid_state)
            archive.writestr(backup.ZIP_STATE_MEMBER, valid_state)
            archive.writestr(backup.ZIP_CONFIG_MEMBER, valid_config)

        with self.assertRaises(backup.BackupValidationError):
            backup.parse_zip_backup(buffer.getvalue())


class StateBackupParsingTests(unittest.TestCase):
    def test_roundtrip(self):
        original = sample_state()
        restored = backup.parse_state_backup(backup.state_backup(original))
        self.assertEqual(restored.to_dict(), original.to_dict())

    def test_missing_keys_use_defaults(self):
        restored = backup.parse_state_backup("{}")
        self.assertEqual(restored.to_dict(), State().to_dict())

    def test_unknown_keys_are_ignored(self):
        restored = backup.parse_state_backup(json.dumps({"future_field": 1, "artists": {}}))
        self.assertEqual(restored.artists, {})

    def test_rejects_invalid_payloads(self):
        bad_payloads = [
            b"",
            b"not json",
            b"[]",
            b"1",
            b"null",
            b"NaN",
            b"\xff\xfe",
            {"artists": []},
            {"artists": {"a1": []}},
            {"artists": {"a1": {"name": 1}}},
            {"artists": {"a1": {"mb_active": "yes"}}},
            {"known_albums": []},
            {"known_albums": {"a1": "nope"}},
            {"known_albums": {"a1": {"name": 123}}},
            {"known_albums": {"a1": {"total_tracks": 1.5}}},
            {"known_albums": {"a1": {"total_tracks": True}}},
            {"known_albums": {"a1": {"auto_excluded": "true"}}},
            {"known_albums": {"a1": {"manual_override": "true"}}},
            {"known_albums": {"a1": {"added_to_playlist": 1}}},
            {"known_albums": {"a1": {"track_uris": "spotify:track:1"}}},
            {"known_albums": {"a1": {"track_uris": ["ok", 3]}}},
            {"in_progress": []},
            {"in_progress": {"due_ids": "a1"}},
            {"in_progress": {"due_ids": ["a1", 2]}},
            {"in_progress": {"processed_ids": {}}},
            {"in_progress": {"playlist_track_uris": [None]}},
            {"rate_limits": []},
            {"rate_limits": {"x": "123"}},
            {"rate_limits": {"x": 1.5}},
            {"rate_limits": {"x": True}},
            {"musicbrainz_upcoming": []},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                if isinstance(payload, (bytes, bytearray)):
                    raw = bytes(payload)
                else:
                    raw = json.dumps(payload).encode("utf-8")
                if payload == b"\xff\xfe":
                    raw = b"\xff\xfe"
                with self.assertRaises(backup.BackupValidationError):
                    backup.parse_state_backup(raw)

    def test_musicbrainz_missing_fields_use_defaults(self):
        restored = backup.parse_state_backup(json.dumps({"musicbrainz_upcoming": {"rg1": {}}}))
        self.assertIn("rg1", restored.musicbrainz_upcoming)

    def test_rejects_wrong_musicbrainz_field_types(self):
        bad = [
            {"musicbrainz_upcoming": {"rg1": {"name": 1}}},
            {"musicbrainz_upcoming": {"rg1": {"artist": []}}},
            {"musicbrainz_upcoming": {"rg1": {"release_date": 20260101}}},
            {"musicbrainz_upcoming": {"rg1": {"manual_excluded": "true"}}},
        ]
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(backup.BackupValidationError):
                backup.parse_state_backup(json.dumps(payload))


class ConfigBackupParsingTests(ContextTestCase):
    def test_roundtrip_full_config(self):
        current = core.load_config()
        raw = backup.config_backup(current)
        restored = backup.parse_config_backup(raw)
        self.assertEqual(restored, current)

    def test_minimal_config_accepted(self):
        self.assertEqual(backup.validate_config_payload({"interval_days": 3}), {"interval_days": 3})

    def test_unknown_keys_preserved(self):
        result = backup.validate_config_payload({"some_future_key": "x"})
        self.assertEqual(result["some_future_key"], "x")

    def test_rejects_wrong_types_and_values(self):
        bad = [
            [],
            "nope",
            {"spotify_client_id": 1},
            {"spotify_client_secret": None},
            {"flask_secret_key": 5},
            {"interval_days": 0},
            {"interval_days": -1},
            {"interval_days": 1.5},
            {"interval_days": "3"},
            {"interval_days": True},
            {"days_lookback": -1},
            {"days_lookback": "365"},
            {"days_lookback": False},
            {"min_request_interval": -1},
            {"min_request_interval": "10"},
            {"min_request_interval": True},
            {"smtp_port": 0},
            {"smtp_port": 65536},
            {"smtp_port": "587"},
            {"smtp_port": 587.0},
            {"verbose_logging": "true"},
            {"smtp_use_tls": 1},
            {"cron_schedule": "not cron"},
            {"cron_schedule": "0 6 * *"},
            {"cron_schedule": "60 0 * * *"},
            {"cron_schedule": 5},
            {"spotify_playlist_id": "has spaces!@#"},
            {"spotify_playlist_id": "short"},
            {"notification_email": "no-at-sign"},
            {"smtp_from": "no-at-sign"},
        ]
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(backup.BackupValidationError):
                backup.validate_config_payload(payload)

    def test_accepts_valid_optional_values(self):
        result = backup.validate_config_payload({
            "spotify_playlist_id": "a" * 22,
            "cron_schedule": "*/5 4 * * mon",
            "notification_email": "user@example.com",
            "smtp_from": "user@example.com",
            "min_request_interval": 0,
            "days_lookback": 0,
            "smtp_port": 465,
            "verbose_logging": True,
            "smtp_use_tls": False,
        })
        self.assertEqual(result["smtp_port"], 465)

    def test_rejects_invalid_json(self):
        for raw in (b"", b"nope", b"[]", b"null", b"\xff"):
            with self.subTest(raw=raw), self.assertRaises(backup.BackupValidationError):
                backup.parse_config_backup(raw)


class BackupRouteTests(ContextTestCase):
    def setUp(self):
        super().setUp()
        self.app = create_app()
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    # --- combined ZIP -----------------------------------------------------------

    def test_full_backup_download_upload_roundtrip(self):
        original_state = sample_state()
        core.save_state(original_state)
        original_config = core.load_config()
        original_config["spotify_client_id"] = "restored-client-id"
        original_config["interval_days"] = 4
        original_config["flask_secret_key"] = "restored-secret"
        core.save_config(original_config)

        download = self.client.get("/settings/backup/download")

        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.mimetype, "application/zip")
        disposition = download.headers["Content-Disposition"]
        self.assertIn("attachment", disposition)
        self.assertIn(".zip", disposition)
        self.assertEqual(download.headers["Cache-Control"], "no-store")
        self.assertEqual(download.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(download.data[:2], b"PK")

        core.save_state(State())
        changed_config = core.load_config()
        changed_config["spotify_client_id"] = "changed"
        changed_config["interval_days"] = 99
        core.save_config(changed_config)

        response = self.client.post(
            "/settings/backup/upload",
            data={"file": (io.BytesIO(download.data), "backup.zip", "application/zip")},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(core.load_state().to_dict(), original_state.to_dict())
        loaded_config = core.load_config()
        self.assertEqual(loaded_config["spotify_client_id"], "restored-client-id")
        self.assertEqual(loaded_config["interval_days"], 4)
        self.assertEqual(loaded_config["flask_secret_key"], "restored-secret")
        self.assertEqual(self.app.secret_key, "restored-secret")

    def test_full_backup_upload_rejects_invalid_without_changing_anything(self):
        original_state = sample_state()
        core.save_state(original_state)
        original_config = core.load_config()
        before_state = core.load_state().to_dict()
        before_config = original_config.copy()

        # Valid state member + invalid settings member must reject the whole ZIP.
        raw = make_zip(
            backup.state_backup(original_state),
            backup.config_backup({"interval_days": 0}),
        )
        response = upload_json(self.client, "/settings/backup/upload", raw, raw=raw, filename="backup.zip")

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Invalid backup", response.data)
        self.assertEqual(core.load_state().to_dict(), before_state)
        self.assertEqual(core.load_config(), before_config)

    def test_full_backup_upload_requires_file(self):
        response = self.client.post("/settings/backup/upload", data={})
        self.assertEqual(response.status_code, 400)

    def test_validation_error_details_are_logged_not_returned(self):
        sensitive_detail = "SENSITIVE_PARSER_DETAIL /private/parser/internals"
        cases = [
            ("/settings/backup/upload", "parse_zip_backup"),
            ("/settings/state/upload", "parse_state_backup"),
            ("/settings/config/upload", "parse_config_backup"),
        ]
        for url, parser_name in cases:
            with self.subTest(url=url):
                server_logs = []
                error = core.backup.BackupValidationError(sensitive_detail)
                with patch.object(core.backup, parser_name, side_effect=error), patch.object(
                    core, "log", side_effect=server_logs.append
                ):
                    response = self.client.post(
                        url,
                        data={"file": (io.BytesIO(b"{}"), "backup", "application/json")},
                    )

                page = response.get_data(as_text=True)
                self.assertEqual(response.status_code, 400)
                self.assertIn("Invalid backup", page)
                self.assertIn("check server logs for details", page)
                self.assertNotIn(sensitive_detail, page)
                self.assertTrue(any(sensitive_detail in message for message in server_logs))

    def test_full_backup_upload_refused_while_scan_running(self):
        raw = backup.zip_backup(sample_state(), core.load_config())
        self.assertTrue(core.run_lock.acquire(blocking=False))
        try:
            response = upload_json(self.client, "/settings/backup/upload", raw, raw=raw, filename="backup.zip")
        finally:
            core.run_lock.release()
        self.assertEqual(response.status_code, 409)

    # --- state -----------------------------------------------------------------

    def test_state_download_returns_attachment_with_all_sections(self):
        core.save_state(sample_state())
        response = self.client.get("/settings/state/download")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/json")
        disposition = response.headers["Content-Disposition"]
        self.assertIn("attachment", disposition)
        self.assertIn("spotify-state.json", disposition)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

        data = json.loads(response.data)
        self.assertEqual(set(data.keys()), {
            "artists", "known_albums", "in_progress", "rate_limits", "musicbrainz_upcoming",
        })
        included = data["known_albums"]["alb_included"]
        excluded = data["known_albums"]["alb_excluded"]
        self.assertIs(included["manual_override"], True)
        self.assertIs(excluded["manual_override"], False)
        self.assertEqual(data["artists"]["art1"]["name"], "Radiohead")
        self.assertIs(data["artists"]["art1"]["mb_active"], False)
        self.assertIs(data["musicbrainz_upcoming"]["rg1"]["manual_excluded"], True)
        self.assertEqual(data["rate_limits"], {"GET /me/following": 1234567890})

    def test_state_download_empty_state(self):
        response = self.client.get("/settings/state/download")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertEqual(data["known_albums"], {})

    def test_state_upload_restores_state_and_replaces_current(self):
        core.save_state(State(known_albums={"old": sample_album("old")}))
        backup_payload = sample_state().to_dict()
        backup_payload["known_albums"]["alb_included"]["manual_override"] = True
        backup_payload["known_albums"]["alb_excluded"]["manual_override"] = False

        response = upload_json(
            self.client, "/settings/state/upload", backup_payload, filename="spotify-state.json",
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("/settings", response.location)
        loaded = core.load_state()
        self.assertNotIn("old", loaded.known_albums)
        self.assertIs(loaded.known_albums["alb_included"].manual_override, True)
        self.assertIs(loaded.known_albums["alb_excluded"].manual_override, False)
        self.assertIs(loaded.musicbrainz_upcoming["rg1"].manual_excluded, True)
        self.assertEqual(loaded.artists["art1"].name, "Radiohead")

    def test_state_download_upload_roundtrip(self):
        original = sample_state()
        core.save_state(original)
        download = self.client.get("/settings/state/download")

        core.save_state(State())
        response = self.client.post(
            "/settings/state/upload",
            data={"file": (io.BytesIO(download.data), "spotify-state.json", "application/json")},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(core.load_state().to_dict(), original.to_dict())

    def test_state_upload_rejects_invalid_and_leaves_state_untouched(self):
        original = sample_state()
        core.save_state(original)
        before = core.load_state().to_dict()

        bad_uploads = [
            b"not json",
            b"[]",
            json.dumps({"artists": []}).encode(),
            json.dumps({"known_albums": {"a": {"manual_override": "yes"}}}).encode(),
            json.dumps({"rate_limits": {"x": "later"}}).encode(),
        ]
        for raw in bad_uploads:
            with self.subTest(raw=raw):
                response = upload_json(self.client, "/settings/state/upload", raw, raw=raw)
                self.assertEqual(response.status_code, 400)
                self.assertIn(b"Invalid backup", response.data)
                self.assertEqual(core.load_state().to_dict(), before)

    def test_state_upload_requires_file(self):
        response = self.client.post("/settings/state/upload", data={})
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Invalid backup", response.data)

    def test_state_upload_rejects_empty_file(self):
        response = upload_json(self.client, "/settings/state/upload", b"", raw=b"")
        self.assertEqual(response.status_code, 400)

    def test_state_upload_refused_while_scan_running(self):
        payload = sample_state().to_dict()
        core.save_state(State())
        self.assertTrue(core.run_lock.acquire(blocking=False))
        try:
            response = upload_json(self.client, "/settings/state/upload", payload)
        finally:
            core.run_lock.release()

        self.assertEqual(response.status_code, 409)
        self.assertEqual(core.load_state().to_dict(), State().to_dict())

    # --- config ------------------------------------------------------------------

    def test_config_download_returns_attachment_with_settings_and_secrets(self):
        self.write_config({
            "spotify_client_id": "client-id",
            "spotify_client_secret": "client-secret",
            "spotify_playlist_id": "a" * 22,
            "smtp_password": "smtp-secret",
            "smtp_username": "user@example.com",
            "smtp_from": "user@example.com",
            "notification_email": "user@example.com",
            "flask_secret_key": "session-secret",
        })
        response = self.client.get("/settings/config/download")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/json")
        disposition = response.headers["Content-Disposition"]
        self.assertIn("attachment", disposition)
        self.assertIn("app-config.json", disposition)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

        data = json.loads(response.data)
        self.assertEqual(data["spotify_client_id"], "client-id")
        self.assertEqual(data["spotify_client_secret"], "client-secret")
        self.assertEqual(data["smtp_password"], "smtp-secret")
        self.assertEqual(data["flask_secret_key"], "session-secret")
        self.assertEqual(data["interval_days"], self.config["interval_days"])

    def test_config_upload_restores_settings(self):
        current = core.load_config()
        backup_payload = current.copy()
        backup_payload.update({
            "spotify_client_id": "new-client-id",
            "spotify_client_secret": "new-client-secret",
            "spotify_playlist_id": "b" * 22,
            "interval_days": 9,
            "days_lookback": 120,
            "min_request_interval": 2.5,
            "cron_schedule": "30 5 * * *",
            "public_base_url": "https://example.com",
            "flask_secret_key": "restored-session-secret",
            "smtp_password": "restored-smtp-password",
        })

        response = upload_json(
            self.client, "/settings/config/upload", backup_payload, filename="app-config.json",
        )

        self.assertEqual(response.status_code, 302)
        loaded = core.load_config()
        self.assertEqual(loaded["spotify_client_id"], "new-client-id")
        self.assertEqual(loaded["spotify_client_secret"], "new-client-secret")
        self.assertEqual(loaded["spotify_playlist_id"], "b" * 22)
        self.assertEqual(loaded["interval_days"], 9)
        self.assertEqual(loaded["days_lookback"], 120)
        self.assertEqual(loaded["min_request_interval"], 2.5)
        self.assertEqual(loaded["cron_schedule"], "30 5 * * *")
        self.assertEqual(loaded["smtp_password"], "restored-smtp-password")
        self.assertEqual(loaded["flask_secret_key"], "restored-session-secret")
        self.assertEqual(self.app.secret_key, "restored-session-secret")

    def test_config_download_upload_roundtrip(self):
        self.write_config({"spotify_client_id": "x", "interval_days": 4})
        download = self.client.get("/settings/config/download")

        response = self.client.post(
            "/settings/config/upload",
            data={"file": (io.BytesIO(download.data), "app-config.json", "application/json")},
        )
        self.assertEqual(response.status_code, 302)

    def test_config_upload_keeps_keys_not_present_in_backup(self):
        current = core.load_config()
        current["smtp_password"] = "keep-me"
        core.save_config(current)

        response = upload_json(self.client, "/settings/config/upload", {"interval_days": 5})

        self.assertEqual(response.status_code, 302)
        loaded = core.load_config()
        self.assertEqual(loaded["interval_days"], 5)
        self.assertEqual(loaded["smtp_password"], "keep-me")

    def test_config_upload_rejects_invalid_and_leaves_config_untouched(self):
        self.write_config({"interval_days": 3})
        before = core.load_config()

        bad_uploads = [
            b"not json",
            b"[]",
            json.dumps({"interval_days": 0}).encode(),
            json.dumps({"interval_days": "3"}).encode(),
            json.dumps({"smtp_port": "587"}).encode(),
            json.dumps({"smtp_port": 70000}).encode(),
            json.dumps({"cron_schedule": "bad"}).encode(),
            json.dumps({"spotify_client_id": 3}).encode(),
            json.dumps({"notification_email": "nope"}).encode(),
            json.dumps({"spotify_playlist_id": "bad id!"}).encode(),
            json.dumps({"min_request_interval": -1}).encode(),
            json.dumps({"verbose_logging": "true"}).encode(),
        ]
        for raw in bad_uploads:
            with self.subTest(raw=raw):
                response = upload_json(self.client, "/settings/config/upload", raw, raw=raw)
                self.assertEqual(response.status_code, 400)
                self.assertIn(b"Invalid backup", response.data)
                self.assertEqual(core.load_config(), before)

    def test_config_upload_requires_file(self):
        response = self.client.post("/settings/config/upload", data={})
        self.assertEqual(response.status_code, 400)

    # --- settings page ------------------------------------------------------------

    def test_settings_page_offers_backup_and_restore(self):
        response = self.client.get("/settings")
        page = response.get_data(as_text=True)
        self.assertIn("Backup", page)
        self.assertIn("Restore", page)
        self.assertIn("/settings/backup/download", page)
        self.assertIn("/settings/backup/upload", page)
        self.assertIn("/settings/state/download", page)
        self.assertIn("/settings/state/upload", page)
        self.assertIn("/settings/config/download", page)
        self.assertIn("/settings/config/upload", page)
        self.assertIn('name="file"', page)
        self.assertIn('enctype="multipart/form-data"', page)


if __name__ == "__main__":
    unittest.main()
