import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from performer_scrape_state import (
    PerformerScrapeState,
    performer_missing_fields,
)


def complete_performer() -> dict[str, object]:
    return {
        "id": "42",
        "name": "Complete Performer",
        "disambiguation": "Profile",
        "gender": "FEMALE",
        "birthdate": "1980-01-01",
        "ethnicity": "Unknown",
        "country": "US",
        "eye_color": "Brown",
        "hair_color": "Brown",
        "height_cm": 170,
        "measurements": "34-24-34",
        "fake_tits": "No",
        "penis_length": 0,
        "circumcised": "UNCUT",
        "career_start": "2000",
        "career_end": "2010",
        "tattoos": "None",
        "piercings": "None",
        "details": "Profile details",
        "death_date": "Unknown",
        "weight": 60,
        "image_path": "/performer/42/image",
        "stash_ids": [
            {"endpoint": "https://stashdb.org/graphql", "stash_id": "stash-42"},
            {"endpoint": "https://theporndb.net/graphql", "stash_id": "tpdb-42"},
        ],
    }


class PerformerScrapeStateTests(unittest.TestCase):
    def test_read_only_state_without_database_does_not_create_a_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite"
            with PerformerScrapeState(path, read_only=True) as state:
                self.assertTrue(state.should_process(complete_performer()))
            self.assertFalse(path.exists())

    def test_write_open_migrates_older_state_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite"
            connection = sqlite3.connect(path)
            connection.execute(
                """
                CREATE TABLE performer_scrape_state (
                    performer_id TEXT PRIMARY KEY,
                    performer_name TEXT NOT NULL,
                    input_signature TEXT NOT NULL,
                    status TEXT NOT NULL,
                    missing_fields TEXT NOT NULL,
                    last_attempted_at TEXT NOT NULL,
                    next_attempt_at TEXT NOT NULL
                )
                """
            )
            connection.commit()
            connection.close()

            with PerformerScrapeState(path) as state:
                recorded = state.record(
                    complete_performer(),
                    waybig_headshot_status="image_applied",
                )

            self.assertEqual(recorded["waybig_headshot_status"], "image_applied")

    def test_complete_record_waits_90_days_and_state_persists(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite"
            performer = complete_performer()
            with PerformerScrapeState(path) as state:
                self.assertTrue(state.should_process(performer, now=now))
                recorded = state.record(
                    performer,
                    waybig_headshot_status="image_applied",
                    now=now,
                )
                self.assertEqual(recorded["status"], "complete")
                stored_status = state.connection.execute(
                    "SELECT waybig_headshot_status FROM performer_scrape_state "
                    "WHERE performer_id = ?",
                    ("42",),
                ).fetchone()
                self.assertEqual(stored_status[0], "image_applied")
                self.assertFalse(
                    state.should_process(
                        performer, now=now + timedelta(days=89, hours=23)
                    )
                )
                self.assertTrue(
                    state.should_process(performer, now=now + timedelta(days=90))
                )

            with PerformerScrapeState(path) as reopened:
                self.assertFalse(
                    reopened.should_process(
                        performer, now=now + timedelta(days=30)
                    )
                )

    def test_incomplete_records_retry_weekly_and_errors_retry_next_day(self):
        now = datetime(2026, 2, 1, tzinfo=timezone.utc)
        performer = complete_performer()
        performer["details"] = ""
        with tempfile.TemporaryDirectory() as directory:
            with PerformerScrapeState(Path(directory) / "state.sqlite") as state:
                incomplete = state.record(performer, now=now)
                self.assertEqual(incomplete["status"], "incomplete")
                self.assertEqual(incomplete["missing_fields"], ["details"])
                self.assertFalse(
                    state.should_process(performer, now=now + timedelta(days=6))
                )
                self.assertTrue(
                    state.should_process(performer, now=now + timedelta(days=7))
                )

                errored = state.record(performer, had_error=True, now=now)
                self.assertEqual(errored["status"], "error")
                self.assertTrue(
                    state.should_process(performer, now=now + timedelta(days=1))
                )
                self.assertFalse(
                    state.should_process(
                        performer, now=now + timedelta(hours=23, minutes=59)
                    )
                )

    def test_changed_metadata_and_force_make_a_record_eligible_immediately(self):
        now = datetime(2026, 3, 1, tzinfo=timezone.utc)
        performer = complete_performer()
        with tempfile.TemporaryDirectory() as directory:
            with PerformerScrapeState(Path(directory) / "state.sqlite") as state:
                state.record(performer, now=now)
                self.assertFalse(
                    state.should_process(performer, now=now + timedelta(days=1))
                )

                changed = dict(performer, details="Manually updated")
                self.assertTrue(
                    state.should_process(changed, now=now + timedelta(days=1))
                )
                self.assertTrue(
                    state.should_process(
                        performer, force=True, now=now + timedelta(days=1)
                    )
                )

    def test_batch_order_prioritizes_never_attempted_then_oldest_attempt(self):
        now = datetime(2026, 3, 1, tzinfo=timezone.utc)
        first = complete_performer()
        second = dict(first, id="43")
        third = dict(first, id="44")
        with tempfile.TemporaryDirectory() as directory:
            with PerformerScrapeState(Path(directory) / "state.sqlite") as state:
                state.record(second, now=now)
                state.record(first, now=now + timedelta(days=1))
                performers = [first, second, third]
                for performer in performers:
                    self.assertTrue(
                        state.should_process(performer, force=True, now=now)
                    )
                performers.sort(key=state.last_attempted_at)

        self.assertEqual([performer["id"] for performer in performers], ["44", "43", "42"])

    def test_image_placeholder_and_missing_provider_ids_are_incomplete(self):
        performer = complete_performer()
        performer["image_path"] = "pending"
        performer["stash_ids"] = []

        self.assertEqual(
            performer_missing_fields(performer),
            ["image", "stashdb_id", "tpdb_id"],
        )


if __name__ == "__main__":
    unittest.main()
