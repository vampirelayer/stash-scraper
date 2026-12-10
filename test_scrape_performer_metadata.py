import unittest
from unittest.mock import MagicMock

from metadata_common import AutomationError
from scrape_performer_metadata import (
    PerformerMetadataAutomation,
    normalize_stashdb_id,
    parse_args,
    performer_stashdb_id,
    select_stashdb_candidate,
    select_performer,
)


class PerformerMetadataCliTests(unittest.TestCase):
    def test_cli_requires_one_performer_selector_and_defaults_to_dry_run(self):
        args = parse_args(["--performer-id", "3830"])
        self.assertEqual(args.performer_id, "3830")
        self.assertFalse(args.apply)
        self.assertTrue(parse_args(["--performer-name", "Alex Kof", "--apply"]).apply)
        self.assertEqual(
            parse_args(
                [
                    "--performer-id",
                    "3807",
                    "--stashdb-id",
                    "https://stashdb.org/performers/01a019f3-556a-774f-983e-e729fb7ce1f6",
                ]
            ).stashdb_id,
            "01a019f3-556a-774f-983e-e729fb7ce1f6",
        )
        with self.assertRaises(SystemExit):
            parse_args([])

    def test_create_performer_reuses_existing_record_after_duplicate_error(self):
        existing = {"id": "performer-1", "name": "Brad Benton"}

        class FakeClient:
            search = None

            def graphql(self, _query, _variables):
                raise AutomationError(
                    "Stash GraphQL error: performer with name "
                    "'Brad Benton' already exists"
                )

            def performers(self, search=None):
                self.search = search
                return [existing]

        automation = PerformerMetadataAutomation.__new__(
            PerformerMetadataAutomation
        )
        automation.client = FakeClient()
        automation.apply = True
        performers = []

        result = automation.create_performer_from_scrape(
            {"name": "Brad Benton"}, None, performers
        )

        self.assertIs(result, existing)
        self.assertEqual(automation.client.search, "Brad Benton")
        self.assertEqual(performers, [existing])

    def test_create_performer_does_not_hide_other_graphql_errors(self):
        class FakeClient:
            def graphql(self, _query, _variables):
                raise AutomationError("Stash GraphQL error: database unavailable")

        automation = PerformerMetadataAutomation.__new__(
            PerformerMetadataAutomation
        )
        automation.client = FakeClient()
        automation.apply = True

        with self.assertRaisesRegex(AutomationError, "database unavailable"):
            automation.create_performer_from_scrape(
                {"name": "Brad Benton"}, None, []
            )

    def test_stashdb_id_selects_exact_candidate_without_weakening_name_check(self):
        desired = {
            "name": "Anthony Cox",
            "remote_site_id": "01a019f3-556a-774f-983e-e729fb7ce1f6",
            "country": "US",
        }
        duplicate = {
            "name": "Anthony Cox",
            "remote_site_id": "019bb11b-b650-7589-acb9-9f69e7c2bd0a",
        }

        selected, status = select_stashdb_candidate(
            [duplicate, desired], desired["remote_site_id"]
        )

        self.assertIs(selected, desired)
        self.assertEqual(status, "id_exact")
        selected, status = select_stashdb_candidate(
            [{**desired, "name": "Anthony Cox (trim)"}], desired["remote_site_id"]
        )
        self.assertEqual(selected["name"], "Anthony Cox (trim)")
        self.assertEqual(status, "id_exact")

    def test_stashdb_id_can_be_read_from_a_saved_profile_url_or_stash_id(self):
        expected = "01a019f3-556a-774f-983e-e729fb7ce1f6"
        self.assertEqual(
            performer_stashdb_id(
                {
                    "urls": [
                        f"https://stashdb.org/performers/{expected}",
                    ]
                }
            ),
            expected,
        )
        self.assertEqual(
            performer_stashdb_id(
                {
                    "stash_ids": [
                        {
                            "endpoint": "https://stashdb.org/graphql",
                            "stash_id": expected,
                        }
                    ]
                }
            ),
            expected,
        )
        self.assertEqual(
            normalize_stashdb_id(expected.upper()),
            expected,
        )

    def test_ambiguous_stashdb_match_skips_tpdb_and_falls_back_to_gevi(self):
        automation = PerformerMetadataAutomation.__new__(PerformerMetadataAutomation)
        providers = [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
            ("TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
            ("GEVI", {"scraper_id": "gevi-performer"}),
        ]
        calls = []
        candidates_by_provider = {
            "StashDB": [
                {"name": "Anthony Cox", "remote_site_id": "stash-1"},
                {"name": "Anthony Cox", "remote_site_id": "stash-2"},
            ],
            "TPDB": [{"name": "Anthony Cox", "details": "Must not be used"}],
            "GEVI": [],
        }
        automation.apply = False
        automation.performer_providers = lambda: providers
        automation.process_waybig_profile = lambda _performer: None
        profile_calls = []
        updates = []

        def scrape(_name, source, _kind):
            provider = next(
                name
                for name, configured_source in providers
                if source == configured_source
            )
            calls.append(provider)
            return candidates_by_provider[provider]

        automation.scrape_candidates = scrape
        automation.performer_provider_profile = lambda provider, candidate: (
            profile_calls.append((provider, candidate))
            or {"name": "Anthony Cox", "details": "GEVI details"}
        )
        automation.performer_update_from_scrape = lambda _performer, scraped, source_endpoint: (
            updates.append((scraped, source_endpoint)) or True
        )

        automation.process_performer(
            {
                "id": "3807",
                "name": "Anthony Cox",
                "stash_ids": [],
                "urls": ["https://gayeroticvideoindex.com/performer/123"],
                "details": "",
            }
        )

        self.assertEqual(calls, ["StashDB", "GEVI"])
        self.assertEqual(
            profile_calls,
            [
                (
                    "GEVI",
                    {"urls": ["https://gayeroticvideoindex.com/performer/123"]},
                )
            ],
        )
        self.assertEqual(updates[0][0]["details"], "GEVI details")

    def test_gevi_name_scrape_error_falls_back_to_saved_profile_url(self):
        automation = PerformerMetadataAutomation.__new__(PerformerMetadataAutomation)
        providers = [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
            ("TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
            ("GEVI", {"scraper_id": "gevi-performer"}),
        ]
        automation.apply = False
        automation._scrape_had_errors = False
        automation.performer_providers = lambda: providers
        automation.process_waybig_profile = lambda _performer: None
        profile_calls = []
        updates = []

        def scrape(name, source, _kind):
            if source.get("scraper_id") == "gevi-performer":
                raise AutomationError(
                    "Stash GraphQL error: scraper script error: exit status 69"
                )
            return []

        automation.scrape_candidates = scrape

        def provider_profile(provider, candidate):
            profile_calls.append((provider, candidate))
            return {"name": "Anthony Cox", "details": "GEVI profile details"}

        automation.performer_provider_profile = provider_profile
        automation.performer_update_from_scrape = lambda _performer, scraped, source_endpoint: (
            updates.append((scraped, source_endpoint)) or True
        )

        automation.process_performer(
            {
                "id": "3807",
                "name": "Anthony Cox",
                "stash_ids": [],
                "urls": ["https://gayeroticvideoindex.com/performer/123"],
                "details": "",
            }
        )

        self.assertEqual(
            profile_calls,
            [
                (
                    "GEVI",
                    {"urls": ["https://gayeroticvideoindex.com/performer/123"]},
                )
            ],
        )
        self.assertEqual(updates[0][0]["details"], "GEVI profile details")
        self.assertTrue(automation._scrape_had_errors)

    def test_satisfied_performer_still_checks_waybig_first_and_skips_other_providers(self):
        automation = PerformerMetadataAutomation.__new__(PerformerMetadataAutomation)
        providers = [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
            ("TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
            ("GEVI", {"scraper_id": "gevi-performer"}),
        ]
        calls = []
        automation.apply = False
        automation._scrape_had_errors = False
        automation.performer_providers = lambda: providers
        automation.process_waybig_profile = lambda _performer: calls.append("Waybig")
        automation.scrape_candidates = lambda _name, _source, _kind: calls.append(
            "unexpected provider search"
        ) or []
        performer = {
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
                {
                    "endpoint": "https://theporndb.net/graphql",
                    "stash_id": "tpdb-42",
                },
            ],
        }

        automation.process_performer(performer)

        self.assertEqual(calls, ["Waybig"])

    def test_missing_stash_ids_are_searched_while_satisfied_gevi_is_skipped(self):
        automation = PerformerMetadataAutomation.__new__(PerformerMetadataAutomation)
        providers = [
            ("StashDB", {"stash_box_endpoint": "https://stashdb.org/graphql"}),
            ("TPDB", {"stash_box_endpoint": "https://theporndb.net/graphql"}),
            ("GEVI", {"scraper_id": "gevi-performer"}),
        ]
        searches = []
        automation.apply = False
        automation._scrape_had_errors = False
        automation.performer_providers = lambda: providers
        automation.process_waybig_profile = lambda _performer: None
        automation.scrape_candidates = lambda _name, source, _kind: (
            searches.append(source)
            or [{"name": "Complete Performer", "remote_site_id": "provider-id"}]
        )
        automation.performer_update_from_scrape = lambda *_args, **_kwargs: False
        performer = {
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
            "stash_ids": [],
        }

        automation.process_performer(performer)

        self.assertEqual(
            searches,
            [
                {"stash_box_endpoint": "https://stashdb.org/graphql"},
                {"stash_box_endpoint": "https://theporndb.net/graphql"},
            ],
        )

    def test_performer_image_url_is_sent_to_stash_and_metadata_retries_without_it(self):
        image_url = "https://gayeroticvideoindex.com/images/caesar.jpg"

        class FakeClient:
            def __init__(self):
                self.inputs = []

            def performer_has_valid_image(self, _performer):
                return False

            def graphql(self, _query, variables):
                input_data = variables["input"]
                self.inputs.append(dict(input_data))
                if "image" in input_data:
                    raise AutomationError("Stash could not fetch image")
                return {"performerUpdate": {"id": input_data["id"]}}

        automation = PerformerMetadataAutomation.__new__(PerformerMetadataAutomation)
        automation.client = FakeClient()
        automation.apply = True
        performer = {
            "id": "3808",
            "name": "Caesar",
            "image_path": "",
            "details": "",
            "urls": [],
            "alias_list": [],
            "stash_ids": [],
        }

        with self.assertLogs("stash_metadata_automation", level="ERROR"):
            updated = automation.performer_update_from_scrape(
                performer,
                {
                    "name": "Caesar",
                    "details": "Profile details",
                    "image": image_url,
                },
                source_endpoint=None,
            )

        self.assertTrue(updated)
        self.assertEqual(automation.client.inputs[0]["image"], image_url)
        self.assertNotIn("image", automation.client.inputs[1])
        self.assertEqual(performer["details"], "Profile details")
        self.assertNotEqual(performer["image_path"], "pending")

    def test_standalone_configuration_requires_only_performer_integrations(self):
        client = MagicMock()
        client.graphql.side_effect = [
            {
                "listScrapers": [
                    {"id": "waybig", "name": "Waybig"},
                    {"id": "gevi", "name": "GEVI"},
                ]
            },
            {
                "configuration": {
                    "general": {
                        "stashBoxes": [
                            {"endpoint": "https://stashdb.org/graphql"},
                            {"endpoint": "https://theporndb.net/graphql"},
                        ]
                    }
                }
            },
        ]

        automation = PerformerMetadataAutomation(client)

        self.assertEqual(
            [provider for provider, _source in automation.performer_providers()],
            ["StashDB", "TPDB", "GEVI"],
        )
        self.assertEqual(client.graphql.call_count, 2)

    def test_performer_id_selection_does_not_fetch_the_full_library(self):
        client = MagicMock()
        performer = {"id": "3830", "name": "Alex Kof"}
        client.performer_by_id.return_value = performer

        result = select_performer(client, "3830", None)

        self.assertIs(result, performer)
        client.performer_by_id.assert_called_once_with("3830")
        client.performers.assert_not_called()

    def test_name_selection_requires_one_exact_normalized_match(self):
        client = MagicMock()
        client.performers.return_value = [
            {"id": "1", "name": "Alex Kof"},
            {"id": "2", "name": "Alex Koff"},
        ]

        result = select_performer(client, None, "alex-kof")

        self.assertEqual(result["id"], "1")
        client.performers.assert_called_once_with(search="alex-kof")

        client.performers.return_value.append({"id": "3", "name": "Alex Kof"})
        with self.assertRaisesRegex(AutomationError, "is ambiguous"):
            select_performer(client, None, "Alex Kof")

