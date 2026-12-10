# Stash Library Metadata Automation

Use Stash's configured integrations to fill missing metadata for feature
Scenes, Groups, and Performers. Scenes have a direct TMDB API fallback filtered
to adult results.

## Requirements

- Python 3.10+; there are no third-party Python package dependencies.
- Keep the shared `metadata_common.py` module alongside the scripts; both
  entry points import it for Stash API and common helper functions.
- A Stash API key and URL in the local `.env` file:
  - `STASH_URL`
  - `STASH_API_KEY`
- `TMDB_API_KEY` in `.env` for the direct Scene fallback outside Stash, as the TMDB scraper configured in Stash does not support quering by Scene Name.
- The required scrapers and Stash-boxes configured in Stash. Run the
  configuration check before processing. If an integration is missing, the
  script stops and names what to configure manually.

Keep all API keys and sensitive values in `.env`, not in source, command-line
arguments, logs, or committed documentation. `.env` is listed in
[`.gitignore`](./.gitignore). Stash-native provider credentials remain in
Stash if required by those integrations; script credentials are read from
`.env`.

## Media mapping and processing as full features

Full feature films are regarded as a Stash Scene object, named in the format "(Studio) - (Title) (Production Year)". e.g. "(Mustang Studios) - Night Watch 2 (1995)".
For a feature film to be visualised properly in Stash i.e. vertical poster, an additional Stash Group with the name set as the film title will be created automatically.

## Media mapping and processing as individual scenes

TODO

| Stash-visible file path | Scene tag | Group behavior                                                                 |
| ----------------------- | --------- | ---------------------------------------------------------------------------- |
| `/data/features`        | `feature` | Reuse or create an unambiguous corresponding Group, link it, and scrape it   |

For filenames matching `({studio}) - {title}` with an optional trailing
`({yyyy})`, the script extracts those fields and uses `{title}` as the lookup
query, even if the Scene has a different title. It assigns the parsed Studio to
a Scene and its feature Group when those records do not already have a Studio,
preferring a unique literal name match before a configured Studio-equivalence
match, or creating the Studio if needed. For other filenames it falls back to
the Stash title, then the filename stem. Before searching or matching Scene and
Group titles, a terminal `Part N` is normalized to `N`; `Title Part 2` and
`Title 2` are equivalent. A trailing `1` is also removed, so `Title Part 1`,
`Title 1`, and `Title` are equivalent, and `Buckleroos 1` is treated as
`Buckleroos`. Leading `The` and trailing `, The` are also equivalent. Matches
must remain unique after normalization; ambiguous and unmatched results are
logged and not applied. It
fills blank metadata only and merges scraper URLs with
existing URLs without duplicates. Tags returned by configured Scene and Group
scrapers are matched to existing Stash tags by name or alias, or created when
missing, then merged with existing tags on the corresponding Scene or Group. The
`feature` classification tag is added separately. The direct TMDB API
fallback does not return Stash tags.
Scene URL scrapes also return and merge Scene tags. Group URL scrapes fill
missing duration and front/back images when the provider supplies them. Scraped
timestamps are converted to Stash duration in seconds; images are downloaded
and sent to Stash during `--apply`.

Additional Scene and Group title equivalences, and Studio-name equivalences,
can be configured in [title_equivalences.json](./title_equivalences.json). Add
each equivalence set as an array of two or more names:

```json
{
  "equivalences": [
    ["Vivid Man", "Vivid Man Video"]
  ]
}
```

Names within a set are interchangeable after case and punctuation
normalization. For example, `Vivid Man` also matches `Vivid Man Video` as a
filename-derived Studio and as a TMDB production company. Overlapping sets are
combined transitively. Rules apply to Scene and Group title matching and Studio
matching, but not Performer names. If a rule causes multiple candidates to
match, the script reports ambiguity and does not choose one. The file is read
on each run; a missing file means no additional equivalences.

Title matching also normalizes valid standalone Roman numeral tokens to their
Arabic numeral equivalents, so `Spokes II` matches `Spokes 2`.

