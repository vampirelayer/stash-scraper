"""Persistent scheduling state for Performer metadata scraping."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from metadata_common import AutomationError, STASHDB_DOMAIN, TPDB_DOMAINS, is_blank


STATE_DB_PATH = Path(__file__).resolve().parent / "state" / "performer_scrape_state.sqlite"
PROFILE_FIELDS = (
    "disambiguation",
    "gender",
    "birthdate",
    "ethnicity",
    "country",
    "eye_color",
    "hair_color",
    "height_cm",
    "measurements",
    "fake_tits",
    "penis_length",
    "circumcised",
    "career_start",
    "career_end",
    "tattoos",
    "piercings",
    "details",
    "death_date",
    "weight",
)


def has_stash_box_id(performer: dict[str, Any], domains: tuple[str, ...]) -> bool:
    for entry in performer.get("stash_ids") or []:
        endpoint = str((entry or {}).get("endpoint") or "").casefold()
        stash_id = str((entry or {}).get("stash_id") or "").strip()
        if stash_id and any(domain in endpoint for domain in domains):
            return True
    return False


def performer_missing_metadata(performer: dict[str, Any]) -> list[str]:
    missing = [field for field in PROFILE_FIELDS if is_blank(performer.get(field))]
    if is_blank(performer.get("name")):
        missing.append("name")
    image_path = str(performer.get("image_path") or "").strip()
    if image_path:
        default_image = any(
            value.casefold() == "true"
            for value in parse_qs(urlsplit(image_path).query).get("default", [])
        )
    else:
        default_image = True
    if default_image:
        missing.append("image")
    return missing


def performer_missing_fields(performer: dict[str, Any]) -> list[str]:
    missing = performer_missing_metadata(performer)
    if str(performer.get("image_path") or "").strip() == "pending":
        missing.append("image")
    if not has_stash_box_id(performer, (STASHDB_DOMAIN,)):
        missing.append("stashdb_id")
    if not has_stash_box_id(performer, TPDB_DOMAINS):
        missing.append("tpdb_id")
    return missing


def performer_signature(performer: dict[str, Any]) -> str:
    state_fields = (
        "id",
        "name",
        *PROFILE_FIELDS,
        "alias_list",
        "urls",
        "stash_ids",
        "image_path",
    )
    state = {field: performer.get(field) for field in state_fields}
    encoded = json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _utc_datetime(value: datetime | None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class PerformerScrapeState:
    """Stores per-Performer attempt state and retry eligibility in SQLite."""

    def __init__(
        self,
        path: Path | str = STATE_DB_PATH,
        *,
        read_only: bool = False,
    ) -> None:
        self.path = Path(path)
        self._last_attempted_at: dict[str, datetime] = {}
        try:
            if read_only and self.path.exists():
                self.connection = sqlite3.connect(
                    f"{self.path.resolve().as_uri()}?mode=ro",
                    uri=True,
                )
            elif read_only:
                self.connection = sqlite3.connect(":memory:")
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.connection = sqlite3.connect(self.path)
            if not read_only or not self.path.exists():
                self.connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS performer_scrape_state (
                        performer_id TEXT PRIMARY KEY,
                        performer_name TEXT NOT NULL,
                        input_signature TEXT NOT NULL,
                        status TEXT NOT NULL,
                        missing_fields TEXT NOT NULL,
                        last_attempted_at TEXT NOT NULL,
                        next_attempt_at TEXT NOT NULL,
                        waybig_headshot_status TEXT NOT NULL DEFAULT 'not_recorded'
                    )
                    """
                )
                columns = {
                    row[1]
                    for row in self.connection.execute(
                        "PRAGMA table_info(performer_scrape_state)"
                    )
                }
                if "waybig_headshot_status" not in columns:
                    self.connection.execute(
                        "ALTER TABLE performer_scrape_state ADD COLUMN "
                        "waybig_headshot_status TEXT NOT NULL DEFAULT 'not_recorded'"
                    )
                self.connection.commit()
        except (OSError, sqlite3.Error) as error:
            raise AutomationError(f"Could not open Performer state database: {error}") from error

    def __enter__(self) -> PerformerScrapeState:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self.connection.close()

    def should_process(
        self,
        performer: dict[str, Any],
        *,
        force: bool = False,
        now: datetime | None = None,
    ) -> bool:
        performer_id = str(performer.get("id") or "")
        if not performer_id:
            return True
        try:
            row = self.connection.execute(
                """
                SELECT input_signature, next_attempt_at, last_attempted_at
                FROM performer_scrape_state
                WHERE performer_id = ?
                """,
                (performer_id,),
            ).fetchone()
        except sqlite3.Error as error:
            raise AutomationError(f"Could not read Performer state: {error}") from error
        if not row:
            self._last_attempted_at[performer_id] = datetime.min.replace(
                tzinfo=timezone.utc
            )
            return True
        try:
            last_attempted = datetime.fromisoformat(row[2])
        except (TypeError, ValueError):
            last_attempted = datetime.min.replace(tzinfo=timezone.utc)
        self._last_attempted_at[performer_id] = _utc_datetime(last_attempted)
        if force or row[0] != performer_signature(performer):
            return True
        try:
            next_attempt = datetime.fromisoformat(row[1])
        except (TypeError, ValueError):
            return True
        return _utc_datetime(now) >= _utc_datetime(next_attempt)

    def last_attempted_at(self, performer: dict[str, Any]) -> datetime:
        performer_id = str(performer.get("id") or "")
        return self._last_attempted_at.get(
            performer_id, datetime.min.replace(tzinfo=timezone.utc)
        )

    def record(
        self,
        performer: dict[str, Any],
        *,
        had_error: bool = False,
        waybig_headshot_status: str = "not_recorded",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        attempted_at = _utc_datetime(now)
        missing = performer_missing_fields(performer)
        status = "error" if had_error else ("incomplete" if missing else "complete")
        retry_days = {"error": 1, "incomplete": 7, "complete": 90}[status]
        next_attempt = attempted_at + timedelta(days=retry_days)
        performer_id = str(performer.get("id") or "")
        if not performer_id:
            raise AutomationError("Cannot record Performer state without a Stash ID")
        try:
            self.connection.execute(
                """
                INSERT INTO performer_scrape_state (
                    performer_id, performer_name, input_signature, status,
                    missing_fields, last_attempted_at, next_attempt_at,
                    waybig_headshot_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(performer_id) DO UPDATE SET
                    performer_name = excluded.performer_name,
                    input_signature = excluded.input_signature,
                    status = excluded.status,
                    missing_fields = excluded.missing_fields,
                    last_attempted_at = excluded.last_attempted_at,
                    next_attempt_at = excluded.next_attempt_at,
                    waybig_headshot_status = excluded.waybig_headshot_status
                """,
                (
                    performer_id,
                    str(performer.get("name") or ""),
                    performer_signature(performer),
                    status,
                    json.dumps(missing),
                    attempted_at.isoformat(),
                    next_attempt.isoformat(),
                    waybig_headshot_status,
                ),
            )
            self.connection.commit()
        except sqlite3.Error as error:
            raise AutomationError(f"Could not save Performer state: {error}") from error
        return {
            "status": status,
            "missing_fields": missing,
            "last_attempted_at": attempted_at,
            "next_attempt_at": next_attempt,
            "waybig_headshot_status": waybig_headshot_status,
        }
