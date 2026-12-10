#!/usr/bin/env python3
"""Fill missing Performer metadata from Stash-configured providers."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from metadata_common import (
    LOG,
    STASHDB_DOMAIN,
    TPDB_DOMAINS,
    AutomationError,
    ConfigurationError,
    StashClient,
    is_blank,
    load_dotenv,
    merge_unique,
    normalize_name,
    parse_float,
    parse_height_cm,
    parse_weight_kg,
    select_exact_match,
    stash_id_for,
    url_has_host,
    image_data_url,
)
from metadata_logging import configure_logging
from performer_scrape_state import (
    PerformerScrapeState,
    has_stash_box_id,
    performer_missing_metadata,
)


PERFORMER_SCRAPERS_QUERY = """
query MetadataAutomationPerformerScrapers {
  listScrapers(types: [PERFORMER]) { id name }
}
"""

STASH_BOXES_QUERY = """
query MetadataAutomationStashBoxes {
  configuration {
    general {
      stashBoxes { endpoint name }
    }
  }
}
"""

PERFORMER_SCRAPE_QUERY = """
query MetadataAutomationScrapePerformer(
  $source: ScraperSourceInput!
  $input: ScrapeSinglePerformerInput!
) {
  scrapeSinglePerformer(source: $source, input: $input) {
    stored_id remote_site_id name disambiguation gender urls birthdate ethnicity country
    eye_color hair_color height measurements fake_tits penis_length circumcised
    career_start career_end tattoos piercings aliases image images details death_date weight
  }
}
"""

PERFORMER_URL_SCRAPE_QUERY = """
query MetadataAutomationScrapePerformerURL($url: String!) {
  scrapePerformerURL(url: $url) {
    stored_id remote_site_id name disambiguation gender urls birthdate ethnicity country
    eye_color hair_color height measurements fake_tits penis_length circumcised
    career_start career_end tattoos piercings aliases image images details death_date weight
  }
}
"""


def merge_stash_ids(
    existing: list[dict[str, Any]] | None, endpoint: str, remote_id: str
) -> list[dict[str, str]]:
    result = [
        {
            "endpoint": str(item.get("endpoint") or ""),
            "stash_id": str(item.get("stash_id") or ""),
        }
        for item in existing or []
        if item.get("endpoint") and item.get("stash_id")
    ]
    if not any(
        item["endpoint"].casefold() == endpoint.casefold()
        and item["stash_id"] == remote_id
        for item in result
    ):
        existing_for_endpoint = [
            item for item in result if item["endpoint"].casefold() == endpoint.casefold()
        ]
        if not existing_for_endpoint:
            result.append({"endpoint": endpoint, "stash_id": remote_id})
    return result


def normalize_stashdb_id(value: str) -> str:
    value = value.strip()
    if "://" in value:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not url_has_host(
            value, STASHDB_DOMAIN
        ):
            raise ValueError("must be a StashDB performer UUID or profile URL")
        match = re.fullmatch(r"/performers/([0-9a-fA-F-]+)", parsed.path.rstrip("/"))
        if not match:
            raise ValueError("URL must point to a StashDB /performers/{id} profile")
        value = match.group(1)
    if not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        value,
    ):
        raise ValueError("must be a valid StashDB Performer UUID or profile URL")
    return value.casefold()


def performer_stashdb_id(performer: dict[str, Any]) -> str:
    existing_id = stash_id_for(performer, STASHDB_DOMAIN)
    if existing_id:
        return existing_id.casefold()
    for url in performer.get("urls") or []:
        if not url_has_host(url, STASHDB_DOMAIN):
            continue
        try:
            return normalize_stashdb_id(str(url))
        except ValueError:
            continue
    return ""


def select_stashdb_candidate(
    candidates: list[dict[str, Any]],
    expected_id: str,
) -> tuple[dict[str, Any] | None, str]:
    matches = [
        candidate
        for candidate in candidates
        if str(
            candidate.get("remote_site_id") or candidate.get("stored_id") or ""
        ).casefold()
        == expected_id.casefold()
    ]
    if len(matches) > 1:
        return None, "ambiguous_id"
    if not matches:
        return None, "id_not_found"
    return matches[0], "id_exact"


def build_performer_update(
    current: dict[str, Any],
    scraped: dict[str, Any],
    source_endpoint: str | None,
) -> dict[str, Any]:
    update: dict[str, Any] = {"id": str(current["id"])}
    string_fields = (
        "disambiguation",
        "birthdate",
        "ethnicity",
        "country",
        "eye_color",
        "hair_color",
        "measurements",
        "fake_tits",
        "career_start",
        "career_end",
        "tattoos",
        "piercings",
        "details",
        "death_date",
    )
    for field in string_fields:
        value = str(scraped.get(field) or "").strip()
        if (
            is_blank(current.get(field))
            and value
            and value.casefold() not in {"none", "null"}
        ):
            update[field] = value

    gender = (
        str(scraped.get("gender") or "")
        .strip()
        .upper()
        .replace(" ", "_")
        .replace("-", "_")
    )
    allowed_genders = {
        "MALE",
        "FEMALE",
        "TRANSGENDER_MALE",
        "TRANSGENDER_FEMALE",
        "INTERSEX",
        "NON_BINARY",
    }
    if is_blank(current.get("gender")) and gender in allowed_genders:
        update["gender"] = gender
    circumcised = str(scraped.get("circumcised") or "").strip().upper()
    if is_blank(current.get("circumcised")) and circumcised in ("CUT", "UNCUT"):
        update["circumcised"] = circumcised
    if current.get("height_cm") is None:
        height_cm = parse_height_cm(scraped.get("height"))
        if height_cm is not None:
            update["height_cm"] = height_cm
    if current.get("weight") is None:
        weight = parse_weight_kg(scraped.get("weight"))
        if weight is not None:
            update["weight"] = weight
    if current.get("penis_length") is None:
        length = parse_float(scraped.get("penis_length"))
        if length is not None:
            update["penis_length"] = length

    aliases = scraped.get("aliases") or []
    if isinstance(aliases, str):
        aliases = re.split(r"[,;\n]+", aliases)
    aliases = merge_unique(current.get("alias_list"), aliases)
    if aliases != (current.get("alias_list") or []):
        update["alias_list"] = aliases
    merged_urls = merge_unique(
        current.get("urls"),
        scraped.get("urls") or ([scraped.get("url")] if scraped.get("url") else []),
    )
    if merged_urls != (current.get("urls") or []):
        update["urls"] = merged_urls

    remote_id = str(scraped.get("remote_site_id") or scraped.get("stored_id") or "").strip()
    if source_endpoint and remote_id:
        merged_stash_ids = merge_stash_ids(
            current.get("stash_ids"),
            source_endpoint,
            remote_id,
        )
        if merged_stash_ids != (current.get("stash_ids") or []):
            update["stash_ids"] = merged_stash_ids
    return update


class PerformerMetadataAutomation:
    def __init__(self, client: StashClient, apply: bool = False) -> None:
        self.client = client
        self.apply = apply
        self._scrape_had_errors = False
        self._waybig_headshot_status = "not_attempted"
        self.stash_boxes: list[dict[str, str]] = []
        self.waybig_performer_scraper = ""
        self.gevi_performer_scraper = ""
        self.stashdb_endpoint = ""
        self.tpdb_endpoint = ""
        PerformerMetadataAutomation.provider_configuration(self)

    def provider_configuration(self) -> None:
        performer_scrapers = (
            self.client.graphql(PERFORMER_SCRAPERS_QUERY).get("listScrapers") or []
        )
        boxes_data = self.client.graphql(STASH_BOXES_QUERY)
        self.stash_boxes = (
            ((boxes_data.get("configuration") or {}).get("general") or {}).get("stashBoxes")
            or []
        )

        def scraper_id(wanted: str) -> str:
            normalized = normalize_name(wanted)
            for scraper in performer_scrapers:
                if normalized in {
                    normalize_name(scraper.get("id")),
                    normalize_name(scraper.get("name")),
                }:
                    return str(scraper.get("id") or "")
            return ""

        missing: list[str] = []
        self.waybig_performer_scraper = scraper_id("Waybig")
        if not self.waybig_performer_scraper:
            missing.append("Waybig Performer scraper")
        self.gevi_performer_scraper = scraper_id("GEVI")
        if not self.gevi_performer_scraper:
            missing.append("GEVI Performer scraper")

        for box in self.stash_boxes:
            endpoint = str(box.get("endpoint") or "")
            lower_endpoint = endpoint.casefold()
            if STASHDB_DOMAIN in lower_endpoint:
                self.stashdb_endpoint = endpoint
            if any(domain in lower_endpoint for domain in TPDB_DOMAINS):
                self.tpdb_endpoint = endpoint
        if not self.stashdb_endpoint:
            missing.append("StashDB Stash-box")
        if not self.tpdb_endpoint:
            missing.append("TPDB Stash-box")
        if missing:
            raise ConfigurationError(
                "Configure these integrations in Stash, then retry: "
                + ", ".join(missing)
                + ". No custom scraper will be used."
            )

    def performer_providers(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            ("StashDB", {"stash_box_endpoint": self.stashdb_endpoint}),
            ("TPDB", {"stash_box_endpoint": self.tpdb_endpoint}),
            ("GEVI", {"scraper_id": self.gevi_performer_scraper}),
        ]

    def _mark_scrape_error(self) -> None:
        self._scrape_had_errors = True

    def scrape_candidates(
        self,
        query: str,
        source: dict[str, Any],
        kind: str = "performer",
        **_: Any,
    ) -> list[dict[str, Any]]:
        if kind != "performer":
            raise AutomationError(f"Unsupported standalone scrape type: {kind}")
        result = self.client.graphql(
            PERFORMER_SCRAPE_QUERY,
            {"source": source, "input": {"query": query}},
        ).get("scrapeSinglePerformer")
        if result is None:
            return []
        if isinstance(result, dict):
            return [result]
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        return []

    def performer_provider_profile(
        self, provider: str, candidate: dict[str, Any]
    ) -> dict[str, Any]:
        provider_domain = {
            "Waybig": "waybig.com",
            "GEVI": "gayeroticvideoindex.com",
        }.get(provider, "")
        urls = candidate.get("urls") or []
        provider_url = next(
            (
                str(url)
                for url in urls
                if provider_domain and url_has_host(url, provider_domain)
            ),
            "",
        )
        if not provider_url:
            return candidate
        result = self.client.graphql(
            PERFORMER_URL_SCRAPE_QUERY,
            {"url": provider_url},
        ).get("scrapePerformerURL")
        if not isinstance(result, dict) or not result:
            LOG.warning("Performer provider=%s URL scrape returned no profile", provider)
            return candidate
        LOG.info(
            "Performer provider=%s URL profile fields=%s",
            provider,
            sorted(
                key
                for key, value in result.items()
                if value not in (None, "", [])
            ),
        )
        return result

    def process_waybig_profile(self, performer: dict[str, Any]) -> None:
        name = str(performer.get("name") or "").strip()
        if not name:
            self._waybig_headshot_status = "skipped_no_name"
            return
        existing_waybig_url = next(
            (
                str(url)
                for url in performer.get("urls") or []
                if url_has_host(url, "waybig.com")
            ),
            "",
        )
        if existing_waybig_url:
            self._waybig_headshot_status = "existing_profile_url"
            LOG.info(
                "Performer id=%s provider=Waybig profile=existing_url headshot=skipped",
                performer.get("id"),
            )
            try:
                profile = self.performer_provider_profile(
                    "Waybig", {"urls": [existing_waybig_url]}
                )
            except AutomationError as error:
                self._mark_scrape_error()
                self._waybig_headshot_status = "error"
                LOG.error(
                    "Performer id=%s provider=Waybig details profile failed: %s",
                    performer.get("id"),
                    error,
                )
                return
            image = ""
        else:
            try:
                candidates = self.scrape_candidates(
                    name,
                    {"scraper_id": self.waybig_performer_scraper},
                    "performer",
                )
            except AutomationError as error:
                self._mark_scrape_error()
                self._waybig_headshot_status = "error"
                LOG.error(
                    "Performer id=%s provider=Waybig headshot search failed: %s",
                    performer.get("id"),
                    error,
                )
                return
            selected, status = select_exact_match(candidates, name, "name")
            LOG.info(
                "Performer id=%s provider=Waybig headshot candidates=%d result=%s",
                performer.get("id"),
                len(candidates),
                status,
            )
            if not selected:
                self._waybig_headshot_status = status
                return
            try:
                profile = self.performer_provider_profile("Waybig", selected)
            except AutomationError as error:
                self._mark_scrape_error()
                self._waybig_headshot_status = "error"
                LOG.error(
                    "Performer id=%s provider=Waybig headshot profile failed: %s",
                    performer.get("id"),
                    error,
                )
                return
            images = profile.get("images") or []
            image = str(profile.get("image") or (images[0] if images else "")).strip()
            self._waybig_headshot_status = (
                "matched_with_image" if image else "matched_without_image"
            )
            profile = dict(profile)
            profile["urls"] = merge_unique(
                profile.get("urls"),
                selected.get("urls") or [],
            )

        if not existing_waybig_url and not image:
            profile = dict(profile)
            profile["urls"] = [
                url
                for url in profile.get("urls") or []
                if not url_has_host(url, "waybig.com")
            ]
        update = build_performer_update(performer, profile, source_endpoint=None)
        update.pop("id", None)
        if update.get("urls") == (performer.get("urls") or []):
            update.pop("urls")
        if image:
            update["image"] = image
        if not update:
            LOG.info(
                "Performer id=%s provider=Waybig no missing profile fields",
                performer.get("id"),
            )
            return
        update_input = {"id": str(performer["id"]), **update}
        try:
            if not self.apply:
                LOG.info(
                    "DRY-RUN Performer id=%s provider=Waybig fields=%s",
                    performer.get("id"),
                    sorted(set(update_input) - {"id"}),
                )
                for field, value in update.items():
                    if field != "image":
                        performer[field] = value
                if image:
                    performer["image_path"] = "pending"
                    self._waybig_headshot_status = "image_dry_run"
                elif not existing_waybig_url:
                    self._waybig_headshot_status = "profile_dry_run"
                return
            result = self.client.graphql(
                "mutation MetadataAutomationUpdatePerformer($input: PerformerUpdateInput!) { "
                "performerUpdate(input: $input) { id name } }",
                {"input": update_input},
            ).get("performerUpdate")
        except AutomationError as error:
            self._mark_scrape_error()
            self._waybig_headshot_status = "error"
            LOG.error(
                "Performer id=%s provider=Waybig update failed: %s",
                performer.get("id"),
                error,
            )
            return
        if not result:
            self._mark_scrape_error()
            self._waybig_headshot_status = "error"
            LOG.error("Stash did not update Performer %s", performer["id"])
            return
        for field, value in update.items():
            if field != "image":
                performer[field] = value
        if image:
            performer["image_path"] = "pending"
            self._waybig_headshot_status = "image_applied"
        elif not existing_waybig_url:
            self._waybig_headshot_status = "profile_applied"
        LOG.info(
            "Updated Performer id=%s provider=Waybig fields=%s",
            performer["id"],
            sorted(set(update_input) - {"id"}),
        )

    def performer_update_from_scrape(
        self,
        performer: dict[str, Any],
        scraped: dict[str, Any],
        source_endpoint: str | None,
    ) -> bool:
        update = build_performer_update(
            performer,
            scraped,
            source_endpoint=source_endpoint,
        )
        images = scraped.get("images") or []
        image = scraped.get("image") or (images[0] if images else "")
        if image:
            has_image = str(performer.get("image_path") or "") == "pending"
            if not has_image:
                try:
                    has_image = self.client.performer_has_valid_image(performer)
                except AutomationError as error:
                    self._mark_scrape_error()
                    LOG.error(
                        "Performer id=%s image probe failed; preserving existing image state: %s",
                        performer.get("id"),
                        error,
                    )
                    has_image = True
            if not has_image:
                if self.apply:
                    update["image"] = image
                else:
                    update["image"] = "<scraper supplied image>"
        if len(update) == 1:
            return False
        if not self.apply:
            LOG.info(
                "DRY-RUN Performer id=%s fields=%s",
                performer.get("id"),
                sorted(set(update) - {"id"}),
            )
            return True
        mutation = (
            "mutation MetadataAutomationUpdatePerformer($input: PerformerUpdateInput!) { "
            "performerUpdate(input: $input) { id name } }"
        )
        try:
            result = self.client.graphql(
                mutation, {"input": update}
            ).get("performerUpdate")
            if not result:
                raise AutomationError(
                    f"Stash did not update Performer {performer['id']}"
                )
        except AutomationError as error:
            self._mark_scrape_error()
            if "image" not in update:
                raise
            LOG.error(
                "Performer id=%s update with scraper image failed; retrying without image: %s",
                performer.get("id"),
                error,
            )
            update.pop("image")
            if len(update) == 1:
                return False
            result = self.client.graphql(
                mutation, {"input": update}
            ).get("performerUpdate")
        if not result:
            raise AutomationError(f"Stash did not update Performer {performer['id']}")
        for field, value in update.items():
            if field != "id":
                performer[field] = value
        if "image" in update:
            performer["image_path"] = "pending"
        LOG.info(
            "Updated Performer id=%s fields=%s",
            performer["id"],
            sorted(set(update) - {"id"}),
        )
        return True

    def create_performer_from_scrape(
        self,
        scraped: dict[str, Any],
        source_endpoint: str | None,
        performers: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        name = str(scraped.get("name") or "").strip()
        if not name:
            return None
        empty_performer: dict[str, Any] = {
            "id": "",
            "name": name,
            "urls": [],
            "alias_list": [],
            "stash_ids": [],
            "image_path": "",
        }
        for field in (
            "disambiguation", "gender", "birthdate", "ethnicity", "country",
            "eye_color", "hair_color", "height_cm", "measurements", "fake_tits",
            "penis_length", "circumcised", "career_start", "career_end", "tattoos",
            "piercings", "details", "death_date", "weight",
        ):
            empty_performer.setdefault(field, None)
        create_input = build_performer_update(
            empty_performer,
            scraped,
            source_endpoint=source_endpoint,
        )
        create_input.pop("id", None)
        create_input["name"] = name
        images = scraped.get("images") or []
        image = scraped.get("image") or (images[0] if images else "")
        if image and self.apply:
            try:
                create_input["image"] = image_data_url(image)
            except AutomationError as error:
                self._mark_scrape_error()
                LOG.error("New Performer image skipped: %s", error)
        if not self.apply:
            LOG.info("DRY-RUN create and link exact-matched Performer")
            return None
        try:
            result = self.client.graphql(
                "mutation MetadataAutomationCreatePerformer($input: PerformerCreateInput!) { "
                "performerCreate(input: $input) { "
                "id name disambiguation gender birthdate ethnicity country eye_color hair_color "
                "height_cm measurements fake_tits penis_length circumcised career_start career_end "
                "tattoos piercings alias_list urls image_path details death_date weight stash_ids { endpoint stash_id } "
                "} }",
                {"input": create_input},
            ).get("performerCreate")
        except AutomationError as error:
            duplicate = re.search(
                r"performer with name\s+['\"]([^'\"]+)['\"]\s+already exists",
                str(error),
                re.IGNORECASE,
            )
            if (
                not duplicate
                or normalize_name(duplicate.group(1)) != normalize_name(name)
            ):
                raise
            matches = [
                performer
                for performer in self.client.performers(search=name)
                if normalize_name(performer.get("name")) == normalize_name(name)
            ]
            if len(matches) != 1 or not matches[0].get("id"):
                raise AutomationError(
                    f"Stash rejected Performer {name!r} as a duplicate, but "
                    f"lookup found {len(matches)} exact-name matches"
                ) from error
            existing = matches[0]
            existing_id = str(existing["id"])
            cached = next(
                (
                    performer
                    for performer in performers
                    if str(performer.get("id") or "") == existing_id
                ),
                None,
            )
            if cached is None:
                performers.append(existing)
                cached = existing
            LOG.info(
                "Reusing existing Performer id=%s after duplicate create conflict",
                existing_id,
            )
            return cached
        if not result or not result.get("id"):
            raise AutomationError(f"Stash did not create Performer {name!r}")
        performers.append(result)
        LOG.info("Created Performer id=%s from exact Scene match", result["id"])
        return result

    def resolve_scene_performers(
        self,
        scene: dict[str, Any],
        scraped_performers: list[dict[str, Any]],
        source: dict[str, Any],
        performers: list[dict[str, Any]],
    ) -> list[str]:
        linked_ids = [
            str(performer["id"])
            for performer in scene.get("performers") or []
            if performer.get("id")
        ]
        if not scraped_performers:
            return linked_ids
        endpoint = source.get("stash_box_endpoint")
        performer_by_name: dict[str, list[dict[str, Any]]] = {}
        for performer in performers:
            key = normalize_name(performer.get("name"))
            if key:
                performer_by_name.setdefault(key, []).append(performer)
        for scraped in scraped_performers:
            name = str(scraped.get("name") or "").strip()
            key = normalize_name(name)
            if not key:
                continue
            matches = performer_by_name.get(key, [])
            if len(matches) > 1:
                exact_matches = [
                    performer
                    for performer in matches
                    if str(performer.get("name") or "").strip().casefold()
                    == name.casefold()
                ]
                if len(exact_matches) == 1:
                    matches = exact_matches
            performer: dict[str, Any] | None
            if len(matches) == 1:
                performer = matches[0]
                self.performer_update_from_scrape(performer, scraped, endpoint)
            elif len(matches) > 1:
                candidates = [
                    f"{performer.get('name')} (id={performer.get('id')})"
                    for performer in matches
                ]
                LOG.warning(
                    "Scene id=%s Performer %r match ambiguous candidates=%s",
                    scene["id"],
                    name,
                    ", ".join(candidates),
                )
                continue
            else:
                performer = self.create_performer_from_scrape(
                    scraped, endpoint, performers
                )
                if performer:
                    performer_by_name.setdefault(key, []).append(performer)
            if performer and performer.get("id"):
                performer_id = str(performer["id"])
                if performer_id not in linked_ids:
                    linked_ids.append(performer_id)
                if not any(
                    str(item.get("id")) == performer_id
                    for item in scene.get("performers") or []
                ):
                    scene.setdefault("performers", []).append(performer)
        return linked_ids

    def resolve_tmdb_scene_performers(
        self,
        scene: dict[str, Any],
        cast_names: list[dict[str, Any]],
        performers: list[dict[str, Any]],
    ) -> list[str]:
        linked_ids = [
            str(performer["id"])
            for performer in scene.get("performers") or []
            if performer.get("id")
        ]
        performer_by_name: dict[str, list[dict[str, Any]]] = {}
        for performer in performers:
            key = normalize_name(performer.get("name"))
            if key:
                performer_by_name.setdefault(key, []).append(performer)

        seen_names: set[str] = set()
        for cast_member in cast_names:
            name = str(cast_member.get("name") or "").strip()
            key = normalize_name(name)
            if not key or key in seen_names:
                continue
            seen_names.add(key)
            local_matches = performer_by_name.get(key, [])
            if len(local_matches) > 1:
                exact_matches = [
                    performer
                    for performer in local_matches
                    if str(performer.get("name") or "").strip().casefold()
                    == name.casefold()
                ]
                if len(exact_matches) == 1:
                    local_matches = exact_matches
            if len(local_matches) > 1:
                candidates = [
                    f"{performer.get('name')} (id={performer.get('id')})"
                    for performer in local_matches
                ]
                LOG.warning(
                    "Scene id=%s TMDB cast Performer %r match is ambiguous "
                    "candidates=%s",
                    scene["id"],
                    name,
                    ", ".join(candidates),
                )
                continue

            performer: dict[str, Any] | None = (
                local_matches[0] if local_matches else None
            )
            for profile, matched_provider, matched_source in self.matching_results(
                "performer",
                name,
                self.performer_providers(),
                "name",
            ):
                if matched_provider == "GEVI":
                    try:
                        profile = self.performer_provider_profile(
                            matched_provider, profile
                        )
                    except AutomationError as error:
                        LOG.error(
                            "Scene id=%s Performer provider=%s profile failed: %s",
                            scene["id"],
                            matched_provider,
                            error,
                        )
                        continue
                if performer:
                    self.performer_update_from_scrape(
                        performer,
                        profile,
                        matched_source.get("stash_box_endpoint"),
                    )
                else:
                    performer = self.create_performer_from_scrape(
                        profile,
                        matched_source.get("stash_box_endpoint"),
                        performers,
                    )
                    if performer:
                        performer_by_name.setdefault(key, []).append(performer)
                if performer:
                    LOG.info(
                        "Scene id=%s cast Performer matched via %s",
                        scene["id"],
                        matched_provider,
                    )

            if not performer:
                LOG.warning(
                    "Scene id=%s TMDB cast Performer has no exact configured-provider match",
                    scene["id"],
                )
                continue

            if performer.get("id"):
                performer_id = str(performer["id"])
                if performer_id not in linked_ids:
                    linked_ids.append(performer_id)
                if not any(
                    str(item.get("id")) == performer_id
                    for item in scene.get("performers") or []
                ):
                    scene.setdefault("performers", []).append(performer)
        return linked_ids

    def process_performer(
        self, performer: dict[str, Any], stashdb_id: str | None = None
    ) -> bool:
        self._scrape_had_errors = False
        self._waybig_headshot_status = "not_attempted"
        name = str(performer.get("name") or "").strip()
        if not name:
            return self._scrape_had_errors
        local_stashdb_id = performer_stashdb_id(performer)
        if (
            stashdb_id
            and local_stashdb_id
            and stashdb_id.casefold() != local_stashdb_id.casefold()
        ):
            raise AutomationError(
                f"Provided StashDB ID conflicts with Performer {performer.get('id')} "
                "StashDB ID or URL"
            )
        expected_stashdb_id = stashdb_id or local_stashdb_id
        target = performer if self.apply else dict(performer)
        self.process_waybig_profile(target)
        skip_tpdb = False
        for provider, source in self.performer_providers():
            if provider == "TPDB" and skip_tpdb:
                LOG.info(
                    "Performer id=%s provider=TPDB skipped=ambiguous StashDB result; "
                    "falling back to GEVI",
                    performer.get("id"),
                )
                continue
            missing_metadata = performer_missing_metadata(target)
            provider_id_present = (
                has_stash_box_id(target, (STASHDB_DOMAIN,))
                if provider == "StashDB"
                else has_stash_box_id(target, TPDB_DOMAINS)
                if provider == "TPDB"
                else False
            )
            if provider == "GEVI" and not missing_metadata:
                LOG.info(
                    "Performer id=%s provider=GEVI skipped=profile fields satisfied",
                    performer.get("id"),
                )
                continue
            if provider in ("StashDB", "TPDB") and not missing_metadata and provider_id_present:
                LOG.info(
                    "Performer id=%s provider=%s skipped=profile fields and Stash ID satisfied",
                    performer.get("id"),
                    provider,
                )
                continue
            profile_from_saved_url = False
            try:
                candidates = self.scrape_candidates(name, source, "performer")
                if provider == "StashDB" and expected_stashdb_id:
                    selected, status = select_stashdb_candidate(
                        candidates, expected_stashdb_id
                    )
                else:
                    selected, status = select_exact_match(candidates, name, "name")
                if provider == "GEVI" and not selected:
                    gevi_url = next(
                        (
                            str(url)
                            for url in target.get("urls") or []
                            if url_has_host(url, "gayeroticvideoindex.com")
                        ),
                        "",
                    )
                    if gevi_url:
                        profile = self.performer_provider_profile(
                            provider, {"urls": [gevi_url]}
                        )
                        if normalize_name(profile.get("name")) == normalize_name(name):
                            selected = profile
                            status = "url_exact"
                            profile_from_saved_url = True
                        else:
                            status = "url_name_mismatch"
                if not selected:
                    LOG.info(
                        "Performer id=%s provider=%s candidates=%d result=%s",
                        performer["id"],
                        provider,
                        len(candidates),
                        status,
                    )
                    if (
                        provider == "StashDB"
                        and status == "ambiguous"
                        and not expected_stashdb_id
                    ):
                        skip_tpdb = True
                        LOG.warning(
                            "Performer id=%s StashDB has multiple exact-name matches; "
                            "skipping TPDB and falling back to GEVI; save its StashDB "
                            "profile URL or provide --stashdb-id",
                            performer.get("id"),
                        )
                    continue
                if provider == "GEVI":
                    if not profile_from_saved_url:
                        selected = self.performer_provider_profile(provider, selected)
            except AutomationError as error:
                self._mark_scrape_error()
                LOG.error(
                    "Performer id=%s provider=%s failed: %s",
                    performer["id"],
                    provider,
                    error,
                )
                if provider == "GEVI":
                    gevi_url = next(
                        (
                            str(url)
                            for url in target.get("urls") or []
                            if url_has_host(url, "gayeroticvideoindex.com")
                        ),
                        "",
                    )
                    if gevi_url:
                        LOG.info(
                            "Performer id=%s provider=GEVI name scrape failed; "
                            "trying saved profile URL",
                            performer["id"],
                        )
                        try:
                            profile = self.performer_provider_profile(
                                provider, {"urls": [gevi_url]}
                            )
                        except AutomationError as profile_error:
                            LOG.error(
                                "Performer id=%s provider=GEVI profile failed: %s",
                                performer["id"],
                                profile_error,
                            )
                        else:
                            if normalize_name(profile.get("name")) == normalize_name(name):
                                self.performer_update_from_scrape(
                                    target,
                                    profile,
                                    None,
                                )
                            else:
                                LOG.info(
                                    "Performer id=%s provider=GEVI saved URL result "
                                    "name mismatch",
                                    performer["id"],
                                )
                continue
            LOG.info(
                "Performer id=%s provider=%s result=%s",
                performer["id"],
                provider,
                status,
            )
            preview = build_performer_update(
                target,
                selected,
                source_endpoint=source.get("stash_box_endpoint"),
            )
            updated = self.performer_update_from_scrape(
                target,
                selected,
                source_endpoint=source.get("stash_box_endpoint"),
            )
            if not self.apply:
                target.update(
                    {
                        field: value
                        for field, value in preview.items()
                        if field != "id"
                    }
                )
            if not updated:
                LOG.info(
                    "Performer id=%s provider=%s match has no missing fields",
                    performer["id"],
                    provider,
                )
        return self._scrape_had_errors


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--performer-id", help="Process one Stash Performer ID")
    selector.add_argument("--performer-name", help="Process one unique exact Performer name")
    parser.add_argument(
        "--stashdb-id",
        help="Disambiguate the StashDB result with its Performer UUID or profile URL",
    )
    parser.add_argument("--apply", action="store_true", help="Apply updates; default is dry-run")
    args = parser.parse_args(argv)
    if args.performer_id and not args.performer_id.isdecimal():
        parser.error("--performer-id must be a numeric Stash Performer ID")
    if args.stashdb_id:
        try:
            args.stashdb_id = normalize_stashdb_id(args.stashdb_id)
        except ValueError as error:
            parser.error(f"--stashdb-id {error}")
    return args


def select_performer(
    client: StashClient,
    performer_id: str | None,
    performer_name: str | None,
) -> dict[str, Any]:
    if performer_id:
        performer = client.performer_by_id(performer_id)
        if not performer:
            raise AutomationError(f"Stash Performer {performer_id} was not found")
        return performer

    performers = client.performers(search=performer_name)
    matches = [
        performer
        for performer in performers
        if normalize_name(performer.get("name")) == normalize_name(performer_name)
    ]
    if not matches:
        raise AutomationError(f"No exact Performer match for {performer_name!r}")
    if len(matches) > 1:
        ids = ", ".join(str(item.get("id")) for item in matches)
        raise AutomationError(
            f"Performer name {performer_name!r} is ambiguous (IDs: {ids}); use --performer-id"
        )
    return matches[0]


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    load_dotenv()
    configure_logging(Path(__file__).resolve().parent / "logs")
    base_url = os.environ.get("STASH_URL", "").strip()
    api_key = os.environ.get("STASH_API_KEY", "").strip()
    if not base_url or not api_key:
        LOG.error("Set STASH_URL and STASH_API_KEY in the local .env file")
        return 2
    try:
        client = StashClient(base_url, api_key)
        automation = PerformerMetadataAutomation(client, apply=args.apply)
        performer = select_performer(client, args.performer_id, args.performer_name)
        LOG.info(
            "Processing Performer id=%s name=%s mode=%s",
            performer.get("id"),
            performer.get("name"),
            "apply" if args.apply else "dry-run",
        )
        try:
            had_error = automation.process_performer(
                performer, stashdb_id=args.stashdb_id
            )
        except AutomationError:
            if args.apply:
                with PerformerScrapeState() as scrape_state:
                    scrape_state.record(
                        performer,
                        had_error=True,
                        waybig_headshot_status=automation._waybig_headshot_status,
                    )
            raise
        if args.apply:
            with PerformerScrapeState() as scrape_state:
                state = scrape_state.record(
                    performer,
                    had_error=had_error,
                    waybig_headshot_status=automation._waybig_headshot_status,
                )
                LOG.info(
                    "Performer id=%s state=%s missing=%d next_attempt=%s "
                    "waybig_headshot=%s",
                    performer.get("id"),
                    state["status"],
                    len(state["missing_fields"]),
                    state["next_attempt_at"].date().isoformat(),
                    state["waybig_headshot_status"],
                )
    except (AutomationError, ConfigurationError) as error:
        LOG.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
