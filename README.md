# OpenApplyBot Job Search & Warehouse

FastAPI + JobSpy application that searches supported public job-board results, stores every returned source field, and writes normalized records into the OpenApplyBot SQLite warehouse v2.

## What it does

- Searches LinkedIn, Indeed, Glassdoor, ZipRecruiter, Naukri, SEEK, Bayt, BDJobs, HelloWork and Google Jobs where supported by the installed JobSpy release.
- Filters by title, keywords, location, posting age, LinkedIn company IDs, Easy Apply, remote status and employment type.
- Fetches full descriptions where the source and JobSpy adapter expose them.
- Saves normalized jobs, companies, listings, locations, employment types, compensation, job text, observations, raw JSON payloads, field evidence, events and full-text search projections.
- Upserts by stable source/listing identity to avoid duplicate listings across repeated searches.
- Includes API pagination and a **See more jobs** button in the browser UI.
- Exposes persisted database browsing and collection statistics.

## Run locally

Python 3.10+ and SQLite 3.38+ with JSON1 and FTS5 are required.

On Debian/Ubuntu, use a virtual environment (do not install into the externally-managed system Python):

\`\`\`bash
sudo apt update
sudo apt install -y python3-full python3-venv git
git clone https://github.com/openapplybot-dev/linkedin-job-search.git
cd linkedin-job-search
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m uvicorn app:app --reload
\`\`\`

Open http://127.0.0.1:8000. The SQLite database is created automatically as \`openapplybot.sqlite3\` on first startup. The schema file is \`openapplybot_schema_v2.sql\`.

Optional environment variables:

- \`OPENAPPLYBOT_DB\`: database file path.
- \`OPENAPPLYBOT_SCHEMA\`: schema SQL path.
- \`LOG_LEVEL\`: logging level (default \`INFO\`).

## API

### Search and ingest a page

\`POST /api/search\`

\`\`\`json
{
  "title": "Software Engineer",
  "location": "Pune, India",
  "keywords": "Python, FastAPI",
  "posted_within": "7d",
  "sites": ["linkedin", "naukri"],
  "company_ids": [],
  "easy_apply": null,
  "remote": null,
  "job_type": "fulltime",
  "page_size": 25,
  "offset": 0,
  "country_indeed": "india",
  "fetch_description": true
}
\`\`\`

To load the next page, send the same filters with \`offset\` set to the returned \`pagination.next_offset\`. Each selected provider receives the same offset and page size. \`has_more\` is estimated per provider: a full page suggests more results; a short page is marked \`exhausted_uncounted\` because most boards do not expose a reliable total. Provider result caps, such as LinkedIn's endpoint cap, still apply.

The response includes:
- \`jobs[]\` with normalized fields and the full \`raw_source_data\` record returned by JobSpy.
- \`pagination\` with offset, page size, next offset, per-source counts, run IDs and exhaustion state.
- \`source_errors\` and \`source_warnings\` so partial provider failures are visible.
- Database persistence status.

### Read saved jobs

- \`GET /api/jobs?limit=25&offset=0\`
- \`GET /api/stats\`
- \`GET /health\`

## Database design

The included schema is the supplied OpenApplyBot universal job warehouse v2. The app writes to its normalized tables, including \`companies\`, \`company_identifiers\`, \`sources\`, \`scrape_runs\`, \`source_checkpoints\`, \`jobs\`, \`job_listings\`, \`payloads\`, \`observations\`, \`field_evidence\`, \`job_texts\`, \`locations\`, \`job_locations\`, \`job_employment_types\`, \`compensation\`, \`job_events\` and \`job_search\`. FTS5 triggers maintain \`job_fts\`.

The original provider row is stored in \`payloads\` and returned as \`raw_source_data\`, so fields not yet mapped into dedicated normalized columns are not discarded. Missing values remain NULL/not-exposed rather than being guessed. The warehouse is designed to retain observation history.

## LinkedIn filters

- 24 hours / 7 days / 30 days map to JobSpy \`hours_old=24/168/720\`.
- Company IDs map to \`linkedin_company_ids\`.
- Easy Apply maps to \`easy_apply\`.
- Remote maps to \`is_remote\`.
- Employment type maps to \`job_type\`.
- Pagination maps to \`offset\` and \`results_wanted\`.

JobSpy supports only the filters its public adapter exposes. Arbitrary LinkedIn URL filters (for example every geoId, salary, experience, date, or workplace facet) are not automatically supported. The API does not claim unsupported filters were applied.

## Important limitations

This is a third-party job-board scraper, not an official LinkedIn API. It cannot guarantee every job on LinkedIn or any other board, nor every detail hidden behind login or not exposed in search/detail pages. Results may be ranked, capped, delayed, rate-limited or unavailable. A page being short does not prove that the provider has no more jobs; pagination metadata therefore distinguishes estimated exhaustion from a verified total.

Use reasonable request volumes and comply with each provider's terms and applicable law. This app does not log in to LinkedIn, bypass access controls, defeat CAPTCHAs or evade rate limits. Verify availability and application instructions on the employer's original listing before applying.
