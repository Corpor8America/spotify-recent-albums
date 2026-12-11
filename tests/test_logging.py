import logging
import logging.handlers
import tempfile
import unittest
from pathlib import Path

from spotify_core.logging import (
    clear_logs,
    configure_logging,
    get_log_file_path,
    get_persisted_logs,
    get_recent_logs,
    log,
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


if __name__ == "__main__":
    unittest.main()
