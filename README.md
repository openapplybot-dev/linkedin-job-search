# OpenApplyBot LinkedIn Job Search

A small FastAPI + web UI application that accepts job-search filters and returns fresh job-board results in the OpenApplyBot v2 JSON vocabulary.

## Features

- Search LinkedIn by title, location, keywords and posting age (24 hours, 7 days, 30 days, any).
- Optional LinkedIn company IDs, Easy Apply, remote, employment type, distance and result count.
- Optional Indeed, Glassdoor, ZipRecruiter and Naukri sources.
- Newest-first results, apply/source links, source errors and raw JSON.
- API endpoint: `POST /api/search`; browser UI at `/`.

## Run locally

Python 3.10+:

```bash
python -m venv .venv
source .venv/bin/activate       # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
uvicorn app:app --reload
```

Open http://127.0.0.1:8000.

## API example

```bash
curl -X POST http://127.0.0.1:8000/api/search \
  -H 'Content-Type: application/json' \
  -d '{
    "title": "Software Engineer",
    "location": "United States",
    "keywords": "Python, FastAPI",
    "posted_within": "24h",
    "sites": ["linkedin"],
    "company_ids": [163025],
    "easy_apply": true,
    "remote": false,
    "results_per_site": 25
  }'
```

The response has `schema_version: 2`, a `search` object, a `count`, and `jobs[]` records mapped to the concepts in `openapplybot_schema_v2.sql`. It is a JSON API representation, not a direct dump of SQLite rows.

## LinkedIn filter mapping

| UI/API filter | JobSpy parameter |
|---|---|
| title + keywords | `search_term` |
| location | `location` |
| 24h / 7d / 30d | `hours_old=24/168/720` |
| company IDs | `linkedin_company_ids` |
| Easy Apply | `easy_apply` |
| remote | `is_remote` |
| employment type | `job_type` |
| result count | `results_wanted` |
| pagination | `offset` |
| description retrieval | `fetch_description` |

Your sample LinkedIn URL's `f_TPR` values map to posting-age filters: `r86400` = 24 hours, `r604800` = 7 days, and `r2592000` = 30 days. `f_C=163025` maps to the company ID filter and `f_AL=true` maps to Easy Apply. JobSpy does not expose every LinkedIn URL filter (for example, arbitrary LinkedIn geoId/filter combinations) as a parameter. This app deliberately only sends supported filters rather than pretending unsupported filters were applied.

## Important limitations

JobSpy is a third-party scraper, not an official LinkedIn API. LinkedIn may rate-limit or block automated requests; results can be incomplete, delayed or unavailable. Use modest request volumes and comply with LinkedIn's terms and applicable law. This application does not sign in to LinkedIn, bypass access controls, defeat CAPTCHAs or evade rate limits. A job appearing in search results is not proof that it remains open; verify on the employer/job-board page before applying.

## Schema

The supplied `openapplybot_schema_v2.sql` defines a normalized SQLite warehouse. This app currently emits a JSON projection using those schema concepts and preserves provider-only fields in `extra`; it does not yet populate every normalized table in that warehouse.
