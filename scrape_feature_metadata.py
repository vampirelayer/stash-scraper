#!/usr/bin/env python3
"""Use Stash's configured scrapers to fill feature Scene and Group metadata."""

from __future__ import annotations

import argparse
import base64
from html.parser import HTMLParser
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from metadata_common import AutomationError, ConfigurationError, StashClient
from scrape_performer_metadata import (
    PerformerMetadataAutomation,
    build_performer_update,
    merge_stash_ids,
)
from performer_scrape_state import PerformerScrapeState
from metadata_logging import configure_logging

ROOT = Path(__file__).resolve().parent
TITLE_EQUIVALENCES_PATH = ROOT / "title_equivalences.json"
FEATURES_PATH = "/data/features"
STASHDB_DOMAIN = "stashdb.org"
TPDB_DOMAINS = ("theporndb.net", "theporndb.com")
GROUP_PROVIDER_DOMAINS = {
    "GEVI": ("gayeroticvideoindex.com",),
    "GayAdultEmpire": ("gayadultempire.com", "gaydvdempire.com"),
    "TMDB": ("themoviedb.org", "tmdb.org"),
    "TPDB": TPDB_DOMAINS,
}
MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_MIN_BYTES = 512
MAX_GAE_SEARCH_BYTES = 5 * 1024 * 1024
ROMAN_NUMERAL_PATTERN = re.compile(
    r"(?<![A-Za-z])([IVXLCDM]+)(?![A-Za-z])", re.IGNORECASE
)
VALID_ROMAN_NUMERAL_PATTERN = re.compile(
    r"M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})",
    re.IGNORECASE,
)
ROMAN_NUMERAL_VALUES = {
    "I": 1,
    "V": 5,
    "X": 10,
    "L": 50,
    "C": 100,
    "D": 500,
    "M": 1000,
}
LOG = logging.getLogger("stash_metadata_automation")

SCENES_QUERY = """
query MetadataAutomationScenes($filter: FindFilterType!) {
  findScenes(filter: $filter) {
    count
    scenes {
      id title code details director urls date production_date organized
      files { path }
      paths { screenshot }
      studio { id name }
      groups {
        group {
          id name aliases duration date urls synopsis
          front_image_path back_image_path studio { id name }
          tags { id name }
        }
        scene_index
      }
      tags { id name }
      stash_ids { endpoint stash_id }
      performers { id name disambiguation urls alias_list stash_ids { endpoint stash_id } }
    }
  }
}
"""

GROUPS_QUERY = """
query MetadataAutomationGroups($filter: FindFilterType!) {
  findGroups(filter: $filter) {
    count
    groups {
      id name aliases duration date director synopsis urls
      front_image_path back_image_path studio { id name }
      tags { id name }
    }
  }
}
"""

STUDIOS_QUERY = """
query MetadataAutomationStudios($filter: FindFilterType!) {
  findStudios(filter: $filter) {
    count
    studios { id name }
  }
}
"""

PERFORMERS_QUERY = """
query MetadataAutomationPerformers($filter: FindFilterType!) {
  findPerformers(filter: $filter) {
    count
    performers {
      id name disambiguation gender birthdate ethnicity country eye_color hair_color
      height_cm measurements fake_tits penis_length circumcised career_start career_end
      tattoos piercings alias_list urls image_path details death_date weight
      stash_ids { endpoint stash_id }
    }
  }
}
"""

TAGS_QUERY = """
query MetadataAutomationTags($filter: FindFilterType!) {
  findTags(filter: $filter) {
    count
    tags { id name }
  }
}
"""

GROUP_SCRAPERS_QUERY = """
query MetadataAutomationGroupScrapers {
  listScrapers(types: [GROUP]) { id name }
}
"""

SCENE_SCRAPERS_QUERY = """
query MetadataAutomationSceneScrapers {
  listScrapers(types: [SCENE]) { id name }
}
"""

SCENE_SCRAPE_QUERY = """
query MetadataAutomationScrapeScene(
  $source: ScraperSourceInput!
  $input: ScrapeSingleSceneInput!
) {
  scrapeSingleScene(source: $source, input: $input) {
    title code details director urls date production_date image remote_site_id
    studio { name }
    tags { name }
    performers {
      stored_id remote_site_id name disambiguation gender urls birthdate ethnicity country
      eye_color hair_color height measurements fake_tits penis_length circumcised
      career_start career_end tattoos piercings aliases image images details death_date weight
    }
    groups { name urls }
  }
}
"""

GROUP_URL_SCRAPE_QUERY = """
query MetadataAutomationScrapeGroupURL($url: String!) {
  scrapeGroupURL(url: $url) {
    stored_id name aliases duration date director urls synopsis front_image back_image
    tags { name }
  }
}
"""

SCENE_URL_SCRAPE_QUERY = """
query MetadataAutomationScrapeSceneURL($url: String!) {
  scrapeSceneURL(url: $url) {
    title director date production_date image studio { name }
    tags { name }
    performers {
      stored_id remote_site_id name disambiguation gender urls birthdate ethnicity country
      eye_color hair_color height measurements fake_tits penis_length circumcised
      career_start career_end tattoos piercings aliases image images details death_date weight
    }
  }
}
"""

def load_dotenv(path: Path = ROOT / ".env") -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def normalize_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(char for char in text if char.isalnum())


def select_exact_match(
    candidates: list[dict[str, Any]], target: str, field: str
) -> tuple[dict[str, Any] | None, str]:
    normalized_target = normalize_name(target)
    if not normalized_target:
        return None, "missing_query"
    matches = [
        item
        for item in candidates
        if isinstance(item, dict)
        and normalize_name(item.get(field)) == normalized_target
    ]
    if len(matches) == 1:
        return matches[0], "exact"
    if len(matches) > 1:
        return None, "ambiguous"
    return None, "no_exact_match" if candidates else "no_results"


def title_search_query(value: Any) -> str:
    title = str(value or "").strip()
    title = re.sub(r"\s+part\s+(\d+)$", r" \1", title, flags=re.IGNORECASE)
    return title[:-1].rstrip() if title.endswith("1") else title


def split_title_components(value: Any) -> tuple[str, str]:
    title = str(value or "").strip()
    parts = re.split(r"\s+-\s+", title, maxsplit=1)
    main_title = parts[0].strip()
    subtitle = parts[1].strip() if len(parts) > 1 else ""
    return (main_title or title), subtitle


def _normalize_roman_numerals(value: Any) -> str:
    def replace(match: re.Match[str]) -> str:
        numeral = match.group(1).upper()
        if not VALID_ROMAN_NUMERAL_PATTERN.fullmatch(numeral):
            return match.group(1)

        total = 0
        for index, symbol in enumerate(numeral):
            current = ROMAN_NUMERAL_VALUES[symbol]
            following = (
                ROMAN_NUMERAL_VALUES[numeral[index + 1]]
                if index + 1 < len(numeral)
                else 0
            )
            total += -current if current < following else current
        return str(total)

    return ROMAN_NUMERAL_PATTERN.sub(replace, str(value or ""))


def _title_match_base_key(value: Any) -> str:
    title = str(value or "").replace("&", " and ")
    title = title_search_query(_normalize_roman_numerals(title))
    leading_article = re.fullmatch(r"the\s+(.+)", title, re.IGNORECASE)
    trailing_article = re.fullmatch(r"(.+?),\s*the", title, re.IGNORECASE)
    if leading_article:
        title = leading_article.group(1)
    elif trailing_article:
        title = trailing_article.group(1)
    return normalize_name(title)


def load_title_equivalences(
    path: Path = TITLE_EQUIVALENCES_PATH,
) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ConfigurationError(
            f"Unable to read title equivalences from {path}: {error}"
        ) from None
    if not isinstance(config, dict) or not isinstance(
        config.get("equivalences", []), list
    ):
        raise ConfigurationError(
            f"Invalid title equivalences in {path}: expected an 'equivalences' list"
        )

    equivalence_sets: list[set[str]] = []
    for index, values in enumerate(config.get("equivalences", []), start=1):
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise ConfigurationError(
                f"Invalid title equivalences in {path}: rule {index} must be a list of strings"
            )
        normalized = {_title_match_base_key(value) for value in values}
        normalized.discard("")
        if len(normalized) < 2:
            raise ConfigurationError(
                f"Invalid title equivalences in {path}: rule {index} must "
                "contain at least two distinct titles"
            )
        merged = set(normalized)
        remaining: list[set[str]] = []
        for existing in equivalence_sets:
            if merged & existing:
                merged.update(existing)
            else:
                remaining.append(existing)
        equivalence_sets = [*remaining, merged]

    return {key: min(group) for group in equivalence_sets for key in group}


@lru_cache(maxsize=1)
def configured_title_equivalences() -> dict[str, str]:
    return load_title_equivalences()


def title_match_key(
    value: Any, equivalences: dict[str, str] | None = None
) -> str:
    key = _title_match_base_key(value)
    equivalence_map = (
        configured_title_equivalences() if equivalences is None else equivalences
    )
    return equivalence_map.get(key, key)


