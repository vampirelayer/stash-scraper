import logging
import tempfile
import unittest
from pathlib import Path

from metadata_logging import LOG, configure_logging


class MetadataLoggingTests(unittest.TestCase):
    def test_warning_and_error_file_contains_warnings_and_errors_only(self):
        original_handlers = list(LOG.handlers)
        original_level = LOG.level
        LOG.handlers.clear()
        try:
            with tempfile.TemporaryDirectory() as directory:
                log_dir = Path(directory)
                configure_logging(log_dir)
                LOG.info("informational message")
                LOG.warning("warning message")
                LOG.error("error message")
                for handler in LOG.handlers:
                    handler.flush()

                main_log = (log_dir / "metadata_automation.log").read_text(
                    encoding="utf-8"
                )
                issues_log = (
                    log_dir / "metadata_automation_warnings_errors.log"
                ).read_text(encoding="utf-8")

                self.assertIn("informational message", main_log)
                self.assertIn("warning message", main_log)
                self.assertIn("error message", main_log)
                self.assertNotIn("informational message", issues_log)
                self.assertIn("warning message", issues_log)
                self.assertIn("error message", issues_log)
        finally:
            for handler in LOG.handlers:
                handler.close()
            LOG.handlers.clear()
            LOG.handlers.extend(original_handlers)
            LOG.setLevel(original_level)


if __name__ == "__main__":
    unittest.main()