Titles containing a spaced hyphen are searched as a main title and subtitle.
Both parts are searched. A candidate may match the full title or the main
title; a full-title match is preferred, and a subtitle-only match is not enough
to select it. Catalog titles may use `:` where filenames use a spaced hyphen;
matching compares both components and normalizes leading `The` and numbered
`Part N` forms. Ampersands and the word `and` are treated as equivalent during
title matching. Scene URLs use the same full-title-first matching.

For a GayAdultEmpire title match with a known GayAdultEmpire URL, the script
also uses Stash's `scrapeSceneURL` operation to retrieve the page's full cast,
even if the name-based match already returned Performers or the Scene has
existing links. Any GayAdultEmpire Scene URL already stored on the Scene is
also tried if name search has no exact match; URL-scraped metadata and cast are
used only when that result matches the Scene title using the title normalization
described above.
GayAdultEmpire name searches can return broad title lists. The script searches
the configured VOD catalog and the GayDVDEmpire DVD catalog by film title,
combines duplicate product results, and uses Studio metadata to disambiguate
candidates. A parenthetical Studio suffix in a listing title is treated as
listing metadata, not part of the title, only when it matches the filename
Studio or a configured Studio equivalent. Candidate detail pages are checked
when needed. It selects a candidate only when Studio metadata identifies one
unambiguous match; a single Studio match is not blocked by other exact-title
candidates with missing Studio metadata. Multiple Studio matches remain
ambiguous. GAE matching does not use year.
For other cases, the URL
fallback runs when cast is unresolved or Date, Production Date, or Director is
blank. Linked Performers then go through the configured Performer provider
workflow. The configured Scene scraper and GayAdultEmpire URL scrape request
Date, Production Date, and Director, and fill those fields when the provider
returns them and the corresponding Stash fields are blank. The direct TMDB API
fallback currently maps TMDB's release date to Scene Date; it does not supply
Production Date or Director.

An exact GayAdultEmpire feature match resolves its full returned cast even when
the Scene already has linked Performers; existing links are retained and
additional cast members are resolved using the configured Performer workflow.

Stash exposes a Scene screenshot path but not whether a separate `cover_image`
is set. To ensure scraper covers are applied, each selected Scene is checked
for a title-matched scraper result and any returned image is written as the
Scene cover. This can replace an existing Scene cover. When a GayAdultEmpire
detail-page URL returns an image, that image takes precedence over the lower
quality image from its search listing; the listing image remains the fallback
when the URL scrape has no image. Group scraping still runs when the Group
front image is missing or its URLs need updating. For feature Scenes, the
matched Scene cover image is also written to the linked Group's front image so
both remain identical.

For every feature Scene, the script reuses an existing linked Group, or a
uniquely title-matched Group, before creating one. If it creates a Group, it uses the
parsed filename title when available, otherwise the Scene title or filename
stem, as the initial name before trying the Group providers.
The configured GEVI, GayAdultEmpire, and TMDB Group scrapers are URL-only, so
the script cannot discover a Group by name. It uses matching Group URLs already
stored on the Group or returned with a title-matched Scene result, routes each URL to
the matching provider via Stash's URL-based Group scrape operation, and tries
available providers in the requested order. Discovered URLs are merged into the
Group. Because feature Scenes and their Groups represent the same full film,
the Scene's URLs are also merged into its Group. If a provider URL is not known,
that provider is logged and skipped; add the URL to the Group in Stash and retry.
The script does not create duplicate Groups when it can identify an existing
one unambiguously.

## Provider order

The script uses only providers configured in Stash. Performer matches are
unique exact-name matches; Scene and Group matches use unique normalized title
matches, including any equivalences configured in
[title_equivalences.json](./title_equivalences.json).

### Groups

1. GEVI
2. GayAdultEmpire
3. TMDB
4. TPDB, if Stash has a TPDB/ThePornDB Group scraper configured and a matching
   `/movies/` URL is available

Group scraping requires a known URL. TPDB Group URLs are limited to
`theporndb.net` or `theporndb.com` `/movies/` pages. A URL may be discovered in
the title-matched Scene result's Group data or saved on the Group in Stash.
The TPDB Stash-box used for Scene scraping does not by itself enable TPDB Group
scraping. If Stash has no TPDB/ThePornDB Group scraper configured, the script
logs a warning and preserves the URL without attempting a custom scraper. The
workflow does not perform name-based Group searches.