def select_title_match(
    candidates: list[dict[str, Any]],
    target: str,
    field: str,
    equivalences: dict[str, str] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    normalized_target = title_match_key(target, equivalences)
    if not normalized_target:
        return None, "missing_query"
    matches = [
        item
        for item in candidates
        if isinstance(item, dict)
        and title_match_key(item.get(field), equivalences) == normalized_target
    ]
    if len(matches) == 1:
        return matches[0], (
            "exact"
            if normalize_name(matches[0].get(field)) == normalize_name(target)
            else "normalized_title"
        )
    if len(matches) > 1:
        return None, "ambiguous"
    return None, "no_exact_match" if candidates else "no_results"


def select_title_match_targets(
    candidates: list[dict[str, Any]],
    targets: list[str],
    field: str,
) -> tuple[dict[str, Any] | None, str]:
    for target in targets:
        selected, status = select_title_match(candidates, target, field)
        if selected or status == "ambiguous":
            return selected, status
    return None, "no_exact_match" if candidates else "no_results"


def select_scene_title_match(
    candidates: list[dict[str, Any]],
    target: str,
    field: str,
    studio_name: str,
) -> tuple[dict[str, Any] | None, str]:
    title_matches = [
        item
        for item in candidates
        if isinstance(item, dict)
        and gae_candidate_title_matches(item, target, field, studio_name)
    ]
    if not title_matches:
        return None, "no_exact_match" if candidates else "no_results"
    studio_matches = (
        [
            item
            for item in title_matches
            if title_match_key((item.get("studio") or {}).get("name"))
            == title_match_key(studio_name)
        ]
        if studio_name
        else []
    )
    if len(studio_matches) == 1:
        return studio_matches[0], "studio_match"
    if len(studio_matches) > 1:
        return None, "ambiguous"
    if len(title_matches) == 1:
        candidate_studio = (
            (title_matches[0].get("studio") or {}).get("name")
            or title_matches[0].get("_gae_listing_studio")
        )
        if studio_name and candidate_studio:
            return None, "studio_mismatch"
        return title_matches[0], (
            "exact"
            if normalize_name(title_matches[0].get(field))
            == normalize_name(target)
            else "normalized_title"
        )
    return None, "ambiguous"


def select_scene_title_match_targets(
    candidates: list[dict[str, Any]],
    targets: list[str],
    field: str,
    studio_name: str,
) -> tuple[dict[str, Any] | None, str]:
    for target in targets:
        selected, status = select_scene_title_match(
            candidates, target, field, studio_name
        )
        if selected or status in ("ambiguous", "studio_mismatch"):
            return selected, status
    return None, "no_exact_match" if candidates else "no_results"


def merge_unique(values: list[str] | None, additions: list[str] | None) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for value in [*(values or []), *(additions or [])]:
        clean = str(value or "").strip()
        key = clean.rstrip("/").casefold()
        if clean and key not in seen:
            merged.append(clean)
            seen.add(key)
    return merged


def group_urls_for_provider(urls: list[str], provider: str) -> list[str]:
    domains = GROUP_PROVIDER_DOMAINS.get(provider, ())
    matching_urls: list[str] = []
    for value in urls:
        url = str(value or "").strip()
        parsed = urllib.parse.urlsplit(url)
        hostname = (parsed.hostname or "").casefold()
        if parsed.scheme not in ("http", "https"):
            continue
        if provider == "TPDB" and not parsed.path.casefold().startswith("/movies/"):
            continue
        if any(hostname == domain or hostname.endswith("." + domain) for domain in domains):
            matching_urls.append(url)
    return matching_urls


def group_urls_from_scene_result(
    scene_result: dict[str, Any], group_name: str
) -> list[str]:
    group, _status = select_title_match(
        scene_result.get("groups") or [], group_name, "name"
    )
    if not group:
        return []
    return [str(url) for url in group.get("urls") or [] if str(url).strip()]


def tmdb_scene_candidate(result: dict[str, Any]) -> dict[str, Any] | None:
    if result.get("adult") is not True:
        return None
    title = str(result.get("title") or "").strip()
    tmdb_id = str(result.get("id") or "").strip()
    if not title or not tmdb_id:
        return None
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-") or "movie"
    candidate: dict[str, Any] = {
        "title": title,
        "tmdb_id": tmdb_id,
        "date": str(result.get("release_date") or ""),
        "details": str(result.get("overview") or ""),
        "urls": [f"https://www.themoviedb.org/movie/{tmdb_id}-{slug}"],
    }
    poster_path = str(result.get("poster_path") or "")
    if poster_path.startswith("/"):
        candidate["image"] = f"https://image.tmdb.org/t/p/original{poster_path}"
    return candidate


def stash_id_for(performer: dict[str, Any], domain: str) -> str:
    for entry in performer.get("stash_ids") or []:
        endpoint = str((entry or {}).get("endpoint") or "").casefold()
        if domain in endpoint:
            return str((entry or {}).get("stash_id") or "")
    return ""


def path_category(path: str) -> str | None:
    if path == FEATURES_PATH or path.startswith(FEATURES_PATH.rstrip("/") + "/"):
        return "feature"
    return None


def scene_category(scene: dict[str, Any]) -> str | None:
    categories = {
        category
        for file in scene.get("files") or []
        if (category := path_category(str((file or {}).get("path") or "")))
    }
    if len(categories) > 1:
        raise AutomationError(
            f"Scene {scene.get('id')} has files in both feature and scene roots"
        )
    return next(iter(categories), None)


def parse_scene_filename(path: str) -> dict[str, str] | None:
    stem = PurePosixPath(path).stem
    match = re.fullmatch(
        r"\((?P<studio>[^()]+)\)\s*-\s*(?P<title>.+?)"
        r"(?:\s+\((?P<year>\d{4})\))?",
        stem,
    )
    if not match:
        return None
    return {
        key: value.strip()
        for key, value in match.groupdict().items()
        if value is not None
    }


def scene_query_name(scene: dict[str, Any]) -> str:
    for file in scene.get("files") or []:
        path = str((file or {}).get("path") or "")
        if path_category(path):
            parsed = parse_scene_filename(path)
            if parsed:
                return parsed["title"]
    title = str(scene.get("title") or "").strip()
    if title:
        return title
    for file in scene.get("files") or []:
        if path_category(str((file or {}).get("path") or "")):
            return PurePosixPath(str(file["path"])).stem
    return ""


def is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def parse_int(value: Any) -> int | None:
    match = re.search(r"-?\d+", str(value or ""))
    return int(match.group(0)) if match else None


def parse_float(value: Any) -> float | None:
    match = re.search(r"-?\d+(?:\.\d+)?", str(value or ""))
    return float(match.group(0)) if match else None


def parse_duration_seconds(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) > 3:
        return None
    try:
        components = [int(part) for part in parts]
    except ValueError:
        return None
    if any(component < 0 for component in components):
        return None
    total = 0
    for component in components:
        total = total * 60 + component
    return total


def parse_height_cm(value: Any) -> int | None:
    text = str(value or "").strip().casefold()
    cm = re.search(r"(\d+(?:\.\d+)?)\s*cm\b", text)
    if cm:
        return round(float(cm.group(1)))
    feet_inches = re.search(r"(\d+)\s*(?:ft|feet|')\s*(\d+)?", text)
    if feet_inches:
        feet = int(feet_inches.group(1))
        inches = int(feet_inches.group(2) or 0)
        return round((feet * 12 + inches) * 2.54)
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        centimeters = float(text)
        if 120 <= centimeters <= 230:
            return round(centimeters)
    return None


def parse_weight_kg(value: Any) -> int | None:
    text = str(value or "").strip().casefold()
    number = parse_float(text)
    if number is None:
        return None
    if re.search(r"\b(?:lb|lbs|pound|pounds)\b", text):
        number *= 0.45359237
    return round(number)


def image_data_url(value: Any) -> str:
    image = str(value or "").strip()
    if not image or image.startswith("data:"):
        return image
    parsed = urllib.parse.urlsplit(image)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    request = urllib.request.Request(image, headers={"Accept": "image/*"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            payload = response.read(MAX_IMAGE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError) as error:
        raise AutomationError(f"Image download failed: {error}") from None
    if len(payload) > MAX_IMAGE_BYTES:
        raise AutomationError("Image exceeds 10 MiB limit")
    if not content_type.startswith("image/") or len(payload) < IMAGE_MIN_BYTES:
        raise AutomationError("Scraper image URL did not return a valid image payload")
    return f"data:{content_type};base64,{base64.b64encode(payload).decode('ascii')}"


def url_has_host(value: Any, domain: str) -> bool:
    hostname = (urllib.parse.urlsplit(str(value or "").strip()).hostname or "").casefold()
    domain = domain.casefold()
    return hostname == domain or hostname.endswith(f".{domain}")


def gae_candidate_title_matches(
    candidate: dict[str, Any],
    target: str,
    field: str,
    studio_name: str,
) -> bool:
    candidate_title = str(candidate.get(field) or "").strip()
    if title_match_key(candidate_title) == title_match_key(target):
        return True

    def components(value: str) -> tuple[str, str]:
        parts = re.split(r"\s*:\s*|\s+-\s+", value, maxsplit=1)
        return parts[0].strip(), parts[1].strip() if len(parts) > 1 else ""

    def same_components(left: str, right: str) -> bool:
        left_main, left_subtitle = components(left)
        right_main, right_subtitle = components(right)
        return bool(
            left_subtitle
            and right_subtitle
            and title_match_key(left_main) == title_match_key(right_main)
            and title_match_key(left_subtitle) == title_match_key(right_subtitle)
        )

    studio_suffix = re.fullmatch(r"(.+?)\s+\(([^()]*)\)", candidate_title)
    title_without_studio = candidate_title
    if studio_suffix:
        if (
            not studio_name
            or title_match_key(studio_suffix.group(2))
            != title_match_key(studio_name)
        ):
            return False
        title_without_studio = studio_suffix.group(1).strip()
        if not (candidate.get("studio") or {}).get("name"):
            candidate["_gae_listing_studio"] = studio_suffix.group(2).strip()

    if (
        title_match_key(title_without_studio) == title_match_key(target)
        or same_components(title_without_studio, target)
    ):
        if studio_suffix:
            candidate[field] = title_without_studio
        return True
    return False


def gae_candidate_identity_keys(candidate: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    image_url = str(candidate.get("image") or "")
    product_id = re.search(
        r"/movie/(\d+)(?:/|$)", urllib.parse.urlsplit(image_url).path
    )
    if product_id:
        keys.append(f"product:{product_id.group(1)}")

    urls = merge_unique(
        candidate.get("urls"),
        [candidate["url"]] if candidate.get("url") else [],
    )
    for url in urls:
        path = urllib.parse.urlsplit(url).path
        product_id = re.match(r"/(\d+)(?:/|$)", path)
        if product_id:
            keys.append(f"product:{product_id.group(1)}")
            continue
        slug = path.rsplit("/", 1)[-1].casefold()
        slug = re.sub(r"(?:-gay)?-porn-(?:movies|videos)\.html$", "", slug)
        if slug:
            keys.append(f"slug:{slug}")
    return list(dict.fromkeys(keys))


def gae_candidate_display_key(candidate: dict[str, Any]) -> str:
    title = str(candidate.get("title") or "").strip()
    studio_suffix = re.fullmatch(r"(.+?)\s+\(([^()]*)\)", title)
    if not studio_suffix:
        return ""
    return (
        f"{title_match_key(studio_suffix.group(1))}:"
        f"{title_match_key(studio_suffix.group(2))}"
    )


def search_candidate_identity(candidate: dict[str, Any]) -> str:
    urls = merge_unique(
        candidate.get("urls"),
        [candidate["url"]] if candidate.get("url") else [],
    )
    if urls:
        return "url:" + urls[0].rstrip("/").casefold()
    for field in ("tmdb_id", "remote_site_id", "id", "code"):
        value = str(candidate.get(field) or "").strip()
        if value:
            return f"{field}:{value.casefold()}"
    return ""


class GayAdultEmpireSearchParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.candidates: list[dict[str, str]] = []
        self.active_candidate: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if (
            tag == "a"
            and self.active_candidate is None
            and "boxcover" in (attributes.get("class") or "").split()
        ):
            title = str(attributes.get("aria-label") or "").strip()
            title = re.sub(r"^View\s+", "", title, flags=re.IGNORECASE)
            self.active_candidate = {
                "title": title,
                "url": str(attributes.get("href") or "").strip(),
                "image": "",
            }
        elif tag == "img" and self.active_candidate is not None:
            if not self.active_candidate["title"]:
                title = str(attributes.get("title") or attributes.get("alt") or "")
                title = re.sub(r"\s+Boxcover$", "", title.strip(), flags=re.IGNORECASE)
                self.active_candidate["title"] = title
            self.active_candidate["image"] = str(attributes.get("src") or "").strip()

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.active_candidate is not None:
            candidate = self.active_candidate
            if candidate["title"] and candidate["url"]:
                candidate["url"] = urllib.parse.urljoin(
                    "https://www.gaydvdempire.com/", candidate["url"]
                )
                candidate["image"] = urllib.parse.urljoin(
                    "https://www.gaydvdempire.com/", candidate["image"]
                )
                self.candidates.append(candidate)
            self.active_candidate = None


class MetadataAutomation(PerformerMetadataAutomation):
    def __init__(self, client: StashClient, apply: bool = False) -> None:
        super().__init__(client, apply)
        self.tmdb_api_key = os.environ.get("TMDB_API_KEY", "").strip()
        self.gayadultempire_scene_scraper = ""
        self.tpdb_group_scraper = ""
        self.tags_by_name: dict[str, str] = {}
        self.provider_configuration()

    def provider_configuration(self) -> None:
        group_scrapers = self.client.graphql(GROUP_SCRAPERS_QUERY).get("listScrapers") or []
        scene_scrapers = self.client.graphql(SCENE_SCRAPERS_QUERY).get("listScrapers") or []

        def scraper_id(scrapers: list[dict[str, Any]], wanted: str) -> str:
            normalized = normalize_name(wanted)
            for scraper in scrapers:
                if normalized in {
                    normalize_name(scraper.get("id")),
                    normalize_name(scraper.get("name")),
                }:
                    return str(scraper.get("id") or "")
            return ""

        missing: list[str] = []
        for provider in ("GEVI", "GayAdultEmpire", "TMDB"):
            if not scraper_id(group_scrapers, provider):
                missing.append(f"{provider} Group scraper")
        self.tpdb_group_scraper = (
            scraper_id(group_scrapers, "TPDB")
            or scraper_id(group_scrapers, "ThePornDB")
        )
        self.gayadultempire_scene_scraper = scraper_id(
            scene_scrapers, "GayAdultEmpire"
        )
        if not self.gayadultempire_scene_scraper:
            missing.append("GayAdultEmpire Scene scraper")
        if not self.tmdb_api_key:
            missing.append("TMDB_API_KEY for direct Scene fallback")
        if missing:
            raise ConfigurationError(
                "Configure these integrations in Stash, then retry: "
                + ", ".join(missing)
                + ". No custom scraper will be used."
            )

    def load_tags(self) -> None:
        self.tags_by_name = {}
        for tag in self.client.tags():
            tag_id = str(tag.get("id") or "")
            if not tag_id:
                continue
            names = [tag.get("name"), *(tag.get("aliases") or [])]
            for name in names:
                key = str(name or "").strip().casefold()
                if key:
                    self.tags_by_name.setdefault(key, tag_id)

    def ensure_tag(self, name: str) -> str | None:
        existing = self.tags_by_name.get(name.casefold())
        if existing:
            return existing
        if not self.apply:
            LOG.info("DRY-RUN create tag=%s", name)
            return None
        created = self.client.graphql(
            "mutation MetadataAutomationCreateTag($input: TagCreateInput!) { "
            "tagCreate(input: $input) { id name } }",
            {"input": {"name": name}},
        ).get("tagCreate")
        if not created or not created.get("id"):
            raise AutomationError(f"Stash did not create the {name!r} tag")
        tag_id = str(created["id"])
        self.tags_by_name[name.casefold()] = tag_id
        LOG.info("Created tag=%s id=%s", name, tag_id)
        return tag_id

    def scrape_candidates(
        self,
        query: str,
        source: dict[str, Any],
        kind: str,
        scene_id: str = "",
        studio_name: str = "",
        match_query: str = "",
    ) -> list[dict[str, Any]]:
        if kind != "scene":
            return super().scrape_candidates(query, source, kind)
        if source.get("tmdb_api"):
            return self.tmdb_scene_candidates(
                query, studio_name, match_query or query
            )
        result_name = "scrapeSingleScene"
        gql = SCENE_SCRAPE_QUERY
        input_data = {"query": query}
        if scene_id and source.get("stash_box_endpoint"):
            input_data["scene_id"] = scene_id
        result = self.client.graphql(
            gql,
            {"source": source, "input": input_data},
        ).get(result_name)
        if result is None:
            return []
        if isinstance(result, dict):
            return [result]
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        return []

    def gayadultempire_dvd_scene_candidates(
        self, query: str
    ) -> list[dict[str, Any]]:
        search_url = (
            "https://www.gaydvdempire.com/dvd/search?"
            + urllib.parse.urlencode({"q": query})
        )
        request = urllib.request.Request(
            search_url,
            headers={
                "Accept": "text/html",
                "Cookie": "ageConfirmed=true",
                "User-Agent": "StashMetadataAutomation/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                final_url = response.geturl()
                payload = response.read(MAX_GAE_SEARCH_BYTES + 1)
        except urllib.error.HTTPError as error:
            raise AutomationError(
                f"GayDVD Empire DVD search HTTP {error.code}"
            ) from None
        except urllib.error.URLError as error:
            raise AutomationError(
                f"GayDVD Empire DVD search network error: {error.reason}"
            ) from None
        except TimeoutError:
            raise AutomationError("GayDVD Empire DVD search timed out") from None

        if len(payload) > MAX_GAE_SEARCH_BYTES:
            raise AutomationError("GayDVD Empire DVD search page exceeds 5 MiB")
        html = payload.decode("utf-8", errors="replace")
        if "ageconfirmation" in final_url.casefold() or "Confirm You are Over 18" in html:
            raise AutomationError("GayDVD Empire DVD search returned the age-confirmation page")

        parser = GayAdultEmpireSearchParser()
        parser.feed(html)
        return parser.candidates

    def gayadultempire_scene_candidates(
        self,
        query: str,
        source: dict[str, Any],
        scene_id: str,
        studio_name: str,
        match_query: str,
    ) -> list[dict[str, Any]]:
        errors: list[str] = []
        vod_candidates: list[dict[str, Any]] = []
        dvd_candidates: list[dict[str, Any]] = []
        try:
            vod_candidates = self.scrape_candidates(
                query,
                source,
                "scene",
                scene_id=scene_id,
                studio_name=studio_name,
                match_query=match_query,
            )
        except AutomationError as error:
            errors.append(f"VOD search failed: {error}")
        LOG.info(
            "Scene id=%s GAE catalog=VOD query=%r candidates=%d",
            scene_id,
            query,
            len(vod_candidates),
        )
        try:
            dvd_candidates = self.gayadultempire_dvd_scene_candidates(query)
        except AutomationError as error:
            errors.append(f"DVD search failed: {error}")
        LOG.info(
            "Scene id=%s GAE catalog=DVD query=%r candidates=%d",
            scene_id,
            query,
            len(dvd_candidates),
        )
        if errors:
            raise AutomationError(
                "GayAdultEmpire catalog search incomplete: " + "; ".join(errors)
            )

        for candidate in dvd_candidates:
            candidate["_gae_catalog"] = "DVD"
        for candidate in vod_candidates:
            candidate["_gae_catalog"] = "VOD"

        candidates: list[dict[str, Any]] = []
        identity_indexes: dict[str, int] = {}
        for candidate in [*dvd_candidates, *vod_candidates]:
            urls = merge_unique(
                candidate.get("urls"),
                [candidate["url"]] if candidate.get("url") else [],
            )
            identity_keys = gae_candidate_identity_keys(candidate)
            existing_index = next(
                (
                    identity_indexes[key]
                    for key in identity_keys
                    if key in identity_indexes
                ),
                None,
            )
            catalog = str(candidate.get("_gae_catalog") or "")
            display_key = gae_candidate_display_key(candidate)
            if existing_index is None and catalog and display_key:
                existing_index = next(
                    (
                        index
                        for index, existing in enumerate(candidates)
                        if catalog
                        not in (existing.get("_gae_catalogs") or [])
                        and display_key == gae_candidate_display_key(existing)
                    ),
                    None,
                )
            if existing_index is None:
                existing_index = len(candidates)
                candidate_urls = merge_unique(
                    candidate.get("urls"),
                    [candidate["url"]] if candidate.get("url") else [],
                )
                if candidate_urls:
                    candidate["urls"] = candidate_urls
                    candidate["url"] = candidate_urls[0]
                candidate["_gae_catalogs"] = [catalog] if catalog else []
                candidates.append(candidate)
                for key in identity_keys:
                    identity_indexes[key] = existing_index
                continue

            existing = candidates[existing_index]
            merged_urls = merge_unique(existing.get("urls"), urls)
            existing["urls"] = merged_urls
            if merged_urls:
                existing["url"] = merged_urls[0]
            if not existing.get("image") and candidate.get("image"):
                existing["image"] = candidate["image"]
            if catalog and catalog not in (existing.get("_gae_catalogs") or []):
                existing.setdefault("_gae_catalogs", []).append(catalog)
            for key in identity_keys:
                identity_indexes[key] = existing_index
        for candidate in candidates:
            candidate.pop("_gae_catalog", None)
        return candidates

    def tmdb_scene_candidates(
        self, query: str, studio_name: str = "", match_query: str = ""
    ) -> list[dict[str, Any]]:
        if not self.tmdb_api_key:
            raise ConfigurationError("Set TMDB_API_KEY in .env for the direct Scene fallback")
        params = urllib.parse.urlencode(
            {
                "api_key": self.tmdb_api_key,
                "query": query,
                "include_adult": "true",
                "language": "en-US",
                "page": "1",
            }
        )
        request = urllib.request.Request(
            f"https://api.themoviedb.org/3/search/movie?{params}",
            headers={
                "Accept": "application/json",
                "User-Agent": "StashMetadataAutomation/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise AutomationError(f"TMDB API HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise AutomationError(f"TMDB API network error: {error.reason}") from None
        except TimeoutError:
            raise AutomationError("TMDB API request timed out") from None
        except json.JSONDecodeError:
            raise AutomationError("TMDB API returned invalid JSON") from None
        if not isinstance(data, dict) or data.get("success") is False:
            raise AutomationError(
                f"TMDB API error: {data.get('status_message', 'invalid response') if isinstance(data, dict) else 'invalid response'}"
            )
        results = data.get("results")
        if not isinstance(results, list):
            raise AutomationError("TMDB API response has no results list")
        candidates: list[dict[str, Any]] = []
        adult_result_count = 0
        non_adult_titles: list[str] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            if item.get("adult") is True:
                adult_result_count += 1
            else:
                title = str(item.get("title") or "").strip()
                if title:
                    non_adult_titles.append(title)
            candidate = tmdb_scene_candidate(item)
            if candidate is not None:
                if studio_name and title_match_key(candidate["title"]) == title_match_key(
                    match_query or query
                ):
                    try:
                        if not self.tmdb_movie_has_studio(
                            candidate["tmdb_id"], studio_name
                        ):
                            LOG.info(
                                "TMDB candidate id=%s skipped: production company "
                                "does not match Studio=%s",
                                candidate["tmdb_id"],
                                studio_name,
                            )
                            continue
                    except AutomationError as error:
                        LOG.error(
                            "TMDB candidate id=%s Studio verification failed: %s",
                            candidate["tmdb_id"],
                            error,
                        )
                        continue
                candidates.append(candidate)
        if not candidates:
            LOG.info(
                "TMDB query=%r search_results=%d adult_results=%d "
                "non_adult_titles=%r",
                query,
                len(results),
                adult_result_count,
                non_adult_titles,
            )
        return candidates

    def tmdb_movie_has_studio(self, tmdb_id: str, studio_name: str) -> bool:
        params = urllib.parse.urlencode(
            {"api_key": self.tmdb_api_key, "language": "en-US"}
        )
        request = urllib.request.Request(
            f"https://api.themoviedb.org/3/movie/{tmdb_id}?{params}",
            headers={
                "Accept": "application/json",
                "User-Agent": "StashMetadataAutomation/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise AutomationError(f"TMDB movie details API HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise AutomationError(
                f"TMDB movie details API network error: {error.reason}"
            ) from None
        except TimeoutError:
            raise AutomationError("TMDB movie details API request timed out") from None
        except json.JSONDecodeError:
            raise AutomationError("TMDB movie details API returned invalid JSON") from None
        if not isinstance(data, dict) or data.get("success") is False:
            raise AutomationError("TMDB movie details API returned an invalid response")
        companies = data.get("production_companies")
        if not isinstance(companies, list):
            raise AutomationError(
                "TMDB movie details response has no production companies list"
            )
        studio_key = title_match_key(studio_name)
        return any(
            isinstance(company, dict)
            and title_match_key(company.get("name")) == studio_key
            for company in companies
        )

    def tmdb_scene_performers(
        self, candidate: dict[str, Any]
    ) -> list[dict[str, str]]:
        tmdb_id = str(candidate.get("tmdb_id") or "").strip()
        if not tmdb_id.isdigit():
            return []
        if not self.tmdb_api_key:
            raise ConfigurationError("Set TMDB_API_KEY in .env to read TMDB movie credits")
        params = urllib.parse.urlencode(
            {"api_key": self.tmdb_api_key, "language": "en-US"}
        )
        request = urllib.request.Request(
            f"https://api.themoviedb.org/3/movie/{tmdb_id}/credits?{params}",
            headers={
                "Accept": "application/json",
                "User-Agent": "StashMetadataAutomation/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise AutomationError(f"TMDB credits API HTTP {error.code}") from None
        except urllib.error.URLError as error:
            raise AutomationError(
                f"TMDB credits API network error: {error.reason}"
            ) from None
        except TimeoutError:
            raise AutomationError("TMDB credits API request timed out") from None
        except json.JSONDecodeError:
            raise AutomationError("TMDB credits API returned invalid JSON") from None
        if not isinstance(data, dict) or data.get("success") is False:
            raise AutomationError("TMDB credits API returned an invalid response")
        cast = data.get("cast")
        if not isinstance(cast, list):
            raise AutomationError("TMDB credits API response has no cast list")
        names: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in cast:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            key = normalize_name(name)
            if name and key and key not in seen:
                names.append({"name": name})
                seen.add(key)
        return names

    def scrape_group_url_candidates(self, url: str) -> list[dict[str, Any]]:
        result = self.client.graphql(
            GROUP_URL_SCRAPE_QUERY,
            {"url": url},
        ).get("scrapeGroupURL")
        if result is None:
            return []
        if isinstance(result, dict):
            return [result]
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        return []

    def scrape_scene_url_candidates(self, url: str) -> list[dict[str, Any]]:
        result = self.client.graphql(
            SCENE_URL_SCRAPE_QUERY,
            {"url": url},
        ).get("scrapeSceneURL")
        if result is None:
            return []
        if isinstance(result, dict):
            return [result]
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        return []

    def select_gae_scene_match(
        self,
        candidates: list[dict[str, Any]],
        target: str,
        field: str,
        studio_name: str,
        scene_id: str,
        additional_targets: list[str] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        title_targets = [target, *(additional_targets or [])]
        studio_key = title_match_key(studio_name)
        matched_target = ""
        matching_titles: list[dict[str, Any]] = []
        for title_target in title_targets:
            matching_titles = [
                candidate
                for candidate in candidates
                if isinstance(candidate, dict)
                and gae_candidate_title_matches(
                    candidate, title_target, field, studio_name
                )
            ]
            if matching_titles:
                matched_target = title_target
                break
        if not matching_titles:
            return select_title_match_targets(candidates, title_targets, field)
        if not studio_name:
            return select_title_match(matching_titles, matched_target, field)

        def metadata_status(candidate: dict[str, Any]) -> str:
            candidate_studio = str(
                (candidate.get("studio") or {}).get("name")
                or candidate.get("_gae_listing_studio")
                or ""
            ).strip()
            if not candidate_studio:
                return "unknown"
            return (
                "match"
                if title_match_key(candidate_studio) == studio_key
                else "mismatch"
            )

        candidate_statuses: dict[int, str] = {}
        detail_cache: dict[str, list[dict[str, Any]]] = {}
        for candidate in matching_titles:
            status = metadata_status(candidate)
            has_missing_metadata = not (candidate.get("studio") or {}).get("name")
            if status == "mismatch" or (status == "match" and not has_missing_metadata):
                candidate_statuses[id(candidate)] = status
                continue

            urls_value = candidate.get("urls")
            candidate_urls = (
                [url for url in urls_value if isinstance(url, str)]
                if isinstance(urls_value, list)
                else []
            )
            if isinstance(candidate.get("url"), str):
                candidate_urls.append(candidate["url"])
            gae_urls = group_urls_for_provider(candidate_urls, "GayAdultEmpire")
            for url in gae_urls:
                url_key = url.rstrip("/").casefold()
                if url_key not in detail_cache:
                    try:
                        detail_cache[url_key] = self.scrape_scene_url_candidates(url)
                    except AutomationError as error:
                        LOG.error(
                            "Scene id=%s GAE candidate URL scrape failed url=%s: %s",
                            scene_id,
                            url,
                            error,
                        )
                        detail_cache[url_key] = []
                details = detail_cache[url_key]
                matching_details = [
                    detail
                    for detail in details
                    if gae_candidate_title_matches(
                        detail, matched_target, field, studio_name
                    )
                ]
                if details and not matching_details:
                    candidate_statuses[id(candidate)] = "mismatch"
                    break
                detail_statuses = [
                    metadata_status(detail) for detail in matching_details
                ]
                LOG.info(
                    "Scene id=%s GAE candidate URL=%s title_matches=%d "
                    "studios=%r metadata=%r",
                    scene_id,
                    url,
                    len(matching_details),
                    [
                        str((detail.get("studio") or {}).get("name") or "")
                        for detail in matching_details
                    ],
                    detail_statuses,
                )
                if any(status == "match" for status in detail_statuses):
                    matching_detail = next(
                        detail
                        for detail, status in zip(matching_details, detail_statuses)
                        if status == "match"
                    )
                    candidate["studio"] = matching_detail.get("studio")
                    candidate["date"] = matching_detail.get("date")
                    candidate["production_date"] = matching_detail.get(
                        "production_date"
                    )
                    candidate_statuses[id(candidate)] = "match"
                    break
                if "mismatch" in detail_statuses:
                    candidate_statuses[id(candidate)] = "mismatch"
                    break
            else:
                candidate_statuses[id(candidate)] = status

        matches = [
            candidate
            for candidate in matching_titles
            if candidate_statuses.get(id(candidate)) == "match"
        ]
        inbuilt_scraper_matches = [
            candidate
            for candidate in matches
            if "VOD" in (candidate.get("_gae_catalogs") or [])
        ]
        preferred_matches = inbuilt_scraper_matches or matches
        unknowns = [
            candidate
            for candidate in matching_titles
            if candidate_statuses.get(id(candidate), "unknown") == "unknown"
        ]
        if len(preferred_matches) == 1:
            if unknowns and not inbuilt_scraper_matches:
                LOG.info(
                    "Scene id=%s GAE selected unique Studio match despite "
                    "%d unresolved same-title candidate(s)",
                    scene_id,
                    len(unknowns),
                )
            return preferred_matches[0], "studio_match"
        if not matches and len(matching_titles) == 1 and unknowns:
            return matching_titles[0], select_title_match(
                candidates, matched_target, field
            )[1]
        if not matches and len(matching_titles) == 1:
            return None, "studio_mismatch"
        return None, "ambiguous"

    def matching_results(
        self,
        entity: str,
        name: str,
        providers: list[tuple[str, dict[str, Any]]],
        field: str,
        scene_id: str = "",
        studio_name: str = "",
    ):
        skip_tpdb = False
        if entity == "scene":
            match_name, subtitle = split_title_components(name)
            search_names = [match_name]
            if subtitle:
                search_names.append(subtitle)
            search_queries = list(
                dict.fromkeys(
                    query
                    for query in (title_search_query(value) for value in search_names)
                    if query
                )
            )
            title_match_targets = (
                [f"{match_name} - {subtitle}", match_name]
                if subtitle
                else [match_name]
            )
        else:
            match_name = name
            search_queries = [name]
            title_match_targets = [name]

        for provider_name, source in providers:
            if entity == "performer" and provider_name == "TPDB" and skip_tpdb:
                LOG.info(
                    "performer provider=TPDB skipped=ambiguous StashDB result; "
                    "falling back to GEVI"
                )
                continue
            candidates: list[dict[str, Any]] = []
            prior_query_candidates: list[dict[str, Any]] = []
            prior_query_identities: set[str] = set()
            for search_query in search_queries:
                try:
                    if entity == "scene" and provider_name == "GayAdultEmpire":
                        query_candidates = self.gayadultempire_scene_candidates(
                            search_query,
                            source,
                            scene_id,
                            studio_name,
                            match_name,
                        )
                    else:
                        query_candidates = self.scrape_candidates(
                            search_query,
                            source,
                            entity,
                            scene_id=scene_id,
                            studio_name=studio_name,
                            match_query=match_name if entity == "scene" else "",
                        )
                except AutomationError as error:
                    LOG.error(
                        "%s provider=%s query=%r failed: %s",
                        entity,
                        provider_name,
                        search_query,
                        error,
                    )
                    continue
                for candidate in query_candidates:
                    if entity != "scene":
                        candidates.append(candidate)
                        continue
                    identity = search_candidate_identity(candidate)
                    if (
                        (identity and identity in prior_query_identities)
                        or (
                            not identity
                            and candidate in prior_query_candidates
                        )
                    ):
                        continue
                    candidates.append(candidate)
                if entity == "scene":
                    prior_query_candidates.extend(query_candidates)
                    prior_query_identities.update(
                        identity
                        for candidate in query_candidates
                        if (identity := search_candidate_identity(candidate))
                    )
            if entity == "scene":
                selected, status = (
                    self.select_gae_scene_match(
                        candidates,
                        title_match_targets[0],
                        field,
                        studio_name,
                        scene_id,
                        additional_targets=title_match_targets[1:],
                    )
                    if provider_name == "GayAdultEmpire"
                    else select_title_match_targets(
                        candidates,
                        title_match_targets,
                        field,
                    )
                )
                title_matched_candidates = [
                    candidate
                    for candidate in candidates
                    if isinstance(candidate, dict)
                    and any(
                        gae_candidate_title_matches(
                            candidate, title_target, field, studio_name
                        )
                        for title_target in title_match_targets
                    )
                ]
                exact_title_candidates = [
                    {
                        "title": str(candidate.get(field) or ""),
                        "studio": str(
                            (candidate.get("studio") or {}).get("name")
                            or candidate.get("_gae_listing_studio")
                            or ""
                        ),
                    }
                    for candidate in title_matched_candidates
                ]
                if (
                    provider_name == "GayAdultEmpire"
                    and candidates
                    and not exact_title_candidates
                ):
                    LOG.info(
                        "scene provider=%s unmatched_candidate_titles=%r",
                        provider_name,
                        [
                            str(candidate.get(field) or "")
                            for candidate in candidates
                            if isinstance(candidate, dict) and candidate.get(field)
                        ],
                    )
                LOG.info(
                    "scene provider=%s queries=%r search_candidates=%d "
                    "exact_title_candidates=%r target_studio=%r",
                    provider_name,
                    search_queries,
                    len(candidates),
                    exact_title_candidates,
                    studio_name,
                )
            else:
                selected, status = select_exact_match(candidates, name, field)
            LOG.info(
                "%s provider=%s queries=%r candidates=%d result=%s",
                entity,
                provider_name,
                search_queries,
                len(candidates),
                status,
            )
            if selected:
                yield selected, provider_name, source
            if entity == "performer" and provider_name == "StashDB" and status == "ambiguous":
                skip_tpdb = True
                LOG.warning(
                    "Performer %s has multiple exact StashDB matches; "
                    "skipping TPDB and falling back to GEVI",
                    name,
                )

    def scene_providers(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (
                "GayAdultEmpire",
                {"scraper_id": self.gayadultempire_scene_scraper},
            ),
            # Disabled for feature Scenes: these catalogs are scene-focused.
            # ("StashDB", {"stash_box_endpoint": self.stashdb_endpoint}),
            # ("TPDB", {"stash_box_endpoint": self.tpdb_endpoint}),
            ("TMDB", {"tmdb_api": True}),
        ]

    def group_providers(self) -> list[str]:
        providers = ["GEVI", "GayAdultEmpire", "TMDB"]
        if getattr(self, "tpdb_group_scraper", ""):
            providers.append("TPDB")
        return providers

    def ensure_scene_tag(self, scene: dict[str, Any], tag_name: str) -> None:
        tag_id = self.ensure_tag(tag_name)
        existing_ids = [
            str(tag.get("id"))
            for tag in scene.get("tags") or []
            if tag.get("id")
        ]
        existing_names = {
            str(tag.get("name") or "").casefold() for tag in scene.get("tags") or []
        }
        if tag_name.casefold() in existing_names:
            return
        if not tag_id:
            return
        input_data = {
            "id": str(scene["id"]),
            "tag_ids": list(dict.fromkeys([*existing_ids, tag_id])),
        }
        self.update_scene(input_data, f"add {tag_name} tag")
        scene.setdefault("tags", []).append({"id": tag_id, "name": tag_name})

    def resolve_scraped_tags(
        self,
        scraped_tags: list[dict[str, Any]],
        entity_label: str,
    ) -> dict[str, dict[str, str]]:
        resolved: dict[str, dict[str, str]] = {}
        names: list[str] = []
        seen_names: set[str] = set()
        for scraped_tag in scraped_tags:
            if not isinstance(scraped_tag, dict):
                continue
            name = str(scraped_tag.get("name") or "").strip()
            key = name.casefold()
            if not key or key in seen_names:
                continue
            seen_names.add(key)
            names.append(name)
            tag_id = self.ensure_tag(name)
            if tag_id:
                resolved[tag_id] = {"id": tag_id, "name": name}
        if names:
            LOG.info("%s scraper tags=%s", entity_label, ", ".join(names))
        return resolved

    @staticmethod
    def merge_scraped_tag_ids(
        entity: dict[str, Any],
        staged_tags: dict[str, dict[str, str]],
        update: dict[str, Any],
    ) -> None:
        existing_ids = [
            str(tag["id"])
            for tag in entity.get("tags") or []
            if tag.get("id")
        ]
        merged_ids = list(dict.fromkeys([*existing_ids, *staged_tags]))
        if merged_ids != existing_ids:
            update["tag_ids"] = merged_ids

    @staticmethod
    def attach_scraped_tags(
        entity: dict[str, Any],
        staged_tags: dict[str, dict[str, str]],
    ) -> None:
        existing_ids = {
            str(tag["id"])
            for tag in entity.get("tags") or []
            if tag.get("id")
        }
        for tag_id, tag in staged_tags.items():
            if tag_id not in existing_ids:
                entity.setdefault("tags", []).append(tag)
                existing_ids.add(tag_id)

    def ensure_studio(self, name: str, studios: list[dict[str, Any]]) -> dict[str, Any] | None:
        literal_matches = [
            studio
            for studio in studios
            if normalize_name(studio.get("name")) == normalize_name(name)
        ]
        if len(literal_matches) == 1:
            return literal_matches[0]
        if len(literal_matches) > 1:
            LOG.warning("Studio name match is ambiguous; preserving current metadata")
            return None

        matches = [
            studio
            for studio in studios
            if title_match_key(studio.get("name")) == title_match_key(name)
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            LOG.warning("Studio name match is ambiguous; preserving current metadata")
            return None
        if not self.apply:
            LOG.info("DRY-RUN create Studio from filename")
            studio = {
                "id": f"dry-run-studio-{normalize_name(name)}",
                "name": name,
            }
            studios.append(studio)
            return studio
        studio = self.client.graphql(
            "mutation MetadataAutomationCreateStudio($input: StudioCreateInput!) { "
            "studioCreate(input: $input) { id name } }",
            {"input": {"name": name}},
        ).get("studioCreate")
        if not studio or not studio.get("id"):
            raise AutomationError(f"Stash did not create Studio {name!r}")
        studios.append(studio)
        LOG.info("Created Studio from filename id=%s", studio["id"])
        return studio

    def assign_filename_studio(
        self,
        scene: dict[str, Any],
        group: dict[str, Any] | None,
        studios: list[dict[str, Any]],
    ) -> None:
        parsed = next(
            (
                parse_scene_filename(str((file or {}).get("path") or ""))
                for file in scene.get("files") or []
                if parse_scene_filename(str((file or {}).get("path") or ""))
            ),
            None,
        )
        studio_name = (parsed or {}).get("studio", "")
        if not studio_name:
            return
        studio = self.ensure_studio(studio_name, studios)
        if not studio:
            return
        studio_id = str(studio["id"])
        if not scene.get("studio"):
            self.update_scene(
                {"id": str(scene["id"]), "studio_id": studio_id},
                "set Studio from filename",
            )
            scene["studio"] = studio
        if group and not group.get("studio"):
            self.update_group(
                {"id": str(group["id"]), "studio_id": studio_id},
                "set Group Studio from filename",
            )
            group["studio"] = studio

    def update_scene(self, input_data: dict[str, Any], action: str) -> None:
        scene_id = input_data["id"]
        if not self.apply:
            LOG.info("DRY-RUN Scene id=%s action=%s fields=%s", scene_id, action, sorted(input_data))
            return
        result = self.client.graphql(
            "mutation MetadataAutomationUpdateScene($input: SceneUpdateInput!) { "
            "sceneUpdate(input: $input) { id title } }",
            {"input": input_data},
        ).get("sceneUpdate")
        if not result:
            raise AutomationError(f"Stash did not update Scene {scene_id} ({action})")
        LOG.info(
            "Updated Scene id=%s action=%s fields=%s",
            scene_id,
            action,
            sorted(set(input_data) - {"id"}),
        )

    def update_group(self, input_data: dict[str, Any], action: str) -> None:
        group_id = input_data["id"]
        if not self.apply:
            LOG.info("DRY-RUN Group id=%s action=%s fields=%s", group_id, action, sorted(input_data))
            return
        result = self.client.graphql(
            "mutation MetadataAutomationUpdateGroup($input: GroupUpdateInput!) { "
            "groupUpdate(input: $input) { id name } }",
            {"input": input_data},
        ).get("groupUpdate")
        if not result:
            raise AutomationError(f"Stash did not update Group {group_id} ({action})")
        LOG.info(
            "Updated Group id=%s action=%s fields=%s",
            group_id,
            action,
            sorted(set(input_data) - {"id"}),
        )

    def find_or_create_group(
        self, scene: dict[str, Any], groups: list[dict[str, Any]], query_name: str
    ) -> dict[str, Any] | None:
        assigned = [
            relation.get("group")
            for relation in scene.get("groups") or []
            if relation.get("group")
        ]
        if assigned:
            return assigned[0]
        matches = [
            group
            for group in groups
            if title_match_key(group.get("name")) == title_match_key(query_name)
        ]
        if len(matches) == 1:
            group = matches[0]
            LOG.info("Reusing Group id=%s for Scene id=%s", group["id"], scene["id"])
        elif len(matches) > 1:
            LOG.warning(
                "Scene id=%s Group match ambiguous count=%d",
                scene["id"],
                len(matches),
            )
            return None
        elif not self.apply:
            LOG.info(
                "DRY-RUN create and link feature Group for Scene id=%s",
                scene["id"],
            )
            group = {
                "id": f"dry-run-{scene['id']}",
                "name": query_name,
                "urls": [],
                "front_image_path": "",
                "back_image_path": "",
                "duration": None,
            }
            groups.append(group)
        else:
            group = self.client.graphql(
                "mutation MetadataAutomationCreateGroup($input: GroupCreateInput!) { "
                "groupCreate(input: $input) { id name aliases duration date director synopsis urls front_image_path back_image_path } }",
                {"input": {"name": query_name}},
            ).get("groupCreate")
            if not group or not group.get("id"):
                raise AutomationError(f"Stash did not create a Group for Scene {scene['id']}")
            group.setdefault("urls", [])
            group.setdefault("front_image_path", "")
            group.setdefault("back_image_path", "")
            group.setdefault("duration", None)
            groups.append(group)
            LOG.info("Created feature Group id=%s", group["id"])
        relation_list = [
            {"group_id": str(item["id"]), "scene_index": relation.get("scene_index")}
            for relation in scene.get("groups") or []
            for item in [relation.get("group") or {}]
            if item.get("id")
        ]
        relation_list.append({"group_id": str(group["id"]), "scene_index": 0})
        self.update_scene(
            {"id": str(scene["id"]), "groups": relation_list},
            "link feature Group",
        )
        scene.setdefault("groups", []).append(
            {"group": group, "scene_index": 0}
        )
        return group

    def scrape_scene(
        self,
        scene: dict[str, Any],
        query_name: str,
        performers: list[dict[str, Any]],
        discover_group_urls: bool = False,
    ) -> tuple[list[str], str | None]:
        main_title, subtitle = split_title_components(query_name)
        main_title = title_search_query(main_title)
        title_match_targets = (
            [f"{main_title} - {subtitle}", main_title]
            if subtitle
            else [main_title]
        )
        missing_title = is_blank(scene.get("title"))
        # Stash exposes screenshots, but not whether a separate cover image is set.
        missing_cover = True
        update: dict[str, Any] = {"id": str(scene["id"])}
        urls: list[str] = []
        group_urls: list[str] = []
        found_provider = False
        performers_resolved = bool(scene.get("performers"))
        scraped_scene_tags: dict[str, dict[str, str]] = {}
        gae_matched = False
        tmdb_cast_candidate: dict[str, Any] | None = None
        gae_url_cast_available = False
        studio_name = str((scene.get("studio") or {}).get("name") or "").strip()

        def metadata_complete() -> bool:
            return (
                not missing_title
                and not missing_cover
                and performers_resolved
                and (not discover_group_urls or group_urls)
            )

        for selected, provider, source in self.matching_results(
            "scene",
            query_name,
            self.scene_providers(),
            "title",
            scene_id=str(scene["id"]),
            studio_name=studio_name,
        ):
            found_provider = True
            if provider == "GayAdultEmpire":
                gae_matched = True
            scraped_scene_tags.update(
                self.resolve_scraped_tags(
                    selected.get("tags") or [],
                    f"Scene id={scene['id']}",
                )
            )
            self.merge_scraped_tag_ids(scene, scraped_scene_tags, update)
            for field in (
                "title",
                "code",
                "details",
                "director",
                "date",
                "production_date",
            ):
                current = scene.get(field) if field not in update else update.get(field)
                if is_blank(current) and not is_blank(selected.get(field)):
                    update[field] = selected[field]
            if missing_title and not is_blank(selected.get("title")):
                missing_title = False
            if missing_cover and selected.get("image"):
                try:
                    update["cover_image"] = (
                        image_data_url(selected["image"])
                        if self.apply
                        else "<scraper supplied image>"
                    )
                except AutomationError as error:
                    LOG.error("Scene id=%s cover image skipped: %s", scene["id"], error)
                else:
                    missing_cover = False
            if provider == "TMDB" and not gae_matched:
                tmdb_cast_candidate = selected
            elif selected.get("performers") and (
                provider == "GayAdultEmpire" or not performers_resolved
            ):
                scraped_performers = selected.get("performers") or []
                performer_names = [
                    str(performer.get("name") or "").strip()
                    for performer in scraped_performers
                    if isinstance(performer, dict) and performer.get("name")
                ]
                LOG.info(
                    "Scene id=%s provider=%s performers=%d names=%r",
                    scene["id"],
                    provider,
                    len(scraped_performers),
                    performer_names,
                )
                performer_ids = self.resolve_scene_performers(
                    scene,
                    scraped_performers,
                    source,
                    performers,
                )
                update["performer_ids"] = performer_ids
                performers_resolved = True
            group_urls = merge_unique(
                group_urls,
                group_urls_from_scene_result(selected, main_title),
            )
            urls = merge_unique(
                urls,
                selected.get("urls")
                or ([selected.get("url")] if selected.get("url") else []),
            )
            if metadata_complete():
                break
        scene_urls = merge_unique(scene.get("urls"), urls)
        gae_scene_urls = group_urls_for_provider(scene_urls, "GayAdultEmpire")
        needs_url_scrape = (
            bool(gae_scene_urls)
            or not performers_resolved
            or any(
                is_blank(scene.get(field)) and is_blank(update.get(field))
                for field in ("director", "date", "production_date")
            )
        )
        if needs_url_scrape:
            for url in gae_scene_urls:
                try:
                    candidates = self.scrape_scene_url_candidates(url)
                except AutomationError as error:
                    LOG.error(
                        "Scene id=%s provider=GayAdultEmpire URL scrape failed: %s",
                        scene["id"],
                        error,
                    )
                    continue
                selected, status = select_scene_title_match_targets(
                    candidates,
                    title_match_targets,
                    "title",
                    studio_name,
                )
                LOG.info(
                    "Scene id=%s provider=GayAdultEmpire URL candidates=%d result=%s",
                    scene["id"],
                    len(candidates),
                    status,
                )
                if not selected:
                    continue
                url_fields_updated = False
                if selected.get("image"):
                    try:
                        update["cover_image"] = (
                            image_data_url(selected["image"])
                            if self.apply
                            else "<scraper supplied image>"
                        )
                    except AutomationError as error:
                        LOG.error(
                            "Scene id=%s GayAdultEmpire URL cover image skipped: %s",
                            scene["id"],
                            error,
                        )
                    else:
                        missing_cover = False
                        url_fields_updated = True
                        LOG.info(
                            "Scene id=%s using cover image from GayAdultEmpire URL",
                            scene["id"],
                        )
                tag_ids_before = update.get("tag_ids")
                scraped_scene_tags.update(
                    self.resolve_scraped_tags(
                        selected.get("tags") or [],
                        f"Scene id={scene['id']}",
                    )
                )
                self.merge_scraped_tag_ids(scene, scraped_scene_tags, update)
                if update.get("tag_ids") != tag_ids_before:
                    url_fields_updated = True
                for field in ("director", "date", "production_date"):
                    current = scene.get(field) if field not in update else update.get(field)
                    if is_blank(current) and not is_blank(selected.get(field)):
                        update[field] = selected[field]
                        url_fields_updated = True
                scraped_performers = selected.get("performers") or []
                performer_names = [
                    str(performer.get("name") or "").strip()
                    for performer in scraped_performers
                    if isinstance(performer, dict) and performer.get("name")
                ]
                LOG.info(
                    "Scene id=%s provider=GayAdultEmpire URL performers=%d "
                    "names=%r",
                    scene["id"],
                    len(scraped_performers),
                    performer_names,
                )
                if scraped_performers:
                    gae_url_cast_available = True
                    existing_performer_ids = [
                        str(performer["id"])
                        for performer in scene.get("performers") or []
                        if performer.get("id")
                    ]
                    performer_ids = self.resolve_scene_performers(
                        scene,
                        scraped_performers,
                        {},
                        performers,
                    )
                    if performer_ids:
                        performers_resolved = True
                    if performer_ids != existing_performer_ids:
                        update["performer_ids"] = performer_ids
                        url_fields_updated = True
                if url_fields_updated:
                    found_provider = True
                    provider = "GayAdultEmpire URL"
                scene_fields_missing = any(
                    is_blank(update.get(field) if field in update else scene.get(field))
                    for field in ("director", "date", "production_date")
                )
                if performers_resolved and not scene_fields_missing:
                    break
        if tmdb_cast_candidate and not gae_url_cast_available:
            try:
                cast_names = self.tmdb_scene_performers(tmdb_cast_candidate)
            except AutomationError as error:
                LOG.error("Scene id=%s TMDB credits failed: %s", scene["id"], error)
                cast_names = []
            if cast_names:
                LOG.info(
                    "Scene id=%s provider=TMDB credits performers=%d names=%r",
                    scene["id"],
                    len(cast_names),
                    [str(performer.get("name") or "").strip() for performer in cast_names],
                )
                update["performer_ids"] = self.resolve_tmdb_scene_performers(
                    scene, cast_names, performers
                )
                performers_resolved = True
            elif not performers_resolved:
                performers_resolved = True
        if not found_provider:
            filenames = [
                PurePosixPath(str((file or {}).get("path") or "")).name
                for file in scene.get("files") or []
                if (file or {}).get("path")
            ]
            filename = ", ".join(filenames) or "<unknown>"
            LOG.warning(
                "Scene id=%s filename=%s no exact match from configured Scene providers",
                scene["id"],
                filename,
            )
            return merge_unique(scene.get("urls"), group_urls), None
        merged_urls = merge_unique(scene.get("urls"), urls)
        if merged_urls != (scene.get("urls") or []):
            update["urls"] = merged_urls
        if len(update) == 1:
            LOG.info("Scene id=%s exact matches returned no missing fields", scene["id"])
            return merge_unique(merged_urls, group_urls), None
        self.update_scene(update, f"scrape via {provider}")
        for key in (
            "title",
            "code",
            "details",
            "director",
            "date",
            "production_date",
            "urls",
        ):
            if key in update:
                scene[key] = update[key]
        self.attach_scraped_tags(scene, scraped_scene_tags)
        cover_image = update.get("cover_image")
        return (
            merge_unique(merged_urls, group_urls),
            str(cover_image) if cover_image else None,
        )

    def scrape_group(
        self,
        group: dict[str, Any],
        query_name: str,
        discovered_urls: list[str] | None = None,
        scene_cover_image: str | None = None,
    ) -> None:
        main_title, _subtitle = split_title_components(query_name)
        missing_name = is_blank(group.get("name"))
        missing_duration = is_blank(group.get("duration"))
        missing_front_image = not group.get("front_image_path")
        missing_back_image = not group.get("back_image_path")
        known_urls = merge_unique(group.get("urls"), discovered_urls)
        urls_changed = known_urls != (group.get("urls") or [])
        if (
            not missing_name
            and not missing_duration
            and not missing_front_image
            and not missing_back_image
            and not urls_changed
            and not scene_cover_image
            and not known_urls
        ):
            return
        update: dict[str, Any] = {"id": str(group["id"])}
        if urls_changed:
            update["urls"] = known_urls
        if scene_cover_image:
            update["front_image"] = scene_cover_image
            missing_front_image = False
        urls: list[str] = []
        found_provider = False
        last_provider = ""
        scraped_group_tags: dict[str, dict[str, str]] = {}
        tpdb_urls = group_urls_for_provider(known_urls, "TPDB")
        if tpdb_urls and not getattr(self, "tpdb_group_scraper", ""):
            LOG.warning(
                "Group id=%s has a TPDB /movies/ URL but no TPDB Group scraper is "
                "configured in Stash; add that integration and retry",
                group["id"],
            )
        for provider in self.group_providers():
            provider_urls = group_urls_for_provider(known_urls, provider)
            if not provider_urls:
                LOG.warning(
                    "Group id=%s provider=%s skipped: no known provider URL; "
                    "add its URL to the Group in Stash and retry",
                    group["id"],
                    provider,
                )
                continue
            for url in provider_urls:
                try:
                    candidates = self.scrape_group_url_candidates(url)
                except AutomationError as error:
                    LOG.error("Group id=%s provider=%s failed: %s", group["id"], provider, error)
                    continue
                selected, status = select_title_match(candidates, main_title, "name")
                LOG.info(
                    "Group id=%s provider=%s candidates=%d result=%s",
                    group["id"],
                    provider,
                    len(candidates),
                    status,
                )
                if not selected:
                    continue
                found_provider = True
                last_provider = provider
                scraped_group_tags.update(
                    self.resolve_scraped_tags(
                        selected.get("tags") or [],
                        f"Group id={group['id']}",
                    )
                )
                self.merge_scraped_tag_ids(group, scraped_group_tags, update)
                for field in (
                    "name",
                    "aliases",
                    "date",
                    "director",
                    "synopsis",
                ):
                    current = group.get(field) if field not in update else update.get(field)
                    if is_blank(current) and not is_blank(selected.get(field)):
                        update[field] = selected[field]
                if missing_name and not is_blank(selected.get("name")):
                    missing_name = False
                if missing_duration and not is_blank(selected.get("duration")):
                    duration = parse_duration_seconds(selected.get("duration"))
                    if duration is None:
                        LOG.warning(
                            "Group id=%s provider=%s returned unparseable duration=%r",
                            group["id"],
                            provider,
                            selected.get("duration"),
                        )
                    else:
                        update["duration"] = duration
                        missing_duration = False
                if missing_front_image and selected.get("front_image"):
                    update["front_image"] = (
                        image_data_url(selected["front_image"])
                        if self.apply
                        else "<scraper supplied image>"
                    )
                    missing_front_image = False
                if missing_back_image and selected.get("back_image"):
                    update["back_image"] = (
                        image_data_url(selected["back_image"])
                        if self.apply
                        else "<scraper supplied image>"
                    )
                    missing_back_image = False
                urls = merge_unique(
                    urls,
                    [
                        *(
                            selected.get("urls")
                            or ([selected.get("url")] if selected.get("url") else [])
                        ),
                        url,
                    ],
                )
                if (
                    not missing_name
                    and not missing_duration
                    and not missing_front_image
                    and not missing_back_image
                ):
                    break
            if (
                not missing_name
                and not missing_duration
                and not missing_front_image
                and not missing_back_image
            ):
                break
        if not found_provider:
            if urls_changed or scene_cover_image:
                action = "save Group URLs from matched Scene"
                if scene_cover_image and not urls_changed:
                    action = "copy Scene cover to feature Group"
                elif scene_cover_image:
                    action = "save Group URLs and Scene cover"
                self.update_group(update, action)
                group["urls"] = known_urls
                if scene_cover_image:
                    group["front_image_path"] = "pending"
            LOG.warning(
                "Group id=%s no exact match from configured Group providers with known URLs",
                group["id"],
            )
            return
        merged_urls = merge_unique(group.get("urls"), urls)
        if merged_urls != (group.get("urls") or []):
            update["urls"] = merged_urls
        if len(update) == 1:
            LOG.info("Group id=%s exact matches returned no missing fields", group["id"])
            return
        self.update_group(update, f"scrape via {last_provider}")
        for key in (
            "name",
            "aliases",
            "duration",
            "date",
            "director",
            "synopsis",
            "urls",
        ):
            if key in update:
                group[key] = update[key]
        self.attach_scraped_tags(group, scraped_group_tags)
        if "front_image" in update:
            group["front_image_path"] = "pending"
        if "back_image" in update:
            group["back_image_path"] = "pending"

    def process_scene(
        self,
        scene: dict[str, Any],
        groups: list[dict[str, Any]],
        performers: list[dict[str, Any]],
        studios: list[dict[str, Any]] | None = None,
        include_organized: bool = False,
    ) -> None:
        if not is_blank(scene.get("title")):
            LOG.info("Skipping Scene id=%s with an existing title", scene.get("id"))
            return
        if scene.get("organized") is True and not include_organized:
            LOG.info("Skipping organized Scene id=%s", scene.get("id"))
            return
        category = scene_category(scene)
        if not category:
            return
        query_name = scene_query_name(scene)
        if not query_name:
            LOG.warning("Scene id=%s has no title or filename to search", scene["id"])
            return
        LOG.info(
            "Scene id=%s category=%s",
            scene["id"],
            category,
        )
        self.ensure_scene_tag(scene, category)
        group: dict[str, Any] | None = None
        if category == "feature":
            group = self.find_or_create_group(scene, groups, query_name)
        self.assign_filename_studio(scene, group, studios if studios is not None else [])
        discover_group_urls = bool(
            group
            and (
                is_blank(group.get("name"))
                or is_blank(group.get("duration"))
                or not group.get("front_image_path")
                or not group.get("back_image_path")
            )
        )
        discovered_urls, scene_cover_image = self.scrape_scene(
            scene,
            query_name,
            performers,
            discover_group_urls=discover_group_urls,
        )
        if group:
            self.scrape_group(
                group,
                str(group.get("name") or query_name),
                discovered_urls,
                scene_cover_image=scene_cover_image,
            )

    def run(
        self,
        filename: str = "",
        limit: int = 0,
        force_performers: bool = False,
        missing_title_only: bool = False,
    ) -> None:
        self.load_tags()
        scenes = self.client.scenes()
        groups = self.client.groups()
        studios = self.client.studios()
        performers = self.client.performers()
        if filename:
            candidates = [
                scene
                for scene in scenes
                if any(
                    path_category(path) == "feature"
                    and PurePosixPath(path).stem == filename
                    for file in scene.get("files") or []
                    if (path := str((file or {}).get("path") or ""))
                )
            ]
            if not candidates:
                raise AutomationError(
                    f"No feature Scene matched filename {filename!r}. "
                    "Specify the Stash-visible filename without its extension; "
                    "scan the feature library first if needed."
                )
            if len(candidates) > 1:
                matching_paths = [
                    str((file or {}).get("path") or "")
                    for scene in candidates
                    for file in scene.get("files") or []
                    if PurePosixPath(str((file or {}).get("path") or "")).stem == filename
                    and path_category(str((file or {}).get("path") or "")) == "feature"
                ]
                raise AutomationError(
                    f"Filename {filename!r} matches multiple feature Scenes: "
                    + ", ".join(matching_paths)
                )
        else:
            candidates = [scene for scene in scenes if scene_category(scene) == "feature"]
        titled_count = sum(not is_blank(scene.get("title")) for scene in candidates)
        if titled_count:
            LOG.info("Skipping %d Scene(s) with an existing title", titled_count)
        organized_count = sum(
            scene.get("organized") is True and is_blank(scene.get("title"))
            for scene in candidates
        )
        if organized_count and not missing_title_only:
            LOG.info("Skipping %d organized Scene(s)", organized_count)
        scenes = [
            scene
            for scene in candidates
            if is_blank(scene.get("title"))
            and (missing_title_only or scene.get("organized") is not True)
        ]
        if limit:
            scenes = scenes[:limit]
        LOG.info("Processing %d Scene(s) mode=%s", len(scenes), "apply" if self.apply else "dry-run")
        performer_ids: set[str] = set()
        for scene in scenes:
            try:
                performer_ids.update(
                    str(performer["id"])
                    for performer in scene.get("performers") or []
                    if performer.get("id")
                )
                if missing_title_only:
                    self.process_scene(
                        scene,
                        groups,
                        performers,
                        studios,
                        include_organized=True,
                    )
                else:
                    self.process_scene(scene, groups, performers, studios)
                performer_ids.update(
                    str(performer["id"])
                    for performer in scene.get("performers") or []
                    if performer.get("id")
                )
            except AutomationError as error:
                LOG.error("Scene id=%s failed: %s", scene.get("id"), error)
        performers_by_id = {
            str(performer.get("id")): performer for performer in performers
        }
        if filename:
            selected_performers = [
                performers_by_id[performer_id]
                for performer_id in performer_ids
                if performer_id in performers_by_id
            ]
        else:
            selected_performers = list(performers_by_id.values())
        with PerformerScrapeState(read_only=not self.apply) as scrape_state:
            eligible_performers = [
                performer
                for performer in selected_performers
                if scrape_state.should_process(performer, force=force_performers)
            ]
            eligible_performers.sort(key=scrape_state.last_attempted_at)
            skipped_recent = len(selected_performers) - len(eligible_performers)
            if limit:
                eligible_performers = eligible_performers[:limit]
            LOG.info(
                "Processing %d Performer(s); skipped_recent=%d mode=%s",
                len(eligible_performers),
                skipped_recent,
                "apply" if self.apply else "dry-run",
            )
            for performer in eligible_performers:
                try:
                    had_error = self.process_performer(performer)
                except AutomationError as error:
                    had_error = True
                    LOG.error("Performer id=%s failed: %s", performer.get("id"), error)
                if self.apply:
                    state = scrape_state.record(
                        performer,
                        had_error=had_error,
                        waybig_headshot_status=self._waybig_headshot_status,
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

    def submit_stashbox_draft(self, entity: str, stash_id: str) -> None:
        if entity == "scene":
            query = """
            query MetadataAutomationSceneForDraft($id: ID!) {
              findScene(id: $id) { id title stash_ids { endpoint stash_id } }
            }
            """
            mutation = """
            mutation MetadataAutomationSubmitSceneDraft($input: StashBoxDraftSubmissionInput!) {
              submitStashBoxSceneDraft(input: $input)
            }
            """
            result_name = "findScene"
        else:
            query = """
            query MetadataAutomationPerformerForDraft($id: ID!) {
              findPerformer(id: $id) { id name stash_ids { endpoint stash_id } }
            }
            """
            mutation = """
            mutation MetadataAutomationSubmitPerformerDraft($input: StashBoxDraftSubmissionInput!) {
              submitStashBoxPerformerDraft(input: $input)
            }
            """
            result_name = "findPerformer"
        entity_data = self.client.graphql(query, {"id": stash_id}).get(result_name)
        if not entity_data:
            raise AutomationError(f"Stash {entity} {stash_id} was not found")
        if stash_id_for(entity_data, STASHDB_DOMAIN):
            raise AutomationError(f"Stash {entity} already has a StashDB ID")
        result = self.client.graphql(
            mutation,
            {
                "input": {
                    "id": stash_id,
                    "stash_box_endpoint": self.stashdb_endpoint,
                }
            },
        )
        operation = (
            "submitStashBoxSceneDraft"
            if entity == "scene"
            else "submitStashBoxPerformerDraft"
        )
        if not result.get(operation):
            raise AutomationError(f"Stash did not submit the {entity} draft")
        LOG.info("Submitted StashDB draft for %s id=%s", entity, stash_id)

    def prepare_tmdb_group_packet(self, group_id: str, output: Path) -> None:
        query = """
        query MetadataAutomationTmdbPacket($id: ID!) {
          findGroup(id: $id) {
            id name aliases date director synopsis urls
            studio { name urls }
            scenes { id title urls files { path } }
          }
        }
        """
        group = self.client.graphql(query, {"id": group_id}).get("findGroup")
        if not group:
            raise AutomationError(f"Stash Group {group_id} was not found")
        if any("themoviedb.org/movie/" in str(url).casefold() for url in group.get("urls") or []):
            raise AutomationError(f"Group {group_id} already has a TMDB movie URL")
        packet = {
            "submission_site": "TMDB",
            "submission_url": "https://www.themoviedb.org/movie/new",
            "group": {
                key: group.get(key)
                for key in ("name", "aliases", "date", "director", "synopsis", "urls")
            },
            "studio": group.get("studio"),
            "scenes": [
                {
                    "title": scene.get("title"),
                    "urls": scene.get("urls"),
                    "files": [file.get("path") for file in scene.get("files") or []],
                }
                for scene in group.get("scenes") or []
            ],
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        LOG.info("Prepared manual TMDB submission packet at %s", output)


def add_scanning(client: StashClient) -> None:
    job_id = client.graphql(
        "mutation MetadataAutomationScan($input: ScanMetadataInput!) { metadataScan(input: $input) }",
        {"input": {"paths": [FEATURES_PATH]}},
    ).get("metadataScan")
    if not job_id:
        raise AutomationError("Stash did not start a metadata scan")
    LOG.info("Started Stash metadata scan job=%s", job_id)
    deadline = time.monotonic() + 7200
    while time.monotonic() < deadline:
        job = client.graphql(
            "query MetadataAutomationScanJob($input: FindJobInput!) { "
            "findJob(input: $input) { id status error } }",
            {"input": {"id": str(job_id)}},
        ).get("findJob")
        if not job:
            raise AutomationError(f"Stash scan job {job_id} disappeared")
        status = str(job.get("status") or "").upper()
        if status == "FINISHED":
            LOG.info("Stash metadata scan completed job=%s", job_id)
            return
        if status in ("FAILED", "CANCELLED"):
            raise AutomationError(
                f"Stash metadata scan {status.lower()}: {job.get('error') or job_id}"
            )
        time.sleep(2)
    raise AutomationError(f"Timed out waiting for Stash metadata scan job {job_id}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--file",
        dest="filename",
        metavar="FILENAME",
        help="Process one feature by its Stash-visible filename without extension",
    )
    parser.add_argument("--apply", action="store_true", help="Apply updates; default is dry-run")
    parser.add_argument("--scan-first", action="store_true", help="Scan target paths before processing")
    parser.add_argument("--limit", type=int, default=0, help="Limit Scenes and linked Performers")
    parser.add_argument(
        "--missing-title-only",
        action="store_true",
        help="Process only feature Scenes with a blank title, regardless of Organized status",
    )
    parser.add_argument(
        "--force-performers",
        action="store_true",
        help="Ignore Performer scrape-state retry dates and process all Performers",
    )
    parser.add_argument("--check-config", action="store_true", help="Check configured providers and exit")
    parser.add_argument("--submit-stashdb-scene-draft", metavar="SCENE_ID")
    parser.add_argument("--submit-stashdb-performer-draft", metavar="PERFORMER_ID")
    parser.add_argument("--confirm-submit", action="store_true", help="Required for StashDB draft submission")
    parser.add_argument("--prepare-tmdb-group", metavar="GROUP_ID")
    parser.add_argument("--output", type=Path, help="Output path for a TMDB submission packet")
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit must be zero or a positive integer")
    if args.filename and ("/" in args.filename or "\\" in args.filename):
        parser.error("specify only the filename, without its path or extension")
    actions = sum(
        bool(value)
        for value in (
            args.check_config,
            args.submit_stashdb_scene_draft,
            args.submit_stashdb_performer_draft,
            args.prepare_tmdb_group,
        )
    )
    if actions > 1:
        parser.error("Choose only one of --check-config or the submission actions")
    if args.confirm_submit and not (
        args.submit_stashdb_scene_draft or args.submit_stashdb_performer_draft
    ):
        parser.error("--confirm-submit requires a StashDB draft submission option")
    if (args.submit_stashdb_scene_draft or args.submit_stashdb_performer_draft) and not args.confirm_submit:
        parser.error("StashDB draft submission requires --confirm-submit")
    if args.output and not args.prepare_tmdb_group:
        parser.error("--output is only valid with --prepare-tmdb-group")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    load_dotenv()
    configure_logging(ROOT / "logs")
    base_url = os.environ.get("STASH_URL", "").strip()
    api_key = os.environ.get("STASH_API_KEY", "").strip()
    if not base_url or not api_key:
        LOG.error("Set STASH_URL and STASH_API_KEY in the local .env file")
        return 2
    try:
        client = StashClient(base_url, api_key)
        automation = MetadataAutomation(client, apply=args.apply)
        if args.check_config:
            counts: dict[str, int] = {}
            for label, query, result_name in (
                ("Scenes", SCENES_QUERY, "findScenes"),
                ("Groups", GROUPS_QUERY, "findGroups"),
                ("Performers", PERFORMERS_QUERY, "findPerformers"),
                ("Tags", TAGS_QUERY, "findTags"),
            ):
                data = client.graphql(query, {"filter": {"page": 1, "per_page": 1}})
                counts[label] = int((data.get(result_name) or {}).get("count") or 0)
            LOG.info(
                "Required providers are configured; Stash API queries succeeded "
                "(Scenes=%d Groups=%d Performers=%d Tags=%d)",
                counts["Scenes"],
                counts["Groups"],
                counts["Performers"],
                counts["Tags"],
            )
            return 0
        if args.submit_stashdb_scene_draft:
            automation.submit_stashbox_draft("scene", args.submit_stashdb_scene_draft)
            return 0
        if args.submit_stashdb_performer_draft:
            automation.submit_stashbox_draft("performer", args.submit_stashdb_performer_draft)
            return 0
        if args.prepare_tmdb_group:
            output = args.output or (
                ROOT / "output" / f"tmdb-group-{args.prepare_tmdb_group}.json"
            )
            automation.prepare_tmdb_group_packet(args.prepare_tmdb_group, output)
            return 0
        if args.scan_first:
            add_scanning(client)
        automation.run(
            args.filename or "",
            args.limit,
            force_performers=args.force_performers,
            missing_title_only=args.missing_title_only,
        )
    except (AutomationError, ConfigurationError) as error:
        LOG.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
