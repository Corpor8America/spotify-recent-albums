import logging
import logging.handlers
import tempfile
import unittest
from pathlib import Path

from spotify_core.logging import (
    LOG_FILENAME,
    clear_logs,
    configure_logging,
    get_log_file_path,
    get_log_retention_days,
    get_persisted_logs,
    get_recent_logs,
    list_log_files,
    log,
    read_log_file,
    reset_logging,
)


class LogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self._tmp.name)
        reset_logging()
        configure_logging(log_dir=self.log_dir)
        clear_logs()

    def tearDown(self):
        reset_logging()
        self._tmp.cleanup()

    def test_log_appends_line(self):
        log("test message")
        logs = get_recent_logs()
        self.assertTrue(any("test message" in line for line in logs))

    def test_log_with_fields(self):
        log("fetching albums", artist_id="abc")
        logs = get_recent_logs()
        self.assertTrue(any('"artist_id": "abc"' in line for line in logs))

    def test_clear_logs_empties(self):
        log("hello")
        clear_logs()
        self.assertEqual(len(get_recent_logs()), 0)

    def test_log_is_persisted_to_disk(self):
        log("persisted message", artist_id="xyz")
        self.assertEqual(get_log_file_path(), self.log_dir / "spotify-recent-albums.log")
        contents = get_persisted_logs()
        self.assertIsNotNone(contents)
        self.assertIn("persisted message", contents)
        self.assertIn('"artist_id": "xyz"', contents)

    def test_ring_buffer_is_seeded_from_persisted_log(self):
        log("before restart")
        reset_logging()
        clear_logs()

        configure_logging(log_dir=self.log_dir)

        self.assertTrue(any("before restart" in line for line in get_recent_logs()))
        # Seeded lines keep the dashboard's short timestamp format (HH:MM:SS ...),
        # not the file's full "YYYY-MM-DD ..." prefix.
        self.assertTrue(all(not (len(line) > 10 and line[4] == "-" and line[10] == " ") for line in get_recent_logs()))

    def test_retention_is_configurable(self):
        reset_logging()
        configure_logging(log_dir=self.log_dir, retention_days=7)
        logger = logging.getLogger("spotify_core")
        file_handlers = [
            h for h in logger.handlers
            if isinstance(h, logging.handlers.TimedRotatingFileHandler)
        ]
        self.assertEqual(len(file_handlers), 1)
        self.assertEqual(file_handlers[0].backupCount, 7)
        self.assertEqual(get_log_retention_days(), 7)


class PastLogsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self._tmp.name)
        reset_logging()
        configure_logging(log_dir=self.log_dir)
        clear_logs()

    def tearDown(self):
        reset_logging()
        self._tmp.cleanup()

    def _write(self, name, text="past log\n"):
        path = self.log_dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_lists_current_and_rotated_logs_newest_first(self):
        log("today")
        self._write(f"{LOG_FILENAME}.2026-12-09", "older\n")
        self._write(f"{LOG_FILENAME}.2026-12-10", "newer\n")
        self._write("unrelated.log", "noise\n")
        self._write(f"{LOG_FILENAME}.bak", "noise\n")
        self._write(f"{LOG_FILENAME}.2026-12-10.txt", "noise\n")

        files = list_log_files()
        names = [f["name"] for f in files]

        self.assertEqual(names[0], LOG_FILENAME)
        self.assertTrue(files[0]["is_current"])
        self.assertEqual(
            [n for n in names if n != LOG_FILENAME],
            [f"{LOG_FILENAME}.2026-12-10", f"{LOG_FILENAME}.2026-12-09"],
        )
        rotated = files[1]
        self.assertEqual(rotated["date"], "2026-12-10")
        self.assertFalse(rotated["is_current"])
        self.assertGreater(rotated["size_bytes"], 0)
        self.assertTrue(rotated["size_display"])
        self.assertTrue(rotated["modified_display"].endswith("UTC"))
        self.assertNotIn("unrelated.log", names)

    def test_list_log_files_empty_directory(self):
        self.assertEqual(list_log_files(), [])
        # The current file is only listed once it exists on disk.
        log("hello")
        self.assertTrue(any(f["name"] == LOG_FILENAME for f in list_log_files()))

    def test_read_rotated_log_file(self):
        self._write(f"{LOG_FILENAME}.2026-12-10", "line from yesterday\n")
        self.assertEqual(
            read_log_file(f"{LOG_FILENAME}.2026-12-10"), "line from yesterday\n")

    def test_read_current_log_file(self):
        log("current message")
        contents = read_log_file(LOG_FILENAME)
        self.assertIsNotNone(contents)
        self.assertIn("current message", contents)

    def test_read_log_file_rejects_unknown_and_unsafe_names(self):
        self._write(f"{LOG_FILENAME}.2026-12-10", "secret\n")
        bad_names = [
            "",
            ".",
            "..",
            "spotify-recent-albums.log.",
            f"{LOG_FILENAME}.2026-12-10.txt",
            f"{LOG_FILENAME}.2026-12-1",
            f"{LOG_FILENAME}.2026-12-10/..",
            f"{LOG_FILENAME}/..",
            f"../{LOG_FILENAME}",
            f"{LOG_FILENAME}/../{LOG_FILENAME}",
            f".\\{LOG_FILENAME}",
            f"{LOG_FILENAME}\\..",
            f"{LOG_FILENAME}.2026-12-10\\..",
            "unrelated.log",
            LOG_FILENAME + ".2026-12-10\x00",
            None,
            123,
        ]
        for name in bad_names:
            self.assertIsNone(read_log_file(name), repr(name))

    def test_read_missing_rotated_log_file_returns_none(self):
        self.assertIsNone(read_log_file(f"{LOG_FILENAME}.2026-12-10"))

    def test_symlinked_log_files_are_ignored(self):
        outside = self.log_dir.parent / "outside-secret.txt"
        outside.write_text("secret\n", encoding="utf-8")
        name = f"{LOG_FILENAME}.2026-12-10"
        try:
            (self.log_dir / name).symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not permitted on this platform")
        self.assertIsNone(read_log_file(name))
        self.assertNotIn(name, [f["name"] for f in list_log_files()])

    def test_retention_defaults_to_14_days(self):
        self.assertEqual(get_log_retention_days(), 14)


if __name__ == "__main__":
    unittest.main()