## Scenes

1. GayAdultEmpire
2. TMDB direct API

StashDB and TPDB Scene-box providers are commented out for feature Scenes
because their catalogs are scene-focused. This workflow will not discover or
add StashDB IDs for feature Scenes. The optional TPDB Group scraper remains
available for known `/movies/` URLs.

## Performers

1. Waybig
2. StashDB
3. TPDB
4. GEVI

The direct TMDB Scene fallback searches by title with `include_adult=true`,
then keeps only results whose TMDB `adult` flag is `true`. When the Scene has a
Studio, each title-matching TMDB candidate must also list that Studio as a
production company (case and punctuation normalized). It applies a result only
when there is one unique title match after filtering, and uses the returned
release date, overview, TMDB URL, and poster when available. The Group
TMDB scraper remains Stash-configured and URL-only. For a TMDB Scene match,
TMDB credits are used only to discover performer names; each name is looked up
via StashDB, TPDB, then GEVI. A cast name is not created or linked unless it has
an exact configured-provider match or already matches one unique local
Performer. If normalized names collide, a unique literal name match takes
precedence; unresolved collisions are logged with candidate names and IDs.
Scene provider searches receive the normalized title before candidate matching.
For TMDB, a known Studio's production-company check is applied only to candidates
whose title matches after this same normalization.
If GAE has no exact name match, TMDB credits may discover cast even when the
Scene already has linked Performers, but they are used only when an
equivalent-title GAE URL scrape did not return cast. When GAE supplies cast, it
takes precedence over TMDB; existing local Performer links are retained and
safely matched GAE cast members are added.
During Performer processing, Waybig runs first and fills missing profile fields
(including stats and Details) before StashDB, TPDB, and GEVI fill remaining
blanks in order. StashDB's `remote_site_id` is saved as its Stash ID; its
`country` result maps to Stash's Country field, and GEVI's `penis_length`
result maps to Penis Length.

Stash's configured Performer scraper does not expose Movie Count or Episode
Count on candidate results. If StashDB returns multiple exact-name matches and
there is no saved StashDB ID/profile URL to disambiguate them, the script skips
TPDB for that Performer and falls back directly to GEVI rather than choosing an
unverified StashDB entry. If GEVI's name search has no exact match, an existing
GEVI profile URL on the Performer is used through Stash's URL scraper.

Waybig's image replaces the current Performer image when first imported. A
saved Waybig URL prevents reapplying the headshot, but Stash's URL scraper still
reads that profile first to fill any missing fields. Existing values are never
overwritten by later providers. GEVI name matches are expanded through Stash's
URL-based Performer scraper before applying profile fields. Full-library and
single-file runs use the same provider order for linked Performers, including
Performers that already have a StashDB ID.

Full-library Performer processing uses the local SQLite database
`state/performer_scrape_state.sqlite`. Complete Performers are eligible again
after 90 days; incomplete Performers (including those still missing metadata
after a no-match) after 7 days; and attempts with errors after 24 hours.
Completion requires a name, all mapped scalar profile fields, a non-default
image, and both StashDB and TPDB IDs. Changes to tracked profile data, URLs,
Stash IDs, or the image make a Performer eligible immediately. The state also
records the last attempt and Waybig headshot outcome. The database is created
or updated only by `--apply` runs and is excluded from version control.

## Usage

Start with a read-only configuration/API check:

```sh
python3 scrape_feature_metadata.py --check-config
```

Test one feature in dry-run mode. Specify its Stash-visible filename without
the extension. Replace this example with the exact filename in your library:

```sh
python3 scrape_feature_metadata.py --file "(Studio Name) - Feature Title (2000)"
```

Review the log, then explicitly apply that one-file run:

```sh
python3 scrape_feature_metadata.py --file "(Studio Name) - Feature Title (2000)" --apply
```

Dry-run the full library:

```sh
python3 scrape_feature_metadata.py
```

By default, the script skips feature Scenes with an existing title and those
marked Organized. To retry only Scenes whose title is blank, including
Organized Scenes, use:

