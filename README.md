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

For filenames matching `({studio}) - {title} ({yyyy})`, the script extracts
those fields and uses `{title}` as the lookup query, even if the Scene has a
different title. It assigns the parsed Studio to a Scene and its feature Group
when those records do not already have a Studio, reusing a unique normalized
match or creating the Studio if needed. For other filenames it falls back to
the Stash title, then the filename stem. It only applies a unique exact-name match
(case- and punctuation-normalized). Ambiguous and unmatched results are logged
and not applied. It fills blank metadata only and merges scraper URLs with
existing URLs without duplicates. Tags returned by configured Scene and Group
scrapers are matched to existing Stash tags by name or created when missing,
then merged with existing tags on the corresponding Scene or Group. The
`feature` classification tag is added separately. The direct TMDB API
fallback does not return Stash tags.

If the cast is unresolved or Date, Production Date, or Director remains blank,
the script can use a GayAdultEmpire/GayDVD Empire Scene URL already on or
returned for the Scene with Stash's `scrapeSceneURL` operation. It links cast
only when the URL result has an exact title match; linked Performers then go
through the configured Performer provider workflow. The configured Scene
scraper and GayAdultEmpire URL fallback request Date, Production Date, and
Director, and fill those fields when the provider returns them and the
corresponding Stash fields are blank. The direct TMDB API fallback currently
maps TMDB's release date to Scene Date; it does not supply Production Date or
Director.

Stash exposes a Scene screenshot path but not whether a separate `cover_image`
is set. To ensure scraper covers are applied, each selected Scene is checked
for an exact scraper match and any returned image is written as the Scene cover.
This can replace an existing Scene cover. Group scraping still runs when the
Group front image is missing or its URLs need updating. For feature Scenes,
the exact-matched Scene cover image is also written to the linked Group's
front image so both remain identical.

For every feature Scene, the script reuses an existing linked Group, or a
unique same-name Group, before creating one. If it creates a Group, it uses the
parsed filename title when available, otherwise the Scene title or filename
stem, as the initial name before trying the Group providers.
The configured GEVI, GayAdultEmpire, and TMDB Group scrapers are URL-only, so
the script cannot discover a Group by name. It uses matching Group URLs already
stored on the Group or returned with an exact Scene match, routes each URL to
the matching provider via Stash's URL-based Group scrape operation, and tries
available providers in the requested order. Discovered URLs are merged into the
Group. Because feature Scenes and their Groups represent the same full film,
the Scene's URLs are also merged into its Group. If a provider URL is not known,
that provider is logged and skipped; add the URL to the Group in Stash and retry.
The script does not create duplicate Groups when it can identify an existing
one unambiguously.

## Provider order

The script uses only providers configured in Stash and applies unique
exact-name matches (case- and punctuation-normalized).

### Groups

1. GEVI
2. GayAdultEmpire
3. TMDB

The Group scrapers require a known URL. The workflow does not perform
name-based Group searches or implement custom scrapers.

## Scenes

1. StashDB
2. TPDB
3. GayAdultEmpire
4. TMDB direct API

## Performers

1. Waybig
2. StashDB
3. TPDB
4. GEVI

The direct TMDB Scene fallback searches by title with `include_adult=true`,
then keeps only results whose TMDB `adult` flag is `true`. When the Scene has a
Studio, each exact-title TMDB candidate must also list that Studio as a
production company (case and punctuation normalized). It applies a result only
when there is one unique exact-title match after filtering, and uses the
returned release date, overview, TMDB URL, and poster when available. The Group
TMDB scraper remains Stash-configured and URL-only. For a TMDB Scene match,
TMDB credits are used only to discover performer names; each name is looked up
via StashDB, TPDB, then GEVI. A cast name is not created or linked unless it has
an exact configured-provider match or already matches one unique local
Performer. During Performer processing, Waybig runs first and fills missing
profile fields (including stats and Details) before StashDB, TPDB, and GEVI fill
remaining blanks in order. StashDB's `remote_site_id` is saved as its Stash ID;
its `country` result maps to Stash's Country field, and GEVI's `penis_length`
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

For a scheduled daily run, scan `/data/features` first and then apply metadata:

```sh
python3 scrape_feature_metadata.py --scan-first --apply
```

Schedule that command with the host's preferred scheduler. `--limit N` limits
Scenes and, separately, up to N eligible Performers. The Performer limit is
applied after retry-state filtering and prioritizes never-attempted and
least-recently-attempted records. Add `--force-performers` to ignore retry dates
for the full-library Performer phase. A dry run consults existing state without
changing it; it does not create a state database when none exists.

To preview the full-library Performer scheduler without applying updates:

```sh
python3 scrape_feature_metadata.py --limit 1
```

This dry run processes up to one feature Scene and up to one eligible
Performer; check `skipped_recent` in the log to confirm recently attempted
Performers are filtered. Add `--force-performers` to preview bypassing retry
dates without updating Stash or state. Single-file runs and the standalone
single-Performer command deliberately bypass cooldown filtering, so use the
full-library command to test eligibility.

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

- Logs are written to `logs/metadata_automation.log` and excluded from version
  control. They can contain Performer names, record IDs, tag names, and error
  details, so review them before sharing. API keys are not intentionally logged.
- Scenes with `organized=true` are skipped in both full-library and
  single-feature runs.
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
