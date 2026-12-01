import contextlib
import io
import json
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from scrape_feature_metadata import (
    AutomationError,
    MetadataAutomation,
    SCENES_QUERY,
    SCENE_SCRAPE_QUERY,
    SCENE_URL_SCRAPE_QUERY,
    build_performer_update,
    group_urls_for_provider,
    group_urls_from_scene_result,
    merge_stash_ids,
    merge_unique,
    normalize_name,
    parse_args,
    parse_height_cm,
    parse_scene_filename,
    path_category,
    scene_query_name,
    select_exact_match,
    stash_id_for,
    tmdb_scene_candidate,
)


class MetadataAutomationTests(unittest.TestCase):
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

    def test_scene_search_uses_gae_after_stashdb_and_tpdb(self):
        class FakeClient:
            def __init__(self):
                self.sources = []
                self.inputs = []

            def graphql(self, _query, variables):
                source = variables["source"]
                self.sources.append(source)
                self.inputs.append(variables["input"])
                if source.get("stash_box_endpoint", "").endswith("stashdb.org/graphql"):
                    return {"scrapeSingleScene": None}
                if source.get("stash_box_endpoint", "").endswith("theporndb.net/graphql"):
                    return {"scrapeSingleScene": {"title": "Near Match"}}
                return {"scrapeSingleScene": {"title": "Exact Feature"}}

        automation = MetadataAutomation.__new__(MetadataAutomation)
        automation.client = FakeClient()
        automation.stashdb_endpoint = "https://stashdb.org/graphql"
        automation.tpdb_endpoint = "https://theporndb.net/graphql"
        automation.gayadultempire_scene_scraper = "gae-scene"
        automation.tmdb_api_key = "test-key"
        automation.tmdb_scene_candidates = lambda _query: []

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
            [
                {"stash_box_endpoint": "https://stashdb.org/graphql"},
                {"stash_box_endpoint": "https://theporndb.net/graphql"},
                {"scraper_id": "gae-scene"},
            ],
        )
        self.assertEqual(
            [input_data.get("scene_id") for input_data in automation.client.inputs],
            ["1425", "1425", None],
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

    def test_scene_search_uses_tmdb_after_stashdb_tpdb_and_gae(self):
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
        automation.tmdb_scene_candidates = lambda query: searches.append(query) or [tmdb_candidate]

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
            [
                {"stash_box_endpoint": "https://stashdb.org/graphql"},
                {"stash_box_endpoint": "https://theporndb.net/graphql"},
                {"scraper_id": "gae-scene"},
            ],
        )
        self.assertEqual(searches, ["Exact Feature"])
        self.assertEqual(matches, [(tmdb_candidate, "TMDB", {"tmdb_api": True})])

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
                    "StashDB",
                    {"stash_box_endpoint": "https://stashdb.org/graphql"},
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
                    "StashDB",
                    {"stash_box_endpoint": "https://stashdb.org/graphql"},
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
                    "StashDB",
                    {"stash_box_endpoint": "https://stashdb.org/graphql"},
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
                "title": "Feature",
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
        automation.tmdb_scene_candidates = lambda _query: []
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
                        "performers": [{"name": "Performer"}],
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
                    {
                        "title": "Feature Name",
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
        }

        automation.scrape_scene(scene, "Feature Name", [])

        self.assertIn("scrapeSceneURL(url: $url)", automation.client.query)
        self.assertIn("director date production_date", automation.client.query)
        self.assertEqual(automation.client.variables, {"url": url})
        self.assertEqual(updates[0][0]["performer_ids"], ["performer-1"])
        self.assertEqual(updates[0][0]["director"], "A Director")
        self.assertEqual(updates[0][0]["date"], "2000-01-01")
        self.assertEqual(updates[0][0]["production_date"], "1999-12-31")
        self.assertEqual(updates[0][1], "scrape via GayAdultEmpire URL")
        self.assertEqual(scene["performers"], [performer])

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

    def test_single_file_run_processes_performers_linked_by_scene_scraping(self):
        scene = {
            "id": "scene-1",
            "title": "Feature Name",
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

        automation.run(filename="Feature Name")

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

    def test_organized_scenes_are_skipped_in_single_file_and_library_runs(self):
        file_path = "/data/features/Organized Feature.mp4"
        scene = {
            "id": "scene-organized",
            "title": "Organized Feature",
            "organized": True,
            "files": [{"path": file_path}],
            "performers": [],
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
        processed_scenes = []
        automation.process_scene = lambda item, *_args: processed_scenes.append(item)
        automation.process_performer = lambda _item: self.fail(
            "No Performer should be processed for an organized single-file run"
        )

        with self.assertLogs("stash_metadata_automation", level="INFO") as logs:
            automation.run(filename="Organized Feature")
            automation.run()

        self.assertEqual(processed_scenes, [])
        self.assertEqual(
            sum("Skipping 1 organized Scene(s)" in line for line in logs.output),
            2,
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

    def test_scraped_scene_group_urls_require_a_unique_exact_group_match(self):
        scene_result = {
            "groups": [
                {
                    "name": "Feature: The Sequel",
                    "urls": ["https://www.themoviedb.org/movie/123"],
                }
            ]
        }
        self.assertEqual(
            group_urls_from_scene_result(scene_result, "Feature The Sequel"),
            ["https://www.themoviedb.org/movie/123"],
        )
        scene_result["groups"].append(dict(scene_result["groups"][0]))
        self.assertEqual(group_urls_from_scene_result(scene_result, "Feature The Sequel"), [])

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

    def test_height_parser_converts_feet_and_centimeters(self):
        self.assertEqual(parse_height_cm("5 ft 10 in"), 178)
        self.assertEqual(parse_height_cm("180 cm"), 180)
        self.assertEqual(parse_height_cm("178"), 178)
        self.assertIsNone(parse_height_cm("1780"))


if __name__ == "__main__":
    unittest.main()
