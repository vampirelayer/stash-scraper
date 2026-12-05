"""Shared Stash API, logging, and metadata helpers."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
STASHDB_DOMAIN = "stashdb.org"
TPDB_DOMAINS = ("theporndb.net", "theporndb.com")
MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_MIN_BYTES = 512
LOG = logging.getLogger("stash_metadata_automation")

SCENES_QUERY = """
query MetadataAutomationScenes($filter: FindFilterType!) {
  findScenes(filter: $filter) {
    count
    scenes {
      id title code details director urls date organized
      files { path }
      paths { screenshot }
      studio { id name }
      groups {
        group {
          id name aliases date urls synopsis front_image_path studio { id name }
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
      id name aliases date director synopsis urls front_image_path studio { id name }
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

PERFORMER_BY_ID_QUERY = """
query MetadataAutomationPerformerById($id: ID!) {
  findPerformer(id: $id) {
    id name disambiguation gender birthdate ethnicity country eye_color hair_color
    height_cm measurements fake_tits penis_length circumcised career_start career_end
    tattoos piercings alias_list urls image_path details death_date weight
    stash_ids { endpoint stash_id }
  }
}
"""

TAGS_QUERY = """
query MetadataAutomationTags($filter: FindFilterType!) {
  findTags(filter: $filter) {
    count
    tags { id name aliases }
  }
}
"""


class AutomationError(RuntimeError):
    pass


class ConfigurationError(AutomationError):
    pass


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


def configure_logging() -> None:
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    file_handler = logging.FileHandler(
        log_dir / "metadata_automation.log", encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    LOG.setLevel(logging.INFO)
    LOG.addHandler(file_handler)
    LOG.addHandler(stream_handler)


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


def stash_id_for(performer: dict[str, Any], domain: str) -> str:
    for entry in performer.get("stash_ids") or []:
        endpoint = str((entry or {}).get("endpoint") or "").casefold()
        if domain in endpoint:
            return str((entry or {}).get("stash_id") or "")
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
            content_type = (
                response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            )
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


class StashClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 45) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/graphql",
            data=payload,
            headers={"Content-Type": "application/json", "ApiKey": self.api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise AutomationError(f"Stash GraphQL HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            raise AutomationError(f"Stash GraphQL request failed: {error}") from None
        if body.get("errors"):
            messages = "; ".join(
                str(item.get("message", "GraphQL error")) for item in body["errors"]
            )
            raise AutomationError(f"Stash GraphQL error: {messages}")
        data = body.get("data")
        if not isinstance(data, dict):
            raise AutomationError("Stash GraphQL response has no data")
        return data

    def paged(
        self,
        query: str,
        result_name: str,
        list_name: str,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            filters: dict[str, Any] = {"page": page, "per_page": 100}
            if search:
                filters["q"] = search
            data = self.graphql(
                query,
                {"filter": filters},
            )
            result = data.get(result_name) or {}
            batch = result.get(list_name) or []
            if not batch:
                return items
            items.extend(batch)
            if len(items) >= int(result.get("count") or 0):
                return items
            page += 1

    def scenes(self) -> list[dict[str, Any]]:
        return self.paged(SCENES_QUERY, "findScenes", "scenes")

    def groups(self) -> list[dict[str, Any]]:
        return self.paged(GROUPS_QUERY, "findGroups", "groups")

    def studios(self) -> list[dict[str, Any]]:
        return self.paged(STUDIOS_QUERY, "findStudios", "studios")

    def performers(self, search: str | None = None) -> list[dict[str, Any]]:
        return self.paged(
            PERFORMERS_QUERY, "findPerformers", "performers", search=search
        )

    def performer_by_id(self, performer_id: str) -> dict[str, Any] | None:
        return self.graphql(
            PERFORMER_BY_ID_QUERY, {"id": performer_id}
        ).get("findPerformer")

    def tags(self) -> list[dict[str, Any]]:
        return self.paged(TAGS_QUERY, "findTags", "tags")

    def performer_has_valid_image(self, performer: dict[str, Any]) -> bool:
        image_path = str(performer.get("image_path") or "")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(image_path).query)
        if not image_path or "true" in [value.casefold() for value in query.get("default", [])]:
            return False
        url = (
            f"{self.base_url}/performer/{urllib.parse.quote(str(performer['id']), safe='')}"
            f"/image?metadata_automation={int(time.time())}"
        )
        request = urllib.request.Request(url, headers={"ApiKey": self.api_key})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                content_length = response.headers.get("Content-Length")
                if response.status != 200 or not content_type.startswith("image/"):
                    return False
                if content_length and int(content_length) < 10 * 1024:
                    return False
                image = response.read(10 * 1024 + 1)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            raise AutomationError(f"Performer image probe HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError) as error:
            raise AutomationError(f"Performer image probe failed: {error}") from None
        return len(image) > 10 * 1024 and image.startswith(
            (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"RIFF")
        )