```sh
python3 scrape_feature_metadata.py --missing-title-only
```

Add `--apply` to save those updates.

For a scheduled daily run, scan `/data/features` first and then apply metadata:

```sh
python3 scrape_feature_metadata.py --scan-first --apply
```

Schedule that command with the host's preferred scheduler. `--limit N` limits
Scenes and, separately, up to N eligible Performers. The Performer limit is
applied after retry-state filtering and prioritizes never-attempted and
least-recently-attempted records. Add `--force-performers` to ignore retry dates
for full-library and single-file runs. A dry run consults existing state without
changing it; it does not create a state database when none exists.

To preview the full-library Performer scheduler without applying updates:

```sh
python3 scrape_feature_metadata.py --limit 1
```

This dry run processes up to one feature Scene and up to one eligible
Performer; check `skipped_recent` in the log to confirm recently attempted
Performers are filtered. Add `--force-performers` to preview bypassing retry
dates without updating Stash or state. Single-file runs and the standalone
single-Performer command differ: single-file runs honor cooldown filtering,
while the standalone command processes its requested Performer directly.

Test a single Performer independently. The default is dry-run; `--apply` is
required to update Stash. Use a Stash Performer ID to avoid ambiguity, or use
an exact unique name. This standalone command processes that Performer directly
and does not use the full-library cooldown filter:

```sh
python3 scrape_performer_metadata.py --performer-id 3830
python3 scrape_performer_metadata.py --performer-name "Alex Kof"
python3 scrape_performer_metadata.py --performer-id 3830 --apply
```

Review the dry-run log before using `--apply`. An applied standalone run updates
Stash and records that Performer in the persistent state database.

The standalone Performer command validates only the Waybig, StashDB, TPDB, and
GEVI Performer integrations; it does not require the Scene/Group scrapers or
TMDB API key. A dry run does not change the persistent state. If StashDB
returns multiple exact-name results, provide the intended StashDB UUID or
profile URL to disambiguate:

```sh
python3 scrape_performer_metadata.py --performer-id 3807 --stashdb-id "https://stashdb.org/performers/01a019f3-556a-774f-983e-e729fb7ce1f6"
```

For scheduled processing, save the StashDB profile URL on the local Performer;
the script will use its ID to resolve otherwise-ambiguous name results.

## Logging and safety

- All log messages are written to `logs/metadata_automation.log`. Warnings and
  errors are also written to `logs/metadata_automation_warnings_errors.log`;
  both files are excluded from version control. The logs can contain Performer
  names, Scene filenames, record IDs, tag names, and error details, so review
  them before sharing. API keys are not intentionally logged.
- Scenes with an existing title are skipped in all runs. Scenes with
  `organized=true` are also skipped by default; `--missing-title-only` selects
  blank-title Scenes regardless of Organized status.
- The script never sets or clears the Organized flag.
- Existing metadata is not overwritten. URLs and aliases are merged.
- Automatic updates require a unique exact-name match. Errors, no matches, and
  ambiguous results are recorded rather than silently treated as success.
- A scraper match can still be incorrect despite an exact name. Review the
  one-file run and the log before enabling scheduled updates.

## New-entry submissions

Stash supports explicit StashDB draft submission for Scenes and Performers.
These commands require `--confirm-submit` and refuse records that already have
a StashDB ID:

```sh
python3 scrape_feature_metadata.py --submit-stashdb-scene-draft SCENE_ID --confirm-submit
python3 scrape_feature_metadata.py --submit-stashdb-performer-draft PERFORMER_ID --confirm-submit
```

Stash has no Group-draft submission operation, and TMDB submissions are not
available through its normal API. For a Group without a TMDB movie URL, prepare
a JSON packet for manual submission on TMDB:

```sh
python3 scrape_feature_metadata.py --prepare-tmdb-group GROUP_ID
```

The packet is written under `output/`, which is excluded from version control.
This command prepares information only; it does not submit anything to TMDB.

## Existing files

[`archive/README.md`](./archive/README.md) documents older scripts and
experiments. It is historical documentation, not the specification for this
automation.
