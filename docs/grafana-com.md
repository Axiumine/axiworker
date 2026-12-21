# Publishing the dashboards on grafana.com

**Published 2026-12-09** (organization Axiumine): [Axiworker, ID 26189](https://grafana.com/grafana/dashboards/26189) and [Axiworker: every request, ID 26190](https://grafana.com/grafana/dashboards/26190), revision 1. The public page can answer 404 for several hours after publishing (Grafana's note). For a new revision: **My dashboards**, **Settings** of the dashboard, upload the new JSON as a revision, add a revision note (see the end of each listing file).

**Other engines, published 2026-12-10:** [Axiworker (other engines), ID 26192](https://grafana.com/grafana/dashboards/26192). The first two listings got revision 2 on 2026-12-10 (new uids after the rename).

**New revisions, 2026-12-12 (release 0.8.0):** [Axiworker, ID 26189](https://grafana.com/grafana/dashboards/26189) got revision 3 (the panel "Prompts that did not fit the context", the series `bad_request` in "Upstream errors by kind" and "Rejected by reason") and [Axiworker (other engines), ID 26192](https://grafana.com/grafana/dashboards/26192) got revision 2 (the same two series). Both were uploaded with the **Upload revision** button on the public page of the listing, which only the owner of the listing sees; the files are the `grafana/dashboards/library/` files of the tag `v0.8.0`. "Axiworker: every request" did not change.

The three dashboards are published in the Grafana community library (https://grafana.com/grafana/dashboards/) from the files below. This page is the checklist for the person who uploads them, how the files were tested, and what is known about uploading by API.

| Dashboard | File to upload | Listing text | Screenshots |
|---|---|---|---|
| Axiworker (Prometheus) | `grafana/dashboards/library/axiworker.json` | `grafana/library/listing-axiworker.md` | `screenshots/axiworker/1.png` to `6.png` (demo data: row-aligned crops of the clean-room image `grafana/library/screenshots/axiworker-full.png`) |
| Axiworker: every request (PostgreSQL) | `grafana/dashboards/library/axiworker-requests.json` | `grafana/library/listing-axiworker-requests.md` | `screenshots/every-request/1.png` to `3.png` (real data; the synthetic clean-room images are `grafana/library/screenshots/axiworker-requests-top.png`, `axiworker-requests-full.png`) |
| Axiworker (other engines) (Prometheus) | `grafana/dashboards/library/axiworker-engine.json` | `grafana/library/listing-axiworker-engine.md` | `screenshots/other-engines/1.png` to `3.png` (demo data from the clean-room test, said so in the listing) |

The JSON files are the **Classic** dashboard model in the form for sharing externally: the data source is an input (`__inputs`: `DS_PROMETHEUS` or `DS_POSTGRESQL`, referenced as `${DS_...}`), `__requires` lists Grafana (12.0.0 or newer), the data source and the panel types, and there are no links to a site. The generators write them; never edit them by hand:

```
python3 grafana/make-axiworker-dashboard.py --library
python3 grafana/make-axiworker-requests-dashboard.py --library
```

## Upload (web form, by the account owner)

Grafana Labs documents publishing as a web-form task only (Grafana documentation, "Publish a community dashboard"). Nothing here needs a token, and nobody should paste a password or a token into a chat, a file or a command line.

1. Sign in at https://grafana.com with the account that owns the listing (the Axiumine organization).
2. Open **My dashboards**, then **Upload dashboard**.
3. Upload `axiworker.json`. When the form asks for metadata, copy it from `grafana/library/listing-axiworker.md`: title, short description, description (the README text), tags. Add the two screenshots of that dashboard from `grafana/library/screenshots/`, in the order given in the listing file.
4. Click **Save and Publish**. The public page can take several hours to appear and may answer 404 until then (Grafana's note); if it is still missing the next day, contact Grafana Support.
5. Repeat for `axiworker-requests.json` with `grafana/library/listing-axiworker-requests.md`.
6. Note the numeric ID of each listing (the number in `https://grafana.com/grafana/dashboards/<ID>-...`) and give both IDs to the repository maintainer, who adds them to `README.md` and `CHANGELOG.md`. A user then imports a dashboard with Dashboards, New, Import, ID, Load.

Grafana's documentation only says that after publishing the button becomes **Submit** and saves metadata changes (screenshots, logo, README). Use it for later text changes.

**Edit page, as found on 2026-12-12** (`https://grafana.com/orgs/axiumine/dashboards/<ID>/edit`): the page has two **Submit** buttons. Choosing a logo or screenshots is not enough, nothing is stored until you submit; the first **Submit** (top) saved the logo, and the one with the small icon saved the screenshots. Click both, then check with `https://grafana.com/api/dashboards/<ID>` (`hasLogo`, and the `screenshots` list with their dates). The logo is cached for an hour (`cache-control: public, max-age=3600`), so the cards can show the old picture until then. To replace screenshots, remove the old thumbnails first, then select the new files in order.

## New revision per release

1. Regenerate both library files from the tagged commit and commit them (the CI job "Dashboards regenerate clean" requires that the committed files are what the generators write).
2. Run the checks below (`validate_dashboards.py --sql`, then the clean-room test) and refresh the screenshots if panels changed.
3. Upload the new JSON as a new revision of the existing listing: open the **public page of the listing** (`https://grafana.com/grafana/dashboards/<ID>`), which shows an **Upload revision** button to the owner of the listing only; choose the file and click **Upload new revision** (done on 2026-12-12 for 0.8.0). Put the version of the Axiworker release in the revision note.

## Is there an upload API?

Not a documented one. The Grafana documentation and the community answers read in December 2026 describe the web form only; `POST /api/dashboards/db` on grafana.com (the endpoint of the Grafana server API) is rejected (`Unexpected parameter: dashboard`, `__inputs`) because it is a different API.

A community post in November 2026 reports that the site's own endpoints accept a Grafana Cloud access policy token with the `dashboards:write` scope: a multipart `POST https://grafana.com/api/dashboards/<ID>/revisions` with the JSON file in a part named `json` adds a revision to an existing listing, and a multipart `POST https://grafana.com/api/dashboards/<ID>` changes README and screenshots. **This is unofficial, was not tested here (no login was made for this work) and may change without notice.** The first upload (which creates the ID) has to use the web form. If you decide to use the revision call, keep the token out of the command line and the shell history by letting `scripts/secrets.py` (Infisical first, see `docs/quality.md`) hand it to the process through the environment, and by giving curl the header from a file descriptor instead of an argument:

```
python3 -I scripts/secrets.py run --secret GRAFANA_COM_TOKEN -- bash -c '
  curl --fail-with-body --silent --show-error \
    -H @<(printf "Authorization: Bearer %s\n" "$GRAFANA_COM_TOKEN") \
    -F "json=@grafana/dashboards/library/axiworker.json;type=application/json" \
    "https://grafana.com/api/dashboards/${DASHBOARD_ID:?set the listing ID}/revisions"'
```

Set `DASHBOARD_ID` in your shell first. `printf` is a shell built-in, so the token is in no process argument list; the secret is never printed. Store the token in Infisical as `GRAFANA_COM_TOKEN` (the machine identity needs read access to it); do not put it in `.env` unless Infisical is not configured.

## Clean-room test

`grafana/library/cleanroom/cleanroom.py` imports the library files into a throwaway Grafana, the way the import page does, and checks that every panel renders data. It builds, all on 127.0.0.1 with random ports and removes afterwards:

- PostgreSQL (server binaries from your system, own temporary directory) with `dispatcher.request_log` from `dispatcher/schema.sql` and 3,600 **synthetic** rows, and a login that can only `SELECT`;
- Prometheus (Docker) with six hours of **synthetic** history written by `promtool tsdb create-blocks-from openmetrics`, plus a scrape job against a small server in the script so the series are live (`grafana/library/cleanroom/synth.py` defines every series from the label sets of the dispatcher and the exporter; the host names are example.com names);
- Grafana (Docker, anonymous admin on loopback only), two data sources, and the import of both files with `DS_PROMETHEUS` and `DS_POSTGRESQL` mapped.

```
python3 -I grafana/library/cleanroom/cleanroom.py [--grafana-image grafana/grafana:13.2.2] [--screenshots DIR]
```

It needs docker, promtool, PostgreSQL server binaries (`--pg-bin`, default `/usr/lib/postgresql/*/bin`) and network access to pull the images once. Exit status 0 means:

1. each of the 89 panel and variable queries returned at least one value without an error through `/api/ds/query` (the variables `instance`, `client` and `queue` are resolved first, as the page does);
2. with `--screenshots`, a Playwright browser opened both dashboards in the real Grafana UI and found every panel (52 and 18) with no error indicator and no "no data" text, and wrote the PNG files.

Result on 2026-12-08: passes on Grafana 12.2.0, 13.0.15 and 13.2.2 (API check on all three, browser check on 13.2.2). The screenshots in `grafana/library/screenshots/` were taken on 13.2.2. Pass `--dashboards DIR` to test other files, for example a deliberately broken copy, to see the test fail.

What it proves and what it does not: the files import, the queries run and return data on realistic label sets and a Grafana 12 and 13 server. It does not prove that the real exporter and dispatcher produce those labels (the PromQL validator `grafana/tools/validate_dashboards.py` checks the metric names against the code), and the synthetic series are smooth waves, so the shapes in the screenshots are not measurements.

## Screenshots

The PNG files are written by the clean-room test (`--screenshots grafana/library/screenshots`): kiosk view, dark theme, 1,600 pixels wide, last six hours, synthetic data only. The `-top` files show the first rows, the `-full` files the whole dashboard. Replace them when panels change.
