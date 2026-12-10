import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from metadata_common import StashClient
from scrape_feature_metadata import (
    AutomationError,
    ConfigurationError,
    GROUPS_QUERY,
    GROUP_URL_SCRAPE_QUERY,
    MetadataAutomation,
    SCENES_QUERY,
    SCENE_SCRAPE_QUERY,
    SCENE_URL_SCRAPE_QUERY,
    build_performer_update,
    group_urls_for_provider,
    group_urls_from_scene_result,
    load_title_equivalences,
    merge_stash_ids,
    merge_unique,
    normalize_name,
    parse_args,
    parse_duration_seconds,
    parse_height_cm,
    parse_scene_filename,
    path_category,
    scene_query_name,
    select_scene_title_match,
    select_exact_match,
    select_title_match,
    stash_id_for,
    tmdb_scene_candidate,
    title_match_key,
    title_search_query,
)


class MetadataAutomationTests(unittest.TestCase):
    def test_scraped_tag_alias_uses_existing_tag_instead_of_creating_duplicate(self):
        graphql_calls = []
        client = StashClient("http://stash.test", "test-key")

        def graphql(query, variables):
            graphql_calls.append((query, variables))
            return {
                "findTags": {
                    "count": 1,
                    "tags": [
                        {
                            "id": "tag-no-condom",
                            "name": "No Condom",
                            "aliases": ["Bareback"],
                        }
                    ],
                }
            }

        client.graphql = graphql
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = client
        automation.apply = True

        automation.load_tags()

        self.assertIn("tags { id name aliases }", graphql_calls[0][0])
        self.assertEqual(automation.ensure_tag("Bareback"), "tag-no-condom")
        self.assertEqual(len(graphql_calls), 1)

    def test_exact_matching_rejects_missing_and_ambiguous_names(self):
        candidate = {"title": "Feature Name"}
        self.assertEqual(
            select_exact_match([candidate], "Feature Name", "title"),
            (candidate, "exact"),
        )
        self.assertEqual(
            select_exact_match([candidate], "Other Name", "title"),
            (None, "no_exact_match"),
        )
        self.assertEqual(
            select_exact_match([candidate, dict(candidate)], "Feature Name", "title"),
            (None, "ambiguous"),
        )

    def test_matching_normalizes_case_and_punctuation(self):
        self.assertEqual(normalize_name("A.J. Irons"), normalize_name("AJ-Irons"))
        self.assertEqual(title_match_key("Break Away"), title_match_key("Breakaway"))

    def test_group_duration_parser_converts_timestamp_to_seconds(self):
        self.assertEqual(parse_duration_seconds("1:30:45"), 5445)
        self.assertEqual(parse_duration_seconds("5400"), 5400)
        self.assertIsNone(parse_duration_seconds("1:30:00:15"))

    def test_scene_title_match_accepts_leading_or_trailing_the(self):
        candidate = {"title": "Ryker Files, The"}

        self.assertEqual(
            select_title_match([candidate], "The Ryker Files", "title"),
            (candidate, "normalized_title"),
        )
        self.assertEqual(
            select_title_match(
                [{"title": "Ryker Files, The"}, {"title": "Ryker Files, The"}],
                "The Ryker Files",
                "title",
            ),
            (None, "ambiguous"),
        )
        self.assertEqual(
            select_title_match([candidate], "The Ryker Files Again", "title"),
            (None, "no_exact_match"),
        )

    def test_scene_title_match_removes_one_trailing_one_before_matching(self):
        candidate = {"title": "Buckleroos"}

        self.assertEqual(
            title_search_query("Buckleroos 1"),
            "Buckleroos",
        )
        self.assertEqual(title_search_query("Action! Part 1"), "Action!")
        self.assertEqual(
            select_title_match([candidate], "Buckleroos 1", "title"),
            (candidate, "normalized_title"),
        )
        self.assertEqual(
            select_title_match(
                [{"title": "Action! Part 1"}], "Action! 1", "title"
            )[0]["title"],
            "Action! Part 1",
        )
        self.assertEqual(
            select_title_match(
                [{"title": "Action! 1"}], "Action! Part 1", "title"
            )[0]["title"],
            "Action! 1",
        )
        self.assertEqual(
            select_title_match(
                [{"title": "Buckleroos"}, {"title": "Buckleroos"}],
                "Buckleroos 1",
                "title",
            ),
            (None, "ambiguous"),
        )
        self.assertEqual(title_search_query("Movie 11"), "Movie 1")

    def test_scene_title_match_accepts_numbered_part_variants(self):
        candidate = {"title": "Auto Erotic Part 2"}

        self.assertEqual(
            title_search_query("Auto Erotic Part 2"),
            "Auto Erotic 2",
        )
        self.assertEqual(
            select_title_match([candidate], "Auto Erotic 2", "title"),
            (candidate, "normalized_title"),
        )
        self.assertEqual(
            select_title_match(
                [{"title": "Auto Erotic Part 3"}],
                "Auto Erotic 2",
                "title",
            ),
            (None, "no_exact_match"),
        )

    def test_scene_title_match_normalizes_roman_numerals(self):
        candidate = {"title": "Spokes II"}

        self.assertEqual(
            title_match_key("Young and Hung 2"),
            title_match_key("Young & Hung 2"),
        )
        self.assertEqual(
            title_match_key("Spokes II"),
            title_match_key("Spokes 2"),
        )
        self.assertEqual(
            select_title_match([candidate], "Spokes 2", "title"),
            (candidate, "normalized_title"),
        )
        self.assertEqual(
            title_match_key("Chapter XIV"),
            title_match_key("Chapter 14"),
        )
        self.assertEqual(
            title_match_key("Movie I"),
            title_match_key("Movie 1"),
        )
        self.assertNotEqual(
            title_match_key("Feature IIII"),
            title_match_key("Feature 4"),
        )

    def test_configured_title_equivalences_match_unique_candidates(self):
        candidate = {"title": "Vivid Man Video"}

        self.assertEqual(
            title_match_key("Jet Set Productions"),
            title_match_key("Jet Set Men"),
        )
        self.assertEqual(
            select_title_match([candidate], "Vivid Man", "title"),
            (candidate, "normalized_title"),
        )
        self.assertEqual(
            select_title_match(
                [candidate, {"title": "Vivid Man"}], "Vivid Man", "title"
            ),
            (None, "ambiguous"),
        )

    def test_gae_duplicate_scene_titles_are_disambiguated_by_studio(self):
        self.assertIn("studio { name }", SCENE_SCRAPE_QUERY)
        matching_candidate = {
            "title": "Tough Competition",
            "studio": {"name": "Bijou Classics"},
        }
        candidates = [
            {"title": "Tough Competition", "studio": {"name": "Other Studio"}},
            matching_candidate,
            {"title": "Tough Competition", "studio": {"name": "Another Studio"}},
        ]

        self.assertEqual(
            select_scene_title_match(
                candidates,
                "Tough Competition",
                "title",
                "Bijou Classics",
            ),
            (matching_candidate, "studio_match"),
        )
        self.assertEqual(
            select_scene_title_match(
                candidates,
                "Tough Competition",
                "title",
                "Missing Studio",
            ),
            (None, "ambiguous"),
        )
        self.assertEqual(
            select_scene_title_match(
                [{"title": "Tough Competition", "studio": {"name": "Other Studio"}}],
                "Tough Competition",
                "title",
                "Bijou Classics",
            ),
            (None, "studio_mismatch"),
        )
        self.assertEqual(
            select_scene_title_match(
                [{"title": "Tough Competition"}],
                "Tough Competition",
                "title",
                "Bijou Classics",
            ),
            ({"title": "Tough Competition"}, "exact"),
        )

    def test_gae_duplicate_scene_titles_use_detail_url_studio_only(self):
        matching_candidate = {
            "title": "Tough Competition",
            "urls": ["https://www.gayadultempire.com/feature/2"],
        }
        candidates = [
            {
                "title": "Tough Competition",
                "urls": ["https://www.gayadultempire.com/feature/1"],
            },
            matching_candidate,
            {
                "title": "Tough Competition",
                "urls": ["https://www.gayadultempire.com/feature/3"],
            },
            {
                "title": "Marine Obsessions",
                "urls": ["https://www.gayadultempire.com/feature/unrelated"],
            },
        ]
        detail_studios = {
            "https://www.gayadultempire.com/feature/1": "Other Studio",
            "https://www.gayadultempire.com/feature/2": "Bijou Classics",
            "https://www.gayadultempire.com/feature/3": "Another Studio",
        }
        scraped_urls = []
        automation = MetadataAutomation.__new__(MetadataAutomation)

        def scrape_url(url):
            scraped_urls.append(url)
            return [
                {
                    "title": "Tough Competition",
                    "studio": {"name": detail_studios[url]},
                    "production_date": "1900",
                }
            ]

        automation.scrape_scene_url_candidates = scrape_url

        selected, status = automation.select_gae_scene_match(
            candidates,
            "Tough Competition",
            "title",
            "Bijou Classics",
            "scene-1",
        )

        self.assertIs(selected, matching_candidate)
        self.assertEqual(status, "studio_match")
        self.assertEqual(len(scraped_urls), 3)

        automation.scrape_scene_url_candidates = lambda _url: [
            {
                "title": "Tough Competition",
                "studio": {"name": "Other Studio"},
                "production_date": "1998",
            }
        ]
        selected, status = automation.select_gae_scene_match(
            [
                {
                    "title": "Tough Competition",
                    "urls": ["https://www.gayadultempire.com/feature/wrong"],
                }
            ],
            "Tough Competition",
            "title",
            "Bijou Classics",
            "scene-1",
        )
        self.assertIsNone(selected)
        self.assertEqual(status, "studio_mismatch")

    def test_gae_matches_composite_title_with_article_and_number_variants(self):
        candidate = {
            "title": "Deliverance: Code of Conduct Part 2",
            "url": (
                "https://www.gaydvdempire.com/2580232/"
                "deliverance-code-of-conduct-part-2-porn-videos.html"
            ),
        }
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.scrape_scene_url_candidates = lambda _url: [
            {
                "title": "Deliverance: Code of Conduct Part 2",
                "studio": {"name": "Falcon Studios"},
            }
        ]

        selected, status = automation.select_gae_scene_match(
            [candidate],
            "Deliverance - The Code of Conduct 2",
            "title",
            "Falcon Studios",
            "scene-1",
        )

        self.assertIs(selected, candidate)
        self.assertEqual(status, "studio_match")
        self.assertEqual(
            select_scene_title_match(
                [{"title": "Deliverance: Code of Conduct Part 2"}],
                "Deliverance - The Code of Conduct 2",
                "title",
                "Falcon Studios",
            ),
            (
                {"title": "Deliverance: Code of Conduct Part 2"},
                "normalized_title",
            ),
        )

    def test_gae_composite_title_requires_matching_main_title(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.scrape_scene_url_candidates = lambda _url: self.fail(
            "A different main title must not be URL-scraped as a match"
        )

        selected, status = automation.select_gae_scene_match(
            [
                {
                    "title": "Different Movie: Code of Conduct Part 2",
                    "url": "https://www.gaydvdempire.com/2580232/example.html",
                }
            ],
            "Deliverance - The Code of Conduct 2",
            "title",
            "Falcon Studios",
            "scene-1",
        )

        self.assertIsNone(selected)
        self.assertEqual(status, "no_exact_match")

    def test_gae_search_combines_vod_and_dvd_results_and_matches_studio_suffix(self):
        dvd_url = (
            "https://www.gaydvdempire.com/29442/"
            "swim-meat-1-high-octane-gay-porn-movies.html"
        )
        vod_url = (
            "https://www.gaydvdempire.com/3322208/"
            "swim-meat-1-high-octane-porn-videos.html"
        )
        image_url = "https://imgs4cdn.adultempire.com/movie/29442?w=190"
        dvd_html = f"""
            <a class="boxcover" href=" /29442/swim-meat-1-high-octane-gay-porn-movies.html"
               aria-label="View Swim Meat 1 (High Octane)">
              <img src="{image_url}" alt="Swim Meat 1 (High Octane) Boxcover" />
            </a>
        """
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = "https://www.gaydvdempire.com/dvd/search?q=Swim%20Meat"
        response.read.return_value = dvd_html.encode("utf-8")
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.scrape_candidates = lambda *_args, **_kwargs: [
            {
                "title": "Swim Meat 1 (High Octane)",
                "urls": [vod_url],
            }
        ]

        with patch(
            "scrape_feature_metadata.urllib.request.urlopen",
            return_value=response,
        ) as urlopen:
            candidates = automation.gayadultempire_scene_candidates(
                "Swim Meat",
                {"scraper_id": "gae-scene"},
                "scene-1",
                "High Octane Productions",
                "Swim Meat 1",
            )

        self.assertIn("/dvd/search?q=Swim+Meat", urlopen.call_args.args[0].full_url)
        self.assertEqual(urlopen.call_args.args[0].get_header("Cookie"), "ageConfirmed=true")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["urls"], [dvd_url, vod_url])
        automation.scrape_scene_url_candidates = lambda _url: [
            {"title": "Swim Meat 1", "studio": {"name": "High Octane"}}
        ]

        selected, status = automation.select_gae_scene_match(
            candidates,
            "Swim Meat 1",
            "title",
            "High Octane Productions",
            "scene-1",
        )

        self.assertIs(selected, candidates[0])
        self.assertEqual(status, "studio_match")
        self.assertEqual(candidates[0]["title"], "Swim Meat 1")
        self.assertEqual(candidates[0]["_gae_listing_studio"], "High Octane")

    def test_gae_search_deduplicates_cross_catalog_title_without_vod_url(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.scrape_candidates = lambda *_args, **_kwargs: [
            {"title": "Swim Meat 1 (High Octane)"}
        ]
        automation.gayadultempire_dvd_scene_candidates = lambda _query: [
            {
                "title": "Swim Meat 1 (High Octane)",
                "url": "https://www.gaydvdempire.com/29442/swim-meat-1-high-octane-gay-porn-movies.html",
            }
        ]

        candidates = automation.gayadultempire_scene_candidates(
            "Swim Meat",
            {"scraper_id": "gae-scene"},
            "scene-1",
            "High Octane Productions",
            "Swim Meat 1",
        )

        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0]["urls"],
            [
                "https://www.gaydvdempire.com/29442/"
                "swim-meat-1-high-octane-gay-porn-movies.html"
            ],
        )

    def test_gae_search_keeps_distinct_products_with_the_same_title_slug(self):
        first_url = (
            "https://www.gaydvdempire.com/1762717/"
            "open-house-gay-porn-movies.html"
        )
        matching_url = (
            "https://www.gaydvdempire.com/2526880/"
            "open-house-porn-videos.html"
        )
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.scrape_candidates = lambda *_args, **_kwargs: [
            {"title": "Open House", "url": matching_url}
        ]
        automation.gayadultempire_dvd_scene_candidates = lambda _query: [
            {"title": "Open House", "url": first_url},
            {
                "title": "Open House",
                "url": (
                    "https://www.gaydvdempire.com/1413439/"
                    "open-house-gay-porn-movies.html"
                ),
            },
        ]

        candidates = automation.gayadultempire_scene_candidates(
            "Open House",
            {"scraper_id": "gae-scene"},
            "scene-1",
            "Jocks Video",
            "Open House",
        )
        scraped_urls = []

        def scrape_url(url):
            scraped_urls.append(url)
            studio = "Colt Studio" if url == first_url else "Jocks Studios"
            return [{"title": "Open House", "studio": {"name": studio}}]

        automation.scrape_scene_url_candidates = scrape_url
        selected, status = automation.select_gae_scene_match(
            candidates,
            "Open House",
            "title",
            "Jocks Video",
            "scene-1",
        )

        self.assertEqual(len(candidates), 3)
        self.assertEqual(
            set(scraped_urls),
            {
                first_url,
                "https://www.gaydvdempire.com/1413439/"
                "open-house-gay-porn-movies.html",
                matching_url,
            },
        )
        self.assertEqual(selected["url"], matching_url)
        self.assertEqual(status, "studio_match")

    def test_gae_unique_studio_match_wins_over_unknown_same_title_candidate(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        matching_candidate = {"title": "Swim Meat 1 (High Octane)"}
        automation.scrape_scene_url_candidates = lambda _url: []

        selected, status = automation.select_gae_scene_match(
            [matching_candidate, {"title": "Swim Meat"}],
            "Swim Meat 1",
            "title",
            "High Octane Productions",
            "scene-1",
        )

        self.assertIs(selected, matching_candidate)
        self.assertEqual(status, "studio_match")
        self.assertEqual(matching_candidate["_gae_listing_studio"], "High Octane")

    def test_title_equivalence_config_merges_overlapping_rules_and_rejects_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "equivalences.json"
            config_path.write_text(
                json.dumps({"equivalences": [["Alpha", "Beta"], ["Beta", "Gamma"]]}),
                encoding="utf-8",
            )
            equivalences = load_title_equivalences(config_path)
            self.assertEqual(
                title_match_key("Alpha", equivalences),
                title_match_key("Gamma", equivalences),
            )

            config_path.write_text(
                json.dumps({"equivalences": [["Only One"]]}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigurationError):
                load_title_equivalences(config_path)

    def test_urls_merge_without_duplicates_and_preserve_existing_order(self):
        self.assertEqual(
            merge_unique(
                ["https://example.test/a/", "https://example.test/b"],
                ["https://example.test/a", "https://example.test/c"],
            ),
            [
                "https://example.test/a/",
                "https://example.test/b",
                "https://example.test/c",
            ],
        )

    def test_stash_ids_add_missing_provider_without_replacing_existing(self):
        existing = [
            {"endpoint": "https://theporndb.net/graphql", "stash_id": "tpdb-id"}
        ]
        self.assertEqual(
            merge_stash_ids(existing, "https://stashdb.org/graphql", "stashdb-id"),
            [
                {"endpoint": "https://theporndb.net/graphql", "stash_id": "tpdb-id"},
                {"endpoint": "https://stashdb.org/graphql", "stash_id": "stashdb-id"},
            ],
        )
        self.assertEqual(
            merge_stash_ids(
                [{"endpoint": "https://stashdb.org/graphql", "stash_id": "existing"}],
                "https://stashdb.org/graphql",
                "new",
            ),
            [{"endpoint": "https://stashdb.org/graphql", "stash_id": "existing"}],
        )

    def test_performer_stashdb_id_lookup_uses_the_configured_endpoint(self):
        performer = {
            "stash_ids": [
                {"endpoint": "https://theporndb.net/graphql", "stash_id": "tpdb"},
                {"endpoint": "https://stashdb.org/graphql", "stash_id": "stashdb"},
            ]
        }
        self.assertEqual(stash_id_for(performer, "stashdb.org"), "stashdb")
        self.assertEqual(stash_id_for(performer, "missing.example"), "")

    def test_performer_update_only_fills_blank_fields_and_never_sets_organized(self):
        current = {
            "id": "17",
            "name": "Performer",
            "birthdate": "1980-01-01",
            "details": "",
            "urls": ["https://example.test/existing"],
            "alias_list": ["Existing Alias"],
            "stash_ids": [],
            "image_path": "",
        }
        scraped = {
            "birthdate": "1990-01-01",
            "details": "New profile",
            "urls": ["https://example.test/new"],
            "aliases": "Existing Alias, New Alias",
            "stored_id": "remote-17",
            "image": "",
        }
        update = build_performer_update(
            current,
            scraped,
            source_endpoint="https://stashdb.org/graphql",
        )
        self.assertNotIn("birthdate", update)
        self.assertNotIn("organized", update)
        self.assertEqual(update["details"], "New profile")
        self.assertEqual(
            update["urls"],
            ["https://example.test/existing", "https://example.test/new"],
        )
        self.assertEqual(update["alias_list"], ["Existing Alias", "New Alias"])
        self.assertEqual(update["stash_ids"][-1]["stash_id"], "remote-17")

    def test_performer_update_uses_remote_site_id_for_stash_box_ids(self):
        update = build_performer_update(
            {"id": "17", "name": "Performer", "stash_ids": []},
            {"name": "Performer", "remote_site_id": "stashbox-uuid"},
            source_endpoint="https://stashdb.org/graphql",
        )

        self.assertEqual(
            update["stash_ids"],
            [{"endpoint": "https://stashdb.org/graphql", "stash_id": "stashbox-uuid"}],
        )

    def test_performer_update_maps_country_and_gevi_penis_length(self):
        update = build_performer_update(
            {
                "id": "17",
                "name": "Performer",
                "country": "",
                "penis_length": None,
                "tattoos": "",
                "stash_ids": [],
            },
            {"country": "UA", "penis_length": "22", "tattoos": "None"},
            source_endpoint=None,
        )

        self.assertEqual(update["country"], "UA")
        self.assertEqual(update["penis_length"], 22.0)
        self.assertNotIn("tattoos", update)

    def test_performer_update_builder_leaves_image_download_to_apply_path(self):
        update = build_performer_update(
            {"id": "17", "name": "Performer", "urls": [], "alias_list": [], "stash_ids": []},
            {"name": "Performer", "image": "https://example.test/performer.jpg"},
            source_endpoint=None,
        )

        self.assertNotIn("image", update)

    def test_media_paths_are_classified_by_root_not_prefix_collision(self):
        self.assertEqual(path_category("/data/features/title/file.mp4"), "feature")
        self.assertIsNone(path_category("/data/scenes/file.mp4"))
        self.assertIsNone(path_category("/data/features-old/file.mp4"))

    def test_scene_query_uses_filename_when_title_is_blank(self):
        scene = {
            "title": "",
            "files": [{"path": "/data/features/Some Feature.mp4"}],
        }
        self.assertEqual(scene_query_name(scene), "Some Feature")

    def test_no_scene_provider_match_warning_includes_filename(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        automation.tpdb_endpoint = "https://theporndb.net/graphql"
        automation.gayadultempire_scene_scraper = "gae-scene"
        automation.matching_results = lambda *_args, **_kwargs: iter(())
        scene = {
            "id": "scene-12",
            "title": "Feature Name",
            "files": [{"path": "/data/features/Feature Name.mkv"}],
            "urls": [],
            "stash_ids": [],
            "performers": [],
        }

        with self.assertLogs("stash_metadata_automation", level="WARNING") as logs:
            automation.scrape_scene(scene, "Feature Name", [])

        self.assertIn(
            "Scene id=scene-12 filename=Feature Name.mkv no exact match from configured Scene providers",
            logs.output[0],
        )

    def test_scene_search_uses_gae_without_stashdb_or_tpdb(self):
        class FakeClient:
            def __init__(self):
                self.sources = []
                self.inputs = []

            def graphql(self, _query, variables):
                source = variables["source"]
                self.sources.append(source)
                self.inputs.append(variables["input"])
                return {"scrapeSingleScene": {"title": "Exact Feature"}}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        automation.tpdb_endpoint = "https://theporndb.net/graphql"
        automation.gayadultempire_scene_scraper = "gae-scene"
        automation.tmdb_api_key = "test-key"
        automation.tmdb_scene_candidates = lambda *_args, **_kwargs: []

        matches = list(
            automation.matching_results(
                "scene",
                "Exact Feature",
                automation.scene_providers(),
                "title",
                scene_id="1425",
            )
        )

        self.assertEqual(
            automation.client.sources,
            [{"scraper_id": "gae-scene"}],
        )
        self.assertEqual(
            [input_data.get("scene_id") for input_data in automation.client.inputs],
            [None],
        )
        self.assertEqual(
            matches,
            [
                (
                    {"title": "Exact Feature"},
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ],
        )
        self.assertEqual(
            automation.scene_providers()[-1],
            ("TMDB", {"tmdb_api": True}),
        )
        self.assertEqual(
            [provider for provider, _source in automation.scene_providers()],
            ["GayAdultEmpire", "TMDB"],
        )

    def test_scene_search_uses_tmdb_after_gae(self):
        class FakeClient:
            def __init__(self):
                self.sources = []

            def graphql(self, _query, variables):
                source = variables["source"]
                self.sources.append(source)
                return {"scrapeSingleScene": None}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        automation.tpdb_endpoint = "https://theporndb.net/graphql"
        automation.gayadultempire_scene_scraper = "gae-scene"
        automation.tmdb_api_key = "test-key"
        tmdb_candidate = {"title": "Exact Feature", "urls": ["https://www.themoviedb.org/movie/123-exact-feature"]}
        searches = []
        automation.tmdb_scene_candidates = (
            lambda query, *_args, **_kwargs: searches.append(query) or [tmdb_candidate]
        )

        matches = list(
            automation.matching_results(
                "scene",
                "Exact Feature",
                automation.scene_providers(),
                "title",
            )
        )

        self.assertEqual(
            automation.client.sources,
            [{"scraper_id": "gae-scene"}],
        )
        self.assertEqual(searches, ["Exact Feature"])
        self.assertEqual(matches, [(tmdb_candidate, "TMDB", {"tmdb_api": True})])

    def test_gae_scene_search_accepts_trailing_article_title(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        candidate = {"title": "Ryker Files, The"}
        searches = []
        automation.scrape_candidates = lambda query, *_args, **_kwargs: (
            searches.append(query) or [candidate]
        )
        automation.gayadultempire_dvd_scene_candidates = lambda _query: []

        matches = list(
            automation.matching_results(
                "scene",
                "The Ryker Files 1",
                [("GayAdultEmpire", {"scraper_id": "gae-scene"})],
                "title",
            )
        )

        self.assertEqual(searches, ["The Ryker Files"])
        self.assertEqual(
            matches,
            [
                (
                    candidate,
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ],
        )

    def test_gae_scene_search_uses_title_only_and_matches_studio(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        candidate = {"title": "Action!", "studio": {"name": "Kristen Bjorn Video"}}
        candidates = [
            {"title": "Action!", "studio": {"name": "Other Studio"}},
            candidate,
        ]
        searches = []
        automation.scrape_candidates = lambda query, *_args, **_kwargs: (
            searches.append(query) or candidates
        )
        automation.gayadultempire_dvd_scene_candidates = lambda _query: []

        matches = list(
            automation.matching_results(
                "scene",
                "Action! 1",
                [("GayAdultEmpire", {"scraper_id": "gae-scene"})],
                "title",
                studio_name="Kristen Bjorn Video",
            )
        )

        self.assertEqual(searches, ["Action!"])
        self.assertEqual(
            matches,
            [
                (
                    candidate,
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ],
        )

    def test_scene_search_matches_full_title_or_main_title_but_not_subtitle(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        main_candidate = {
            "title": "Splash Shots",
            "url": "https://gae.test/splash-shots",
        }
        full_title_candidate = {
            "title": "Splash Shots: Memories of Summer",
            "url": "https://gae.test/splash-shots-memories",
        }
        subtitle_candidate = {
            "title": "Memories of Summer",
            "url": "https://gae.test/memories-of-summer",
        }
        searches = []
        query_results = {
            "Splash Shots": [full_title_candidate],
            "Memories of Summer": [subtitle_candidate, full_title_candidate],
        }
        automation.scrape_candidates = lambda query, *_args, **_kwargs: (
            searches.append(query) or query_results[query]
        )
        automation.gayadultempire_dvd_scene_candidates = lambda _query: []

        matches = list(
            automation.matching_results(
                "scene",
                "Splash Shots 1 - Memories of Summer",
                [("GayAdultEmpire", {"scraper_id": "gae-scene"})],
                "title",
            )
        )

        self.assertEqual(searches, ["Splash Shots", "Memories of Summer"])
        self.assertEqual(
            matches,
            [
                (
                    full_title_candidate,
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ],
        )

        searches.clear()
        query_results["Splash Shots"] = [main_candidate]
        query_results["Memories of Summer"] = [subtitle_candidate]
        matches = list(
            automation.matching_results(
                "scene",
                "Splash Shots 1 - Memories of Summer",
                [("GayAdultEmpire", {"scraper_id": "gae-scene"})],
                "title",
            )
        )
        self.assertEqual(searches, ["Splash Shots", "Memories of Summer"])
        self.assertEqual(matches[0][0], main_candidate)

        searches.clear()
        query_results["Splash Shots"] = []
        query_results["Memories of Summer"] = [subtitle_candidate]
        matches = list(
            automation.matching_results(
                "scene",
                "Splash Shots 1 - Memories of Summer",
                [("GayAdultEmpire", {"scraper_id": "gae-scene"})],
                "title",
            )
        )
        self.assertEqual(searches, ["Splash Shots", "Memories of Summer"])
        self.assertEqual(matches, [])

        searches.clear()
        query_results["Splash Shots"] = [full_title_candidate]
        query_results["Memories of Summer"] = [full_title_candidate]
        matches = list(
            automation.matching_results(
                "scene",
                "Splash Shots 1 - Memories of Summer",
                [("TMDB", {"tmdb_api": True})],
                "title",
            )
        )
        self.assertEqual(searches, ["Splash Shots", "Memories of Summer"])
        self.assertEqual(matches[0][0], full_title_candidate)

    def test_gae_verifies_studio_for_full_split_title_match(self):
        candidate = {
            "title": "Splash Shots: Memories of Summer",
            "urls": ["https://www.gayadultempire.com/feature/123"],
        }
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.scrape_scene_url_candidates = lambda _url: [
            {
                "title": "Splash Shots: Memories of Summer",
                "studio": {"name": "Falcon"},
            }
        ]

        selected, status = automation.select_gae_scene_match(
            [candidate],
            "Splash Shots - Memories of Summer",
            "title",
            "Falcon Studios",
            "scene-1",
            additional_targets=["Splash Shots"],
        )

        self.assertIs(selected, candidate)
        self.assertEqual(status, "studio_match")

    def test_gae_logs_candidate_titles_when_no_exact_title_match_exists(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.scrape_candidates = lambda *_args, **_kwargs: [
            {"title": "Under the Big Top: A Circus Story"},
            {"title": "Big Top"},
        ]
        automation.gayadultempire_dvd_scene_candidates = lambda _query: []

        with self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            list(
                automation.matching_results(
                    "scene",
                    "Under the Big Top",
                    [("GayAdultEmpire", {"scraper_id": "gae-scene"})],
                    "title",
                )
            )

        self.assertTrue(
            any(
                "unmatched_candidate_titles=['Under the Big Top: A Circus Story', "
                "'Big Top']" in message
                for message in logs.output
            )
        )

    def test_scene_provider_search_uses_normalized_title_before_matching(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        candidate = {"title": "Buckleroos", "urls": ["https://themoviedb.org/movie/1"]}
        searches = []
        automation.scrape_candidates = lambda query, source, entity, **kwargs: (
            searches.append((query, source, entity, kwargs.get("match_query")))
            or [candidate]
        )

        matches = list(
            automation.matching_results(
                "scene",
                "Buckleroos 1",
                [("TMDB", {"tmdb_api": True})],
                "title",
            )
        )

        self.assertEqual(
            searches,
            [("Buckleroos", {"tmdb_api": True}, "scene", "Buckleroos 1")],
        )
        self.assertEqual(
            matches,
            [(candidate, "TMDB", {"tmdb_api": True})],
        )

    def test_tmdb_uses_normalized_query_without_retry(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        candidate = {"title": "Grease Guns", "tmdb_id": "123"}
        searches = []

        def tmdb_candidates(query, studio_name="", _match_query=""):
            searches.append((query, studio_name))
            return [candidate]

        automation.tmdb_scene_candidates = tmdb_candidates
        matches = list(
            automation.matching_results(
                "scene",
                "Grease Guns 1",
                [("TMDB", {"tmdb_api": True})],
                "title",
                studio_name="Studio 2000",
            )
        )

        self.assertEqual(
            searches,
            [("Grease Guns", "Studio 2000")],
        )
        self.assertEqual(
            matches,
            [(candidate, "TMDB", {"tmdb_api": True})],
        )

    def test_gae_feature_match_merges_full_cast_with_existing_scene_performers(self):
        existing_performers = [
            {"id": "performer-1", "name": "Performer One"},
            {"id": "performer-2", "name": "Performer Two"},
        ]
        all_performers = existing_performers + [
            {"id": "performer-3", "name": "Performer Three"},
            {"id": "performer-4", "name": "Performer Four"},
        ]
        scraped_cast = [{"name": performer["name"]} for performer in all_performers]
        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        automation.scene_providers = lambda: []
        automation.resolve_scraped_tags = lambda *_args: {}
        automation.performer_update_from_scrape = lambda *_args: None
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {
                        "title": "Feature Name",
                        "image": "https://gae.test/feature.jpg",
                        "performers": scraped_cast,
                    },
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                ),
                (
                    {"title": "Feature Name", "remote_site_id": "stashdb-scene-id"},
                    "StashDB",
                    {"stash_box_endpoint": automation.stashdb_endpoint},
                ),
            ]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-1",
            "title": "",
            "urls": [],
            "stash_ids": [],
            "performers": existing_performers.copy(),
        }

        automation.scrape_scene(scene, "Feature Name", all_performers)

        self.assertEqual(
            updates[0][0]["performer_ids"],
            ["performer-1", "performer-2", "performer-3", "performer-4"],
        )
        self.assertEqual(
            [performer["id"] for performer in scene["performers"]],
            ["performer-1", "performer-2", "performer-3", "performer-4"],
        )

    def test_tmdb_direct_search_requests_adult_results_and_filters_them(self):
        response_data = {
            "results": [
                {
                    "adult": True,
                    "id": 992803,
                    "title": "Hung Bunch",
                    "release_date": "2001-01-01",
                    "overview": "Feature overview",
                    "poster_path": "/poster.jpg",
                },
                {"adult": False, "id": 1, "title": "Not Adult"},
                {"id": 2, "title": "Missing Adult Flag"},
            ]
        }
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(response_data).encode("utf-8")
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.tmdb_api_key = "test-key"

        with patch(
            "scrape_feature_metadata.urllib.request.urlopen",
            return_value=response,
        ) as urlopen:
            candidates = automation.tmdb_scene_candidates("Hung Bunch")

        request = urlopen.call_args.args[0]
        params = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(params["query"], ["Hung Bunch"])
        self.assertEqual(params["include_adult"], ["true"])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["title"], "Hung Bunch")
        self.assertEqual(candidates[0]["tmdb_id"], "992803")
        self.assertEqual(candidates[0]["date"], "2001-01-01")
        self.assertEqual(
            candidates[0]["urls"],
            ["https://www.themoviedb.org/movie/992803-hung-bunch"],
        )
        self.assertEqual(
            candidates[0]["image"],
            "https://image.tmdb.org/t/p/original/poster.jpg",
        )
        self.assertIsNone(tmdb_scene_candidate({"adult": False, "id": 9, "title": "Movie"}))

    def test_tmdb_no_candidate_log_reports_results_rejected_by_adult_filter(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(
            {"results": [{"adult": False, "id": 10, "title": "Widespread"}]}
        ).encode("utf-8")
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.tmdb_api_key = "test-key"

        with patch(
            "scrape_feature_metadata.urllib.request.urlopen",
            return_value=response,
        ), self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            candidates = automation.tmdb_scene_candidates(
                "Widespread", "Vivid Man Video"
            )

        self.assertEqual(candidates, [])
        self.assertIn("adult_results=0", logs.output[-1])
        self.assertIn("Widespread", logs.output[-1])

    def test_tmdb_direct_search_requires_matching_production_company_when_studio_is_known(self):
        def response_for(data):
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = json.dumps(data).encode("utf-8")
            return response

        search_response = response_for(
            {
                "results": [
                    {"adult": True, "id": 10, "title": "Hung Bunch"},
                    {"adult": True, "id": 11, "title": "Hung Bunch"},
                ]
            }
        )
        matching_studio_response = response_for(
            {"production_companies": [{"name": "Hot House Entertainment"}]}
        )
        other_studio_response = response_for(
            {"production_companies": [{"name": "Another Studio"}]}
        )
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.tmdb_api_key = "test-key"

        with patch(
            "scrape_feature_metadata.urllib.request.urlopen",
            side_effect=[
                search_response,
                matching_studio_response,
                other_studio_response,
            ],
        ) as urlopen:
            candidates = automation.tmdb_scene_candidates(
                "Hung Bunch", "Hot House Entertainment"
            )

        self.assertEqual([candidate["tmdb_id"] for candidate in candidates], ["10"])
        self.assertEqual(
            [urlopen.call_args_list[index].args[0].full_url.split("?")[0] for index in range(3)],
            [
                "https://api.themoviedb.org/3/search/movie",
                "https://api.themoviedb.org/3/movie/10",
                "https://api.themoviedb.org/3/movie/11",
            ],
        )

    def test_tmdb_studio_filter_accepts_configured_equivalent_company_name(self):
        def response_for(data):
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = json.dumps(data).encode("utf-8")
            return response

        with patch(
            "scrape_feature_metadata.urllib.request.urlopen",
            side_effect=[
                response_for(
                    {"results": [{"adult": True, "id": 10, "title": "Widespread"}]}
                ),
                response_for(
                    {"production_companies": [{"name": "Vivid Man"}]}
                ),
            ],
        ):
            automation = MetadataAutomation.__new__(MetadataAutomation)
            automation.tmdb_api_key = "test-key"

            candidates = automation.tmdb_scene_candidates(
                "Widespread", "Vivid Man Video"
            )

        self.assertEqual([candidate["tmdb_id"] for candidate in candidates], ["10"])

    def test_tmdb_serialized_title_still_requires_matching_production_company(self):
        def response_for(data):
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = json.dumps(data).encode("utf-8")
            return response

        with patch(
            "scrape_feature_metadata.urllib.request.urlopen",
            side_effect=[
                response_for(
                    {"results": [{"adult": True, "id": 10, "title": "Buckleroos"}]}
                ),
                response_for(
                    {"production_companies": [{"name": "Another Studio"}]}
                ),
            ],
        ) as urlopen:
            automation = MetadataAutomation.__new__(MetadataAutomation)
            automation.tmdb_api_key = "test-key"

            candidates = automation.tmdb_scene_candidates(
                "Buckleroos 1", "Buckshot Productions"
            )

        self.assertEqual(candidates, [])
        self.assertEqual(urlopen.call_count, 2)

    def test_tmdb_credits_returns_unique_cast_names(self):
        response_data = {
            "cast": [
                {"name": "Performer One"},
                {"name": "Performer One"},
                {"name": "Performer Two"},
                {"name": ""},
            ]
        }
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(response_data).encode("utf-8")
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.tmdb_api_key = "test-key"

        with patch(
            "scrape_feature_metadata.urllib.request.urlopen",
            return_value=response,
        ) as urlopen:
            cast = automation.tmdb_scene_performers({"tmdb_id": "992803"})

        self.assertEqual(
            cast,
            [{"name": "Performer One"}, {"name": "Performer Two"}],
        )
        self.assertIn("/movie/992803/credits?", urlopen.call_args.args[0].full_url)

    def test_scene_scraping_applies_exact_match_cover_despite_existing_screenshot(self):
        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {"title": "Feature Name", "image": "https://image.test/poster.jpg"},
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
            "paths": {"screenshot": "generated-screenshot.jpg"},
            "urls": [],
            "stash_ids": [],
            "performers": [],
        }

        automation.scrape_scene(scene, "Feature Name", [])

        self.assertEqual(
            updates[0][0]["cover_image"],
            "<scraper supplied image>",
        )

    def test_scraped_scene_tags_are_created_and_merged_with_existing_tags(self):
        class FakeClient:
            def __init__(self):
                self.calls = []

            def graphql(self, query, variables):
                self.calls.append((query, variables))
                return {"tagCreate": {"id": "tag-new", "name": "Scraped Genre"}}

        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = True
        automation.tags_by_name = {}
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {"title": "Feature Name", "tags": [{"name": "Scraped Genre"}]},
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
            "tags": [
                {"id": "tag-feature", "name": "feature"},
                {"id": "tag-existing", "name": "Existing"},
            ],
            "paths": {"screenshot": "generated-screenshot.jpg"},
            "urls": [],
            "stash_ids": [],
            "performers": [],
        }

        automation.scrape_scene(scene, "Feature Name", [])

        self.assertEqual(
            updates[0][0]["tag_ids"],
            ["tag-feature", "tag-existing", "tag-new"],
        )
        self.assertEqual([tag["name"] for tag in scene["tags"]], [
            "feature",
            "Existing",
            "Scraped Genre",
        ])
        self.assertEqual(len(automation.client.calls), 1)

    def test_scene_cover_download_failure_does_not_discard_other_metadata(self):
        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = True
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {
                        "title": "Feature Name",
                        "details": "Scraped details",
                        "image": "https://image.test/poster.jpg",
                    },
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
            "details": "",
            "paths": {"screenshot": "generated-screenshot.jpg"},
            "urls": [],
            "stash_ids": [],
            "performers": [],
        }

        with patch(
            "scrape_performer_metadata.image_data_url",
            side_effect=AutomationError("image unavailable"),
        ):
            with self.assertLogs("stash_metadata_automation", level="ERROR"):
                automation.scrape_scene(scene, "Feature Name", [])

        self.assertEqual(updates[0][0]["details"], "Scraped details")
        self.assertNotIn("cover_image", updates[0][0])

    def test_tmdb_cast_names_resolve_only_through_configured_performer_providers(self):
        performer_profile = {"name": "Exact Performer", "stored_id": "remote-1"}
        performer = {"id": "performer-1", "name": "Exact Performer", "stash_ids": []}
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.performer_providers = lambda: [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
            ("TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
            ("GEVI", {"scraper_id": "gevi-performer"}),
        ]
        provider_calls = []
        automation.matching_results = lambda kind, name, providers, field: (
            provider_calls.append((kind, name, providers, field))
            or iter(
                [
                    (
                        performer_profile,
                        "StashDB",
                        {"stash_box_endpoint": "https://stashdb.org/graphql"},
                    )
                ]
            )
        )
        automation.performer_update_from_scrape = lambda *_args: True
        automation.create_performer_from_scrape = (
            lambda _profile, _endpoint, performers: (
                performers.append(performer) or performer
            )
        )
        scene = {"id": "scene-1", "performers": []}
        performers = []

        linked_ids = automation.resolve_tmdb_scene_performers(
            scene,
            [{"name": "Exact Performer"}],
            performers,
        )

        self.assertEqual(linked_ids, ["performer-1"])
        self.assertEqual(scene["performers"], [performer])
        self.assertEqual(provider_calls[0][0:2], ("performer", "Exact Performer"))
        self.assertEqual(
            [provider for provider, _source in provider_calls[0][2]],
            ["StashDB", "TPDB", "GEVI"],
        )

    def test_tmdb_cast_prefers_unique_literal_name_on_normalized_collision(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.performer_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(())
        automation.performer_update_from_scrape = lambda *_args: None
        scene = {"id": "scene-do", "performers": []}
        performers = [
            {"id": "performer-do", "name": "Do"},
            {"id": "performer-d-o", "name": "D.O."},
        ]

        linked_ids = automation.resolve_tmdb_scene_performers(
            scene,
            [{"name": "D.O."}],
            performers,
        )

        self.assertEqual(linked_ids, ["performer-d-o"])
        self.assertEqual(
            [performer["id"] for performer in scene["performers"]],
            ["performer-d-o"],
        )

    def test_ambiguous_stashdb_cast_match_skips_tpdb_and_uses_gevi(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        providers = [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
            ("TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
            ("GEVI", {"scraper_id": "gevi-performer"}),
        ]
        responses = {
            "StashDB": [
                {"name": "Anthony Cox"},
                {"name": "Anthony Cox"},
            ],
            "TPDB": [{"name": "Anthony Cox"}],
            "GEVI": [{"name": "Anthony Cox"}],
        }
        calls = []

        def scrape(_name, source, _entity, **_kwargs):
            provider = next(
                name
                for name, configured_source in providers
                if source == configured_source
            )
            calls.append(provider)
            return responses[provider]

        automation.scrape_candidates = scrape
        results = list(
            automation.matching_results(
                "performer", "Anthony Cox", providers, "name"
            )
        )

        self.assertEqual(calls, ["StashDB", "GEVI"])
        self.assertEqual(
            [(provider, candidate["name"]) for candidate, provider, _source in results],
            [("GEVI", "Anthony Cox")],
        )

    def test_waybig_profile_replaces_image_and_fills_blank_fields(self):
        url = "https://www.waybig.com/performer/example"
        image_url = "https://www.waybig.com/images/headshot.jpg"
        candidate = {"name": "Exact Performer", "urls": [url]}
        profile = {
            "name": "Exact Performer",
            "gender": "Male",
            "birthdate": "1980-01-01",
            "details": "Waybig profile details",
            "height": "178",
            "urls": [url],
            "images": [image_url],
        }

        class FakeClient:
            def __init__(self):
                self.performer_update = None

            def graphql(self, query, variables):
                if "scrapePerformerURL" in query:
                    return {"scrapePerformerURL": profile}
                self.performer_update = variables["input"]
                return {"performerUpdate": {"id": variables["input"]["id"]}}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = True
        automation.waybig_performer_scraper = "Waybig"
        automation.scrape_candidates = lambda *_args: [candidate]
        performer = {
            "id": "performer-1",
            "name": "Exact Performer",
            "stash_ids": [{"endpoint": "https://stashdb.org/graphql", "stash_id": "remote"}],
            "image_path": "existing-image.jpg",
            "details": "",
        }

        automation.process_waybig_profile(performer)

        self.assertEqual(
            automation.client.performer_update,
            {
                "id": "performer-1",
                "gender": "MALE",
                "birthdate": "1980-01-01",
                "height_cm": 178,
                "image": image_url,
                "details": "Waybig profile details",
                "urls": [url],
            },
        )
        self.assertEqual(performer["image_path"], "pending")
        self.assertEqual(performer["details"], "Waybig profile details")

    def test_waybig_profile_does_not_overwrite_existing_details(self):
        url = "https://www.waybig.com/performer/example"
        profile = {
            "name": "Exact Performer",
            "details": "Waybig profile details",
            "urls": [url],
            "images": ["https://www.waybig.com/images/headshot.jpg"],
        }

        class FakeClient:
            def graphql(self, query, variables):
                if "scrapePerformerURL" in query:
                    return {"scrapePerformerURL": profile}
                self.performer_update = variables["input"]
                return {"performerUpdate": {"id": variables["input"]["id"]}}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = True
        automation.waybig_performer_scraper = "Waybig"
        automation.scrape_candidates = lambda *_args: [
            {"name": "Exact Performer", "urls": [url]}
        ]
        performer = {
            "id": "performer-1",
            "name": "Exact Performer",
            "urls": [],
            "details": "StashDB profile details",
        }

        automation.process_waybig_profile(performer)

        self.assertNotIn("details", automation.client.performer_update)
        self.assertEqual(performer["details"], "StashDB profile details")

    def test_waybig_existing_marker_fills_blank_stats_without_replacing_headshot(self):
        url = "https://www.waybig.com/performer/example"
        profile = {
            "name": "Exact Performer",
            "details": "Waybig profile details",
            "gender": "Male",
            "height": "178",
            "images": ["https://www.waybig.com/images/headshot.jpg"],
            "urls": [url],
        }

        class FakeClient:
            def __init__(self):
                self.performer_update = None

            def graphql(self, query, variables):
                if "scrapePerformerURL" in query:
                    self.scraped_url = variables["url"]
                    return {"scrapePerformerURL": profile}
                self.performer_update = variables["input"]
                return {"performerUpdate": {"id": variables["input"]["id"]}}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = True
        automation.scrape_candidates = lambda *_args: self.fail(
            "An existing Waybig URL should be used instead of searching again"
        )
        performer = {
            "id": "performer-1",
            "name": "Exact Performer",
            "urls": [url],
            "details": "",
        }

        automation.process_waybig_profile(performer)

        self.assertEqual(automation.client.scraped_url, url)
        self.assertEqual(
            automation.client.performer_update,
            {
                "id": "performer-1",
                "gender": "MALE",
                "height_cm": 178,
                "details": "Waybig profile details",
            },
        )
        self.assertEqual(performer["details"], "Waybig profile details")
        self.assertNotIn("image", automation.client.performer_update)

    def test_waybig_existing_marker_fills_missing_stats_without_overwriting_details(self):
        url = "https://www.waybig.com/performer/example"
        profile = {
            "name": "Exact Performer",
            "details": "Waybig details",
            "height": "178",
            "images": ["https://www.waybig.com/images/headshot.jpg"],
            "urls": [url],
        }

        class FakeClient:
            def graphql(self, query, variables):
                if "scrapePerformerURL" in query:
                    return {"scrapePerformerURL": profile}
                self.performer_update = variables["input"]
                return {"performerUpdate": {"id": variables["input"]["id"]}}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = True
        performer = {
            "id": "performer-1",
            "name": "Exact Performer",
            "urls": [url],
            "details": "Existing details",
            "height_cm": None,
        }

        automation.process_waybig_profile(performer)

        self.assertEqual(
            automation.client.performer_update,
            {"id": "performer-1", "height_cm": 178},
        )
        self.assertEqual(performer["details"], "Existing details")
        self.assertEqual(performer["height_cm"], 178)

    def test_tmdb_cast_merges_metadata_from_all_detail_providers(self):
        primary = {"name": "Exact Performer", "gender": "Male", "urls": ["stash"]}
        secondary = {
            "name": "Exact Performer",
            "birthdate": "1980-01-01",
            "urls": ["tpdb"],
        }
        gevi_candidate = {
            "name": "Exact Performer",
            "urls": ["https://gayeroticvideoindex.com/model/example"],
        }
        gevi_profile = {
            "name": "Exact Performer",
            "eye_color": "Blue",
            "urls": gevi_candidate["urls"],
        }
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.performer_providers = lambda: [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
            ("TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
            ("GEVI", {"scraper_id": "gevi-performer"}),
        ]
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (primary, "StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
                (secondary, "TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
                (gevi_candidate, "GEVI", {"scraper_id": "gevi-performer"}),
            ]
        )
        automation.performer_provider_profile = lambda provider, _candidate: (
            gevi_profile if provider == "GEVI" else _candidate
        )
        applied = []
        automation.performer_update_from_scrape = (
            lambda performer, scraped, endpoint: applied.append(
                (performer, scraped, endpoint)
            )
        )
        performer = {"id": "performer-1", "name": "Exact Performer", "stash_ids": []}
        scene = {"id": "scene-1", "performers": []}

        linked_ids = automation.resolve_tmdb_scene_performers(
            scene,
            [{"name": "Exact Performer"}],
            [performer],
        )

        self.assertEqual(
            [item[1] for item in applied],
            [primary, secondary, gevi_profile],
        )
        self.assertEqual(linked_ids, ["performer-1"])

    def test_performer_pipeline_uses_waybig_then_provider_priority(self):
        stashed = {
            "name": "Exact Performer",
            "gender": "Male",
            "urls": ["https://stashdb.org/performer/1"],
        }
        tpdb = {
            "name": "Exact Performer",
            "birthdate": "1980-01-01",
            "details": "TPDB profile details",
            "urls": ["https://theporndb.net/performer/1"],
        }
        gevi = {
            "name": "Exact Performer",
            "eye_color": "Blue",
            "urls": ["https://gayeroticvideoindex.com/model/1"],
        }
        provider_sources = [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
            ("TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
            ("GEVI", {"scraper_id": "gevi-performer"}),
        ]
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        automation.performer_providers = lambda: provider_sources
        candidates_by_provider = {
            "https://stashdb.org/graphql": [stashed],
            "https://theporndb.net/graphql": [tpdb],
            "gevi-performer": [gevi],
        }
        calls = []

        def scrape_candidates(_name, source, _kind):
            provider_key = source.get("stash_box_endpoint") or source.get("scraper_id")
            calls.append(
                {
                    "https://stashdb.org/graphql": "StashDB",
                    "https://theporndb.net/graphql": "TPDB",
                    "gevi-performer": "GEVI",
                }[provider_key]
            )
            return candidates_by_provider[provider_key]

        automation.scrape_candidates = scrape_candidates
        automation.performer_provider_profile = lambda _provider, profile: profile
        applied_profiles = []
        automation.performer_update_from_scrape = (
            lambda performer, profile, source_endpoint: (
                applied_profiles.append((profile, source_endpoint)) or True
            )
        )
        headshots = []

        def process_waybig_profile(performer):
            calls.append("Waybig")
            performer["details"] = "Waybig bio"
            headshots.append(performer)

        automation.process_waybig_profile = process_waybig_profile
        performer = {
            "id": "performer-1",
            "name": "Exact Performer",
            "stash_ids": [],
            "urls": [],
            "alias_list": [],
        }

        automation.process_performer(performer)

        self.assertEqual(
            calls,
            [
                "Waybig",
                "StashDB",
                "TPDB",
                "GEVI",
            ],
        )
        self.assertEqual(
            applied_profiles,
            [
                (stashed, "https://stashdb.org/graphql"),
                (tpdb, "https://theporndb.net/graphql"),
                (gevi, None),
            ],
        )
        self.assertEqual(len(headshots), 1)
        self.assertEqual(headshots[0]["details"], "Waybig bio")
        self.assertEqual(headshots[0]["birthdate"], "1980-01-01")

    def test_stashdb_linked_performer_still_runs_missing_field_providers(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        calls = []
        automation.performer_providers = lambda: [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"})
        ]
        automation.process_waybig_profile = lambda _performer: calls.append("Waybig")
        automation.scrape_candidates = lambda *_args: calls.append("StashDB") or []
        performer = {
            "id": "performer-1",
            "name": "Exact Performer",
            "stash_ids": [
                {"endpoint": "https://stashdb.org/graphql", "stash_id": "remote"}
            ],
        }

        automation.process_performer(performer)

        self.assertEqual(calls, ["Waybig", "StashDB"])

    def test_feature_scene_urls_are_passed_to_group_scraping(self):
        url = "https://www.themoviedb.org/movie/123"
        received = {}
        group = {
            "id": "group-1",
            "name": "Feature",
            "front_image_path": "cover.jpg",
        }
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.ensure_scene_tag = lambda _scene, _tag: None
        automation.find_or_create_group = lambda _scene, _groups, _name: group
        automation.scrape_scene = (
            lambda _scene, _name, _performers, discover_group_urls=False: (
                [url],
                "<scraper supplied image>",
            )
        )
        automation.scrape_group = (
            lambda _group, _name, urls=None, scene_cover_image=None: received.update(
                group_urls=urls,
                scene_cover_image=scene_cover_image,
            )
        )

        automation.process_scene(
            {
                "id": "scene-1",
                "title": "",
                "files": [{"path": "/data/features/Feature.mp4"}],
                "groups": [],
            },
            [],
            [],
        )

        self.assertEqual(received["group_urls"], [url])
        self.assertEqual(received["scene_cover_image"], "<scraper supplied image>")

    def test_scraped_scene_urls_are_returned_for_group_cascade(self):
        url = "https://www.themoviedb.org/movie/123"

        class FakeClient:
            def graphql(self, _query, _variables):
                return {
                    "scrapeSingleScene": {
                        "title": "Feature",
                        "urls": [url],
                        "performers": [],
                        "groups": [],
                    }
                }

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.tmdb_api_key = "test-key"
        automation.tmdb_scene_candidates = lambda *_args, **_kwargs: []
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        automation.tpdb_endpoint = "https://theporndb.net/graphql"
        automation.gayadultempire_scene_scraper = "gae-scene"
        scene = {
            "id": "scene-1",
            "title": "",
            "paths": {"screenshot": "existing-cover.jpg"},
            "urls": [],
            "stash_ids": [],
            "performers": [],
        }

        self.assertEqual(
            automation.scrape_scene(scene, "Feature", []),
            ([url], None),
        )

    def test_composite_scene_title_matches_main_title_on_scene_and_group_urls(self):
        scene_url = "https://www.gaydvdempire.com/669700/splash-shots-gay-porn-movies.html"
        group_url = "https://www.gayadultempire.com/feature/669700"
        scene_candidate = {
            "title": "Splash Shots",
            "urls": [scene_url],
            "groups": [{"name": "Splash Shots", "urls": [group_url]}],
            "performers": [],
        }
        scene_detail = {
            "title": "Splash Shots: Memories of Summer",
            "studio": {"name": "Falcon Studios"},
            "director": "A Director",
            "date": "1988-01-01",
            "production_date": "1988-01-01",
            "performers": [],
        }
        scene_updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [(scene_candidate, "GayAdultEmpire", {})]
        )
        automation.scrape_scene_url_candidates = lambda _url: [scene_detail]
        automation.resolve_scraped_tags = lambda *_args: {}
        automation.update_scene = lambda data, action: scene_updates.append(data)
        scene = {
            "id": "scene-splash",
            "title": "",
            "studio": {"name": "Falcon Studios"},
            "urls": [],
            "performers": [],
            "director": "",
            "date": "",
            "production_date": "",
            "tags": [],
        }

        with self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            discovered_urls, _cover = automation.scrape_scene(
                scene,
                "Splash Shots 1 - Memories of Summer",
                [],
            )

        self.assertIn(
            "URL candidates=1 result=studio_match",
            "\n".join(logs.output),
        )
        self.assertEqual(discovered_urls, [scene_url, group_url])
        self.assertEqual(scene_updates[0]["director"], "A Director")

        group_automation = MetadataAutomation.__new__(MetadataAutomation)
        group_automation.apply = False
        group_automation.group_providers = lambda: ["GayAdultEmpire"]
        group_automation.scrape_group_url_candidates = lambda _url: [
            {"name": "Splash Shots"}
        ]
        group = {
            "id": "group-splash",
            "name": "Splash Shots 1 - Memories of Summer",
            "duration": 5400,
            "front_image_path": "front.jpg",
            "back_image_path": "back.jpg",
            "urls": [group_url],
            "tags": [],
        }

        with self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            group_automation.scrape_group(group, group["name"])

        self.assertIn("candidates=1 result=normalized_title", "\n".join(logs.output))

    def test_scene_scrapers_include_and_map_date_production_date_and_director(self):
        self.assertIn("date production_date", SCENE_SCRAPE_QUERY)
        self.assertIn("date production_date", SCENE_URL_SCRAPE_QUERY)
        self.assertIn("date production_date", SCENES_QUERY)
        scraped = {
            "title": "Feature Name",
            "director": "A Director",
            "date": "2000-01-01",
            "production_date": "1999-12-31",
            "performers": [],
            "groups": [],
        }
        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [(scraped, "GayAdultEmpire", {"scraper_id": "gae-scene"})]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
            "director": "",
            "date": "",
            "production_date": "",
            "performers": [{"id": "performer-1"}],
            "urls": [],
        }

        automation.scrape_scene(scene, "Feature Name", [])

        self.assertEqual(updates[0][0]["director"], "A Director")
        self.assertEqual(updates[0][0]["date"], "2000-01-01")
        self.assertEqual(updates[0][0]["production_date"], "1999-12-31")
        self.assertEqual(scene["production_date"], "1999-12-31")

        scene["director"] = ""
        scene["date"] = ""
        scene["production_date"] = "1990-01-01"
        updates.clear()
        automation.scrape_scene(scene, "Feature Name", [])

        self.assertNotIn("production_date", updates[0][0])

    def test_gaydvdempire_scene_url_fallback_resolves_performers(self):
        url = (
            "https://www.gaydvdempire.com/1965469/"
            "2-poles-in-1-hole-porn-videos.html"
        )
        performer = {"id": "performer-1", "name": "Performer"}

        class FakeClient:
            def __init__(self):
                self.query = ""
                self.variables = {}

            def graphql(self, query, variables):
                self.query = query
                self.variables = variables
                return {
                    "scrapeSceneURL": {
                        "title": "Feature Name",
                        "director": "A Director",
                        "date": "2000-01-01",
                        "production_date": "1999-12-31",
                        "image": "https://example.test/details.jpg",
                        "tags": [{"name": "Feature Genre"}],
                        "performers": [{"name": "Performer"}],
                    }
                }

        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = True
        automation.scene_providers = lambda: []
        automation.ensure_tag = lambda _name: "tag-genre"
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {
                        "title": "Feature Name",
                        "image": "https://example.test/listing.jpg",
                        "urls": [url],
                        "performers": [],
                        "groups": [],
                    },
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ]
        )

        def resolve_performers(scene, _scraped, _source, performers):
            scene["performers"].append(performer)
            performers.append(performer)
            return [performer["id"]]

        automation.resolve_scene_performers = resolve_performers
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
            "urls": [],
            "stash_ids": [],
            "performers": [],
            "tags": [],
        }

        with patch(
            "scrape_feature_metadata.image_data_url",
            side_effect=lambda image_url: f"data:{image_url}",
        ) as image_data:
            automation.scrape_scene(scene, "Feature Name", [])

        self.assertIn("scrapeSceneURL(url: $url)", automation.client.query)
        self.assertIn(
            "director date production_date image studio { name }",
            automation.client.query,
        )
        self.assertIn("tags { name }", automation.client.query)
        self.assertEqual(automation.client.variables, {"url": url})
        self.assertEqual(updates[0][0]["performer_ids"], ["performer-1"])
        self.assertEqual(
            updates[0][0]["cover_image"],
            "data:https://example.test/details.jpg",
        )
        self.assertEqual(
            [call.args[0] for call in image_data.call_args_list],
            [
                "https://example.test/listing.jpg",
                "https://example.test/details.jpg",
            ],
        )
        self.assertEqual(updates[0][0]["tag_ids"], ["tag-genre"])
        self.assertEqual(updates[0][0]["director"], "A Director")
        self.assertEqual(updates[0][0]["date"], "2000-01-01")
        self.assertEqual(updates[0][0]["production_date"], "1999-12-31")
        self.assertEqual(updates[0][1], "scrape via GayAdultEmpire URL")
        self.assertEqual(scene["performers"], [performer])
        self.assertEqual(scene["tags"], [{"id": "tag-genre", "name": "Feature Genre"}])

    def test_gaydvdempire_url_fills_scene_fields_even_if_cast_is_linked(self):
        url = "https://www.gaydvdempire.com/feature"

        class FakeClient:
            def graphql(self, _query, _variables):
                return {
                    "scrapeSceneURL": {
                        "title": "Feature Name",
                        "director": "A Director",
                        "date": "2000-01-01",
                        "production_date": "1999-12-31",
                        "performers": [],
                    }
                }

        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {"title": "Feature Name", "urls": [url], "performers": []},
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
            "urls": [],
            "director": "",
            "date": "",
            "production_date": "",
            "performers": [{"id": "performer-1"}],
        }

        automation.scrape_scene(scene, "Feature Name", [])

        self.assertEqual(updates[0][0]["director"], "A Director")
        self.assertEqual(updates[0][0]["date"], "2000-01-01")
        self.assertEqual(updates[0][0]["production_date"], "1999-12-31")
        self.assertEqual(updates[0][1], "scrape via GayAdultEmpire URL")

    def test_gaydvdempire_url_scrape_updates_scene_tags_when_other_fields_are_complete(self):
        url = "https://www.gaydvdempire.com/feature"

        class FakeClient:
            def graphql(self, _query, _variables):
                return {
                    "scrapeSceneURL": {
                        "title": "Feature Name",
                        "tags": [{"name": "Feature Genre"}],
                        "performers": [],
                    }
                }

        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.scene_providers = lambda: []
        automation.ensure_tag = lambda _name: "tag-genre"
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {"title": "Feature Name"},
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
            "urls": [url],
            "director": "A Director",
            "date": "2000-01-01",
            "production_date": "1999-12-31",
            "performers": [{"id": "performer-1"}],
            "tags": [],
        }

        automation.scrape_scene(scene, "Feature Name", [])

        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0][0]["tag_ids"], ["tag-genre"])
        self.assertEqual(updates[0][1], "scrape via GayAdultEmpire URL")
        self.assertEqual(scene["tags"], [{"id": "tag-genre", "name": "Feature Genre"}])

    def test_scene_performer_resolution_prefers_unique_literal_name_on_normalized_collision(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        updated = []
        automation.performer_update_from_scrape = (
            lambda performer, _scraped, _endpoint: updated.append(performer["id"])
        )
        automation.create_performer_from_scrape = lambda *_args: self.fail(
            "A literal name match should resolve the normalized collision"
        )
        scene = {"id": "scene-1", "performers": []}
        performers = [
            {"id": "performer-do", "name": "Do"},
            {"id": "performer-d-o", "name": "D.O."},
        ]

        linked_ids = automation.resolve_scene_performers(
            scene,
            [{"name": "D.O."}],
            {},
            performers,
        )

        self.assertEqual(linked_ids, ["performer-d-o"])
        self.assertEqual(updated, ["performer-d-o"])
        self.assertEqual(
            [performer["id"] for performer in scene["performers"]],
            ["performer-d-o"],
        )

    def test_exact_gae_match_uses_url_to_expand_partial_cast(self):
        url = (
            "https://www.gaydvdempire.com/2798892/"
            "kiss-lick-suck-fuck-porn-videos.html"
        )
        local_performers = [
            {"id": f"performer-{index}", "name": f"Performer {index}"}
            for index in range(1, 8)
        ]
        existing_performers = local_performers[:2]

        class FakeClient:
            def graphql(self, _query, variables):
                self.url = variables["url"]
                return {
                    "scrapeSceneURL": {
                        "title": "Feature Name",
                        "performers": [
                            {"name": performer["name"]}
                            for performer in local_performers
                        ],
                    }
                }

        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        automation.scene_providers = lambda: []
        automation.resolve_scraped_tags = lambda *_args: {}
        automation.performer_update_from_scrape = lambda *_args: None
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {
                        "title": "Feature Name",
                        "director": "A Director",
                        "date": "2000-01-01",
                        "production_date": "1999-12-31",
                        "image": "https://gae.test/feature.jpg",
                        "urls": [url],
                        "performers": [
                            {"name": performer["name"]}
                            for performer in existing_performers
                        ],
                    },
                    "GayAdultEmpire",
                    {"scraper_id": "gae-scene"},
                )
            ]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
            "director": "A Director",
            "date": "2000-01-01",
            "production_date": "1999-12-31",
            "urls": [],
            "stash_ids": [],
            "performers": existing_performers.copy(),
        }

        automation.scrape_scene(scene, "Feature Name", local_performers)

        self.assertEqual(automation.client.url, url)
        self.assertEqual(
            updates[0][0]["performer_ids"],
            [f"performer-{index}" for index in range(1, 8)],
        )
        self.assertEqual(
            [performer["id"] for performer in scene["performers"]],
            [f"performer-{index}" for index in range(1, 8)],
        )

    def test_saved_gae_url_is_scraped_when_name_search_misses_with_linked_cast(self):
        url = (
            "https://www.gaydvdempire.com/12345/"
            "obsession-of-do-porn-videos.html"
        )
        performers = [
            {"id": "performer-existing", "name": "Existing Performer"},
            {"id": "performer-do", "name": "D.O."},
        ]

        class FakeClient:
            def graphql(self, _query, variables):
                self.url = variables["url"]
                return {
                    "scrapeSceneURL": {
                        "title": "Obsession of D.O.",
                        "performers": [
                            {"name": "Existing Performer"},
                            {"name": "D.O."},
                        ],
                    }
                }

        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(())
        automation.performer_update_from_scrape = lambda *_args: None
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-do",
            "title": "Obsession of D.O.",
            "director": "A Director",
            "date": "2007-01-01",
            "production_date": "2006-12-31",
            "urls": [url],
            "performers": [performers[0]],
        }

        automation.scrape_scene(scene, "Obsession of D.O.", performers)

        self.assertEqual(automation.client.url, url)
        self.assertEqual(
            updates[0][0]["performer_ids"],
            ["performer-existing", "performer-do"],
        )
        self.assertEqual(
            [performer["id"] for performer in scene["performers"]],
            ["performer-existing", "performer-do"],
        )

    def test_exact_saved_gae_url_cast_takes_precedence_over_tmdb_cast(self):
        url = "https://www.gaydvdempire.com/764424/ryker-files-the-porn-videos.html"
        updates = []

        class FakeClient:
            def graphql(self, _query, variables):
                self.url = variables["url"]
                return {
                    "scrapeSceneURL": {
                        "title": "Ryker Files, The",
                        "performers": [
                            {"name": "GAE Performer One"},
                            {"name": "GAE Performer Two"},
                        ],
                    }
                }

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {
                        "title": "The Ryker Files",
                        "image": "https://tmdb.test/poster.jpg",
                        "tmdb_id": "658622",
                    },
                    "TMDB",
                    {"tmdb_api": True},
                )
            ]
        )
        automation.tmdb_scene_performers = lambda _candidate: self.fail(
            "TMDB cast should not be used when an exact GAE URL cast is available"
        )
        automation.resolve_scene_performers = (
            lambda _scene, cast, _source, _performers: [
                f"gae-{index}" for index, _ in enumerate(cast, start=1)
            ]
        )
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-gae-precedence",
            "title": "The Ryker Files",
            "urls": [url],
            "director": "A Director",
            "date": "1996-01-01",
            "production_date": "1995-01-01",
            "performers": [],
        }

        with self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            automation.scrape_scene(scene, "The Ryker Files", [])

        self.assertEqual(automation.client.url, url)
        self.assertTrue(
            any(
                "performers=2 names=['GAE Performer One', 'GAE Performer Two']"
                in message
                for message in logs.output
            )
        )
        self.assertEqual(
            updates[0][0]["performer_ids"],
            ["gae-1", "gae-2"],
        )

    def test_tmdb_exact_match_merges_credits_even_when_scene_has_linked_performers(self):
        existing_performer = {"id": "performer-existing", "name": "Existing"}
        cast_names = [{"name": "Existing"}, {"name": "D.O."}]
        updates = []
        resolved_cast = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        automation.scene_providers = lambda: []
        automation.matching_results = lambda *_args, **_kwargs: iter(
            [
                (
                    {
                        "title": "Feature Name",
                        "image": "https://tmdb.test/poster.jpg",
                        "tmdb_id": "123",
                    },
                    "TMDB",
                    {"tmdb_api": True},
                )
            ]
        )
        automation.tmdb_scene_performers = lambda _selected: cast_names

        def resolve_tmdb_performers(_scene, names, _performers):
            resolved_cast.extend(names)
            return ["performer-existing", "performer-do"]

        automation.resolve_tmdb_scene_performers = resolve_tmdb_performers
        automation.update_scene = lambda data, action: updates.append((data, action))
        scene = {
            "id": "scene-tmdb-cast",
            "title": "Feature Name",
            "urls": [],
            "performers": [existing_performer],
        }

        automation.scrape_scene(scene, "Feature Name", [existing_performer])

        self.assertEqual(resolved_cast, cast_names)
        self.assertEqual(
            updates[0][0]["performer_ids"],
            ["performer-existing", "performer-do"],
        )

    def test_scene_filename_parser_extracts_studio_title_year_and_searches_title(self):
        path = (
            "/data/features/(Hot House Entertainment) - "
            "Kiss Lick Suck Fuck (2012).mp4"
        )
        self.assertEqual(
            parse_scene_filename(path),
            {
                "studio": "Hot House Entertainment",
                "title": "Kiss Lick Suck Fuck",
                "year": "2012",
            },
        )
        self.assertEqual(
            scene_query_name(
                {
                    "title": "Stash title should not override parsed filename",
                    "files": [{"path": path}],
                }
            ),
            "Kiss Lick Suck Fuck",
        )

    def test_scene_filename_parser_extracts_studio_and_title_without_year(self):
        path = "/data/features/(Metro Home Video) - Frat Boy Frenzy.mp4"
        scene = {
            "title": "Stash title should not override parsed filename",
            "files": [{"path": path}],
        }

        self.assertEqual(
            parse_scene_filename(path),
            {"studio": "Metro Home Video", "title": "Frat Boy Frenzy"},
        )
        self.assertEqual(scene_query_name(scene), "Frat Boy Frenzy")

    def test_scene_filename_parser_ignores_nonmatching_names(self):
        self.assertIsNone(parse_scene_filename("/data/features/Some Feature.mp4"))

    def test_filename_studio_is_assigned_to_scene_and_feature_group(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        updates = []
        automation.update_scene = lambda data, action: updates.append(("scene", data, action))
        automation.update_group = lambda data, action: updates.append(("group", data, action))
        scene = {
            "id": "scene-1",
            "files": [
                {"path": "/data/features/(Studio Name) - Feature Name (2000).mp4"}
            ],
        }
        group = {"id": "group-1"}
        studios = []

        automation.assign_filename_studio(scene, group, studios)

        self.assertEqual(studios[0]["name"], "Studio Name")
        self.assertEqual(scene["studio"], studios[0])
        self.assertEqual(group["studio"], studios[0])
        self.assertEqual(
            [(entity, data["studio_id"]) for entity, data, _action in updates],
            [("scene", studios[0]["id"]), ("group", studios[0]["id"])],
        )

    def test_filename_studio_reuses_configured_equivalent_studio(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        studios = [{"id": "studio-1", "name": "Vivid Man"}]

        result = automation.ensure_studio("Vivid Man Video", studios)

        self.assertIs(result, studios[0])
        self.assertEqual(len(studios), 1)

    def test_filename_studio_prefers_literal_match_over_equivalent(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)
        literal = {"id": "studio-literal", "name": "Sarava Productions"}
        equivalent = {"id": "studio-equivalent", "name": "Kristen Bjorn Video"}

        result = automation.ensure_studio(
            "Sarava Productions",
            [literal, equivalent],
        )

        self.assertIs(result, literal)

    def test_single_file_run_processes_performers_linked_by_scene_scraping(self):
        scene = {
            "id": "scene-1",
            "title": "",
            "files": [{"path": "/data/features/Feature Name.mkv"}],
            "performers": [],
        }
        performer = {
            "id": "performer-1",
            "name": "Performer",
            "stash_ids": [
                {"endpoint": "https://stashdb.org/graphql", "stash_id": "remote"}
            ],
        }

        class FakeClient:
            def scenes(self):
                return [scene]

            def groups(self):
                return []

            def studios(self):
                return []

            def performers(self):
                return []

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.load_tags = lambda: None
        automation.process_scene = (
            lambda _scene, _groups, performers, _studios: (
                _scene["performers"].append(performer),
                performers.append(performer),
            )
        )
        processed = []
        automation.process_performer = lambda item: processed.append(item)

        class FakeState:
            def __init__(self, *, read_only=False):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def should_process(self, _performer, *, force=False):
                return True

            def last_attempted_at(self, _performer):
                return 0

        with patch("scrape_feature_metadata.PerformerScrapeState", FakeState):
            automation.run(filename="Feature Name")

        self.assertEqual(processed, [performer])

    def test_single_file_run_respects_performer_retry_state_and_force(self):
        performer = {"id": "performer-1", "name": "Performer"}
        scene = {
            "id": "scene-1",
            "title": "",
            "files": [{"path": "/data/features/Feature Name.mkv"}],
            "performers": [performer],
        }

        class FakeClient:
            def scenes(self):
                return [scene]

            def groups(self):
                return []

            def studios(self):
                return []

            def performers(self):
                return [performer]

        class FakeState:
            def __init__(self, *, read_only=False):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def should_process(self, _performer, *, force=False):
                return force

            def last_attempted_at(self, _performer):
                return 0

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.load_tags = lambda: None
        automation.process_scene = lambda *_args, **_kwargs: None
        processed = []
        automation.process_performer = lambda item: processed.append(item)

        with patch("scrape_feature_metadata.PerformerScrapeState", FakeState):
            automation.run(filename="Feature Name")
            self.assertEqual(processed, [])

            automation.run(filename="Feature Name", force_performers=True)

        self.assertEqual(processed, [performer])

    def test_full_library_run_processes_only_features(self):
        feature_scene = {
            "id": "feature-scene",
            "files": [{"path": "/data/features/Feature.mp4"}],
            "performers": [],
        }
        isolated_scene = {
            "id": "isolated-scene",
            "files": [{"path": "/data/scenes/Scene.mp4"}],
            "performers": [],
        }

        class FakeClient:
            def scenes(self):
                return [feature_scene, isolated_scene]

            def groups(self):
                return []

            def studios(self):
                return []

            def performers(self):
                return []

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.load_tags = lambda: None
        processed = []
        automation.process_scene = lambda item, *_args: processed.append(item)

        automation.run()

        self.assertEqual(processed, [feature_scene])

    def test_full_library_run_includes_performers_with_stashdb_ids(self):
        performer = {
            "id": "performer-1",
            "name": "Performer",
            "stash_ids": [
                {"endpoint": "https://stashdb.org/graphql", "stash_id": "remote"}
            ],
        }

        class FakeClient:
            def scenes(self):
                return []

            def groups(self):
                return []

            def studios(self):
                return []

            def performers(self):
                return [performer]

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.load_tags = lambda: None
        processed = []
        automation.process_performer = lambda item: processed.append(item)

        automation.run()

        self.assertEqual(processed, [performer])

    def test_performer_limit_applies_after_state_filter_and_force_bypasses_it(self):
        performers = [
            {"id": "1", "name": "First"},
            {"id": "2", "name": "Second"},
            {"id": "3", "name": "Third"},
        ]

        class FakeClient:
            def scenes(self):
                return []

            def groups(self):
                return []

            def studios(self):
                return []

            def performers(self):
                return performers

        class FakeState:
            def __init__(self, *, read_only=False):
                self.read_only = read_only

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def should_process(self, performer, *, force=False):
                return force or performer["id"] != "1"

            def last_attempted_at(self, performer):
                return performer["id"]

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.load_tags = lambda: None
        processed = []
        automation.process_performer = lambda item: processed.append(item)

        with patch("scrape_feature_metadata.PerformerScrapeState", FakeState):
            automation.run(limit=1)
            self.assertEqual(processed, [performers[1]])

            processed.clear()
            automation.run(limit=1, force_performers=True)

        self.assertEqual(processed, [performers[0]])

    def test_titled_and_organized_scenes_are_skipped_in_default_runs(self):
        scenes = [
            {
                "id": "scene-titled",
                "title": "Already Scraped",
                "organized": False,
                "files": [{"path": "/data/features/Already Scraped.mp4"}],
                "performers": [],
            },
            {
                "id": "scene-organized",
                "title": "",
                "organized": True,
                "files": [{"path": "/data/features/Organized Feature.mp4"}],
                "performers": [],
            },
            {
                "id": "scene-eligible",
                "title": "",
                "organized": False,
                "files": [{"path": "/data/features/Eligible Feature.mp4"}],
                "performers": [],
            },
        ]

        class FakeClient:
            def scenes(self):
                return scenes

            def groups(self):
                return []

            def studios(self):
                return []

            def performers(self):
                return []

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.load_tags = lambda: None
        processed_scenes = []
        automation.process_scene = lambda item, *_args: processed_scenes.append(item)
        automation.process_performer = lambda _item: self.fail(
            "No Performer should be processed for an organized single-file run"
        )

        with self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            automation.run(filename="Already Scraped")
            automation.run()

        self.assertEqual(
            [scene["id"] for scene in processed_scenes],
            ["scene-eligible"],
        )
        self.assertEqual(
            sum("Skipping 1 Scene(s) with an existing title" in line for line in logs.output),
            2,
        )
        self.assertTrue(
            any("Skipping 1 organized Scene(s)" in line for line in logs.output)
        )

    def test_missing_title_only_processes_only_blank_title_scenes(self):
        scenes = [
            {
                "id": "missing-title",
                "title": "",
                "organized": False,
                "files": [{"path": "/data/features/Missing Title.mp4"}],
                "performers": [],
            },
            {
                "id": "has-title",
                "title": "Already Scraped",
                "organized": False,
                "files": [{"path": "/data/features/Already Scraped.mp4"}],
                "performers": [],
            },
            {
                "id": "organized-missing-title",
                "title": None,
                "organized": True,
                "files": [{"path": "/data/features/Organized Missing.mp4"}],
                "performers": [],
            },
        ]

        class FakeClient:
            def scenes(self):
                return scenes

            def groups(self):
                return []

            def studios(self):
                return []

            def performers(self):
                return []

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.load_tags = lambda: None
        processed_scenes = []
        automation.process_scene = lambda item, *_args, **_kwargs: processed_scenes.append(item)

        automation.run(missing_title_only=True)

        self.assertEqual(
            [scene["id"] for scene in processed_scenes],
            ["missing-title", "organized-missing-title"],
        )

    def test_direct_scene_processing_skips_organized_records(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)

        with self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            automation.process_scene(
                {"id": "scene-organized", "organized": True},
                [],
                [],
            )

        self.assertIn("Skipping organized Scene id=scene-organized", logs.output[0])

    def test_direct_scene_processing_skips_titled_records(self):
        automation = MetadataAutomation.__new__(MetadataAutomation)

        with self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            automation.process_scene(
                {"id": "scene-titled", "title": "Already Scraped"},
                [],
                [],
            )

        self.assertIn("Skipping Scene id=scene-titled with an existing title", logs.output[0])

    def test_scraped_scene_group_urls_require_a_unique_normalized_title_match(self):
        scene_result = {
            "groups": [
                {
                    "name": "Feature: The Sequel",
                    "urls": ["https://www.themoviedb.org/movie/123"],
                }
            ]
        }
        self.assertEqual(
            group_urls_from_scene_result(scene_result, "Feature The Sequel 1"),
            ["https://www.themoviedb.org/movie/123"],
        )
        scene_result["groups"].append(dict(scene_result["groups"][0]))
        self.assertEqual(
            group_urls_from_scene_result(scene_result, "Feature The Sequel 1"),
            [],
        )

    def test_group_scraping_uses_known_provider_urls_in_requested_order(self):
        class FakeClient:
            def __init__(self):
                self.calls = []

            def graphql(self, _query, variables):
                self.calls.append(variables)
                if "themoviedb.org" in variables["url"]:
                    return {
                        "scrapeGroupURL": {
                            "name": "Feature",
                            "front_image": "data:image/jpeg;base64,abc",
                            "urls": [],
                        }
                    }
                return {"scrapeGroupURL": None}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        urls = [
            "https://www.themoviedb.org/movie/123",
            "https://www.gaydvdempire.com/movies/feature",
            "https://gayeroticvideoindex.com/video/feature",
        ]
        self.assertEqual(
            group_urls_for_provider(urls, "GEVI"),
            ["https://gayeroticvideoindex.com/video/feature"],
        )
        self.assertEqual(
            group_urls_for_provider(urls, "GayAdultEmpire"),
            ["https://www.gaydvdempire.com/movies/feature"],
        )
        group = {
            "id": "1",
            "name": "Feature",
            "urls": urls,
            "front_image_path": "",
        }

        automation.scrape_group(group, "Feature")

        self.assertEqual(
            [call["url"] for call in automation.client.calls],
            [
                "https://gayeroticvideoindex.com/video/feature",
                "https://www.gaydvdempire.com/movies/feature",
                "https://www.themoviedb.org/movie/123",
            ],
        )

    def test_group_scraping_downloads_missing_duration_and_both_images(self):
        url = "https://www.gaydvdempire.com/movies/feature"
        scraped = {
            "name": "Feature",
            "duration": "1:30:00",
            "front_image": "https://images.test/front.jpg",
            "back_image": "https://images.test/back.jpg",
            "urls": [url],
        }
        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = True
        automation.group_providers = lambda: ["GayAdultEmpire"]
        automation.scrape_group_url_candidates = lambda _url: [scraped]
        automation.resolve_scraped_tags = lambda *_args: {}
        automation.update_group = lambda data, action: updates.append((data, action))
        group = {
            "id": "group-1",
            "name": "Feature",
            "urls": [url],
            "duration": None,
            "front_image_path": "",
            "back_image_path": "",
        }

        with patch(
            "scrape_feature_metadata.image_data_url",
            side_effect=lambda image_url: f"data:{image_url}",
        ) as download_image:
            automation.scrape_group(group, "Feature")

        self.assertIn("duration", GROUPS_QUERY)
        self.assertIn("front_image_path back_image_path", GROUPS_QUERY)
        self.assertIn("front_image_path back_image_path", SCENES_QUERY)
        self.assertIn("duration", GROUP_URL_SCRAPE_QUERY)
        self.assertIn("front_image back_image", GROUP_URL_SCRAPE_QUERY)
        self.assertEqual(updates[0][0]["duration"], 5400)
        self.assertEqual(updates[0][0]["front_image"], f"data:{scraped['front_image']}")
        self.assertEqual(updates[0][0]["back_image"], f"data:{scraped['back_image']}")
        self.assertEqual(
            [call.args[0] for call in download_image.call_args_list],
            [scraped["front_image"], scraped["back_image"]],
        )
        self.assertEqual(group["front_image_path"], "pending")
        self.assertEqual(group["back_image_path"], "pending")

    def test_tpdb_movie_urls_route_only_to_optional_configured_group_scraper(self):
        movie_url = (
            "https://theporndb.net/movies/hothouse-kiss-lick-suck-fuck-1"
        )
        performer_url = "https://theporndb.net/performers/example"
        scene_url = "https://theporndb.net/scenes/example"
        urls = [movie_url, performer_url, scene_url]

        self.assertEqual(group_urls_for_provider(urls, "TPDB"), [movie_url])

        automation = MetadataAutomation.__new__(MetadataAutomation)
        self.assertEqual(
            automation.group_providers(),
            ["GEVI", "GayAdultEmpire", "TMDB"],
        )
        automation.tpdb_group_scraper = "tpdb"
        self.assertEqual(
            automation.group_providers(),
            ["GEVI", "GayAdultEmpire", "TMDB", "TPDB"],
        )

    def test_tpdb_movie_group_scrape_uses_url_when_tpdb_group_scraper_is_configured(self):
        movie_url = (
            "https://theporndb.net/movies/hothouse-kiss-lick-suck-fuck-1"
        )

        class FakeClient:
            def __init__(self):
                self.urls = []

            def graphql(self, _query, variables):
                self.urls.append(variables["url"])
                return {
                    "scrapeGroupURL": {
                        "name": "Kiss Lick Suck Fuck",
                        "front_image": "https://example.test/cover.jpg",
                        "urls": [movie_url],
                    }
                }

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.tpdb_group_scraper = "tpdb"
        automation.update_group = lambda *_args: None
        automation.attach_scraped_tags = lambda *_args: None
        group = {
            "id": "22",
            "name": "Kiss Lick Suck Fuck",
            "urls": [movie_url],
            "front_image_path": "",
        }

        automation.scrape_group(group, "Kiss Lick Suck Fuck")

        self.assertEqual(automation.client.urls, [movie_url])
        self.assertEqual(group["front_image_path"], "pending")

    def test_group_scraping_skips_url_only_providers_without_known_urls(self):
        class FakeClient:
            def __init__(self):
                self.calls = []

            def graphql(self, _query, variables):
                self.calls.append(variables)
                return {"scrapeGroupURL": None}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        group = {
            "id": "1",
            "name": "Feature",
            "urls": [],
            "front_image_path": "",
        }

        with self.assertLogs("stash_metadata_automation", level="WARNING") as logs:
            automation.scrape_group(group, "Feature")

        self.assertEqual(automation.client.calls, [])
        self.assertTrue(any("add its URL to the Group in Stash" in line for line in logs.output))

    def test_feature_group_front_image_is_replaced_with_scene_cover(self):
        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.apply = False
        automation.update_group = lambda data, action: updates.append((data, action))
        group = {
            "id": "group-1",
            "name": "Feature",
            "urls": [],
            "front_image_path": "existing-front-image.jpg",
        }

        automation.scrape_group(
            group,
            "Feature",
            scene_cover_image="<scraper supplied image>",
        )

        self.assertEqual(
            updates[0][0]["front_image"],
            "<scraper supplied image>",
        )
        self.assertEqual(
            updates[0][1],
            "copy Scene cover to feature Group",
        )

    def test_scraped_group_tags_are_merged_with_existing_tags(self):
        class FakeClient:
            def graphql(self, query, variables):
                self.query = query
                self.variables = variables
                return {
                    "scrapeGroupURL": {
                        "name": "Feature",
                        "tags": [{"name": "Group Genre"}],
                        "urls": [],
                    }
                }

        updates = []
        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.apply = False
        automation.tags_by_name = {"group genre": "tag-group-genre"}
        automation.update_group = lambda data, action: updates.append((data, action))
        group = {
            "id": "group-1",
            "name": "Feature",
            "urls": ["https://www.themoviedb.org/movie/123"],
            "front_image_path": "front.jpg",
            "tags": [{"id": "tag-existing", "name": "Existing"}],
        }

        automation.scrape_group(group, "Feature")

        self.assertEqual(
            updates[0][0]["tag_ids"],
            ["tag-existing", "tag-group-genre"],
        )
        self.assertEqual(
            [tag["name"] for tag in group["tags"]],
            ["Existing", "Group Genre"],
        )
        self.assertIn("tags { name }", automation.client.query)

    def test_single_feature_argument_is_a_filename_without_extension(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parse_args(["--file", "/Users/me/movie.mp4"])
        self.assertEqual(
            parse_args(
                ["--file", "(Catalina Video) - 2 Poles In 1 Hole (2000)"]
            ).filename,
            "(Catalina Video) - 2 Poles In 1 Hole (2000)",
        )
        self.assertTrue(parse_args(["--force-performers"]).force_performers)
        self.assertTrue(parse_args(["--missing-title-only"]).missing_title_only)

    def test_height_parser_converts_feet_and_centimeters(self):
        self.assertEqual(parse_height_cm("5 ft 10 in"), 178)
        self.assertEqual(parse_height_cm("180 cm"), 180)
        self.assertEqual(parse_height_cm("178"), 178)
        self.assertIsNone(parse_height_cm("1780"))


if __name__ == "__main__":
    unittest.main()
