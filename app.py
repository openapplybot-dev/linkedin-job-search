"""OpenApplyBot job collection API.

Stores normalized records and the complete provider row in the v2 SQLite warehouse.
Uses public job-board search endpoints via JobSpy; it does not log in, bypass access
controls, defeat CAPTCHAs, or evade rate limits.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator

try:
    from jobspy import scrape_jobs
except ImportError:
    scrape_jobs = None

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("OPENAPPLYBOT_DB", BASE_DIR / "openapplybot.sqlite3"))
SCHEMA_PATH = Path(os.getenv("OPENAPPLYBOT_SCHEMA", BASE_DIR / "openapplybot_schema_v2.sql"))
LOCK = threading.RLock()
LOG = logging.getLogger("openapplybot")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

app = FastAPI(title="OpenApplyBot Job Search", version="2.0.0")
POSTED_HOURS = {"24h": 24, "7d": 168, "30d": 720, "any": None}
SITE_HOME = {
    "linkedin": "https://www.linkedin.com/jobs/",
    "indeed": "https://www.indeed.com/",
    "glassdoor": "https://www.glassdoor.com/Job/",
    "zip_recruiter": "https://www.ziprecruiter.com/jobs/",
    "naukri": "https://www.naukri.com/",
    "seek": "https://www.seek.com.au/",
    "bayt": "https://www.bayt.com/",
    "bdjobs": "https://www.bdjobs.com/",
    "hellowork": "https://www.hellowork.com/",
    "google": "https://www.google.com/search?ibp=htl;jobs",
}
ALLOWED_SITES = Literal["linkedin", "indeed", "glassdoor", "zip_recruiter", "naukri", "seek", "bayt", "bdjobs", "hellowork", "google"]


class SearchRequest(BaseModel):
    title: str = Field(min_length=2, max_length=160)
    location: str = Field(min_length=2, max_length=160)
    keywords: str | None = Field(default=None, max_length=500)
    posted_within: Literal["24h", "7d", "30d", "any"] = "24h"
    company_ids: list[int] = Field(default_factory=list, max_length=25)
    easy_apply: bool | None = None
    job_type: Literal["fulltime", "parttime", "contract", "temporary", "internship", "perdiem", "other", "volunteer"] | None = None
    remote: bool | None = None
    distance_miles: int = Field(default=50, ge=1, le=500)
    page_size: int = Field(default=25, ge=1, le=100)
    sites: list[ALLOWED_SITES] = Field(default_factory=lambda: ["linkedin"])
    country_indeed: str = Field(default="india", min_length=2, max_length=80)
    offset: int = Field(default=0, ge=0, le=900)
    fetch_description: bool = True
    description_format: Literal["markdown", "html", "plain"] = "markdown"

    @field_validator("company_ids")
    @classmethod
    def positive_company_ids(cls, values):
        if any(v <= 0 for v in values):
            raise ValueError("Company IDs must be positive integers")
        return list(dict.fromkeys(values))

    @field_validator("sites")
    @classmethod
    def unique_sites(cls, values):
        if not values:
            raise ValueError("Select at least one job source")
        return list(dict.fromkeys(values))


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_default(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):
        return value.item()
    return str(value)


def clean(value):
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [clean(v) for v in value]
    return str(value)


def stable_id(prefix: str, value: str) -> str:
    return prefix + "_" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def normalized_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def canonical_url(value):
    if not value:
        return None
    try:
        parts = urlsplit(str(value).strip())
        if not parts.scheme or not parts.netloc:
            return str(value).strip()
        host = parts.netloc.lower().removeprefix("www.")
        path = parts.path.rstrip("/")
        return urlunsplit((parts.scheme.lower(), host, path, "", ""))
    except Exception:
        return str(value).strip()


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    return con


def init_db():
    if not SCHEMA_PATH.exists():
        raise RuntimeError(f"Database schema file not found: {SCHEMA_PATH}")
    with LOCK:
        con = connect()
        try:
            exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchone()
            if not exists:
                con.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            version = con.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            if version != 2:
                raise RuntimeError(f"Expected warehouse schema v2; found {version}")
        finally:
            con.close()


@app.on_event("startup")
def startup():
    init_db()


def row_value(row: dict, *keys):
    for key in keys:
        if key in row:
            value = clean(row.get(key))
            if value is not None and value != "":
                return value
    return None


def location_data(row):
    raw = row_value(row, "location", "city")
    if isinstance(raw, dict):
        city = raw.get("city") or raw.get("locality")
        region = raw.get("state") or raw.get("region")
        country = raw.get("country")
        postal = raw.get("postal_code") or raw.get("postalCode")
        label = ", ".join(str(x) for x in (city, region, country) if x)
        return label or json.dumps(raw, ensure_ascii=False), city, region, country if isinstance(country, str) and len(country) == 2 else None, postal
    return (str(raw) if raw is not None else None), None, None, None, None


def safe_int(value):
    try:
        return int(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None


def map_work_mode(row):
    remote = row_value(row, "is_remote")
    label = str(row_value(row, "work_from_home_type", "work_mode") or "").casefold()
    if remote is True or "remote" in label:
        return "remote"
    if "hybrid" in label:
        return "hybrid"
    if "on-site" in label or "onsite" in label:
        return "onsite"
    return None


def map_apply_kind(url, site):
    if not url:
        return "unknown"
    host = urlsplit(str(url)).netloc.casefold()
    if "linkedin.com" in host or "indeed." in host or "glassdoor." in host:
        return "board"
    if any(x in host for x in ("workday", "greenhouse", "lever", "ashby", "smartrecruiters", "icims")):
        return "ats"
    return "external"


def parse_posted(row):
    value = row_value(row, "date_posted", "posted_at")
    if not value:
        return None
    text = str(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text + "T00:00:00+00:00"
    return text


def save_record(con, site: str, row: dict, run_id: int, observed_at: str):
    """Idempotently upsert one listing and all normalized fields in one transaction."""
    row = {str(k): clean(v) for k, v in row.items()}
    title = str(row_value(row, "title") or "Untitled").strip()
    company_name = row_value(row, "company", "company_name")
    location_label, location_city, location_region, location_country_code, location_postal = location_data(row)
    source_url = row_value(row, "job_url", "job_url_direct")
    apply_url = row_value(row, "job_url_direct") or source_url
    external_id = row_value(row, "id", "job_id")
    source_job_key = str(external_id or canonical_url(source_url) or stable_id("row", json.dumps(row, sort_keys=True, default=json_default)))
    source_key = "jobspy:" + site
    source = con.execute("SELECT id FROM sources WHERE source_key=?", (source_key,)).fetchone()
    if source:
        source_id = source["id"]
    else:
        cur = con.execute(
            """INSERT INTO sources(source_key,provider,source_type,careers_url,enabled,policy_status,parser_version)
               VALUES(?,?, 'job_board', ?,1,'unreviewed','jobspy-v2')""",
            (source_key, site, SITE_HOME.get(site, "https://example.com/")),
        )
        source_id = cur.lastrowid

    domain = None
    company_url = row_value(row, "company_url", "company_url_direct", "company_website")
    if company_url:
        try:
            domain = urlsplit(str(company_url)).netloc.lower().removeprefix("www.") or None
        except Exception:
            pass
    company_id = None
    if company_name:
        company_identity = normalized_text(domain or company_name)
        public_company_id = stable_id("co", company_identity)
        con.execute(
            """INSERT INTO companies(public_id,name,primary_domain,website_url,logo_url,description,industry,
               employee_count,employee_count_range,company_type,founded_year,
               first_seen_at,updated_at,extra_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(public_id) DO UPDATE SET
               name=excluded.name, primary_domain=COALESCE(excluded.primary_domain,companies.primary_domain),
               website_url=COALESCE(excluded.website_url,companies.website_url),
               logo_url=COALESCE(excluded.logo_url,companies.logo_url),
               description=COALESCE(excluded.description,companies.description),
               industry=COALESCE(excluded.industry,companies.industry),
               employee_count=COALESCE(excluded.employee_count,companies.employee_count),
               employee_count_range=COALESCE(excluded.employee_count_range,companies.employee_count_range),
               company_type=COALESCE(excluded.company_type,companies.company_type),
               founded_year=COALESCE(excluded.founded_year,companies.founded_year),
               updated_at=excluded.updated_at,extra_json=COALESCE(excluded.extra_json,companies.extra_json)""",
            (public_company_id, str(company_name), domain, company_url,
             row_value(row, "company_logo", "logo_url"), row_value(row, "company_description"),
             row_value(row, "company_industry"), safe_int(row_value(row, "company_num_employees")),
             row_value(row, "company_num_employees"), row_value(row, "company_type"),
             safe_int(row_value(row, "company_founded_year", "founded_year")), observed_at, observed_at,
             json.dumps({k: row.get(k) for k in ("company_num_employees", "company_revenue", "company_rating", "company_reviews_count") if row.get(k) is not None}, default=json_default) or None),
        )
        company_id = con.execute("SELECT id FROM companies WHERE public_id=?", (public_company_id,)).fetchone()["id"]
        for metric in ("company_rating", "company_reviews_count", "company_revenue"):
            metric_value = row_value(row, metric)
            if metric_value is not None:
                con.execute(
                    "INSERT OR IGNORE INTO company_metrics(company_id,metric,observed_at,source_key,value_json) VALUES(?,?,?,?,?)",
                    (company_id, metric, observed_at, source_key, json.dumps(metric_value, default=json_default)),
                )
        company_external_id = row_value(row, "company_id", "linkedin_company_id")
        if company_external_id:
            con.execute(
                "INSERT OR IGNORE INTO company_identifiers(company_id,namespace,external_id,verified) VALUES(?,?,?,0)",
                (company_id, site, str(company_external_id)),
            )

    posted = parse_posted(row)
    canonical = canonical_url(source_url)
    public_job_id = stable_id("job", canonical or (site + ":" + source_job_key))
    con.execute(
        """INSERT INTO jobs(public_id,company_id,title,normalized_title,department,team,job_family,seniority,
           work_mode,shift,contract_duration,openings,posted_at,first_seen_at,last_seen_at,last_verified_at,lifecycle,extra_json)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?)
           ON CONFLICT(public_id) DO UPDATE SET
           company_id=COALESCE(excluded.company_id,jobs.company_id),title=excluded.title,
           normalized_title=excluded.normalized_title,
           department=COALESCE(excluded.department,jobs.department),team=COALESCE(excluded.team,jobs.team),
           job_family=COALESCE(excluded.job_family,jobs.job_family),
           seniority=COALESCE(excluded.seniority,jobs.seniority),
           work_mode=COALESCE(excluded.work_mode,jobs.work_mode),
           shift=COALESCE(excluded.shift,jobs.shift),
           contract_duration=COALESCE(excluded.contract_duration,jobs.contract_duration),
           openings=COALESCE(excluded.openings,jobs.openings),
           posted_at=COALESCE(excluded.posted_at,jobs.posted_at),
           last_seen_at=excluded.last_seen_at,last_verified_at=excluded.last_verified_at,lifecycle='active',
           extra_json=COALESCE(excluded.extra_json,jobs.extra_json)""",
        (public_job_id, company_id, title, normalized_text(title),
         row_value(row, "job_function", "department"), row_value(row, "team"),
         row_value(row, "job_family"), row_value(row, "job_level", "seniority"),
         map_work_mode(row), row_value(row, "shift"), row_value(row, "contract_duration"),
         safe_int(row_value(row, "vacancy_count", "openings")), posted, observed_at, observed_at, observed_at,
         json.dumps({"provider_fields": sorted(row.keys())}, default=json_default)),
    )
    job_id = con.execute("SELECT id FROM jobs WHERE public_id=?", (public_job_id,)).fetchone()["id"]

    con.execute(
        """INSERT INTO job_listings(job_id,source_id,source_job_key,external_job_id,source_url,canonical_url,
           apply_url,apply_kind,direct_apply,easy_apply,first_seen_at,last_seen_at,last_checked_at,
           source_posted_at,lifecycle,detail_state,last_seen_run_id)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'active',?,?)
           ON CONFLICT(source_id,source_job_key) DO UPDATE SET
           job_id=excluded.job_id,external_job_id=COALESCE(excluded.external_job_id,job_listings.external_job_id),
           source_url=excluded.source_url,canonical_url=COALESCE(excluded.canonical_url,job_listings.canonical_url),
           apply_url=COALESCE(excluded.apply_url,job_listings.apply_url),apply_kind=excluded.apply_kind,
           direct_apply=COALESCE(excluded.direct_apply,job_listings.direct_apply),
           easy_apply=COALESCE(excluded.easy_apply,job_listings.easy_apply),
           last_seen_at=excluded.last_seen_at,last_checked_at=excluded.last_checked_at,
           source_posted_at=COALESCE(excluded.source_posted_at,job_listings.source_posted_at),
           lifecycle='active',detail_state=excluded.detail_state,last_seen_run_id=excluded.last_seen_run_id""",
        (job_id, source_id, source_job_key, str(external_id) if external_id else None, source_url or "",
         canonical, apply_url, map_apply_kind(apply_url, site),
         1 if apply_url and apply_url != source_url else None,
         int(bool(row_value(row, "is_easy_apply"))) if row_value(row, "is_easy_apply") is not None else None,
         observed_at, observed_at, observed_at, posted,
         "fetched" if row_value(row, "description") else "partial", run_id),
    )
    listing_id = con.execute(
        "SELECT id FROM job_listings WHERE source_id=? AND source_job_key=?", (source_id, source_job_key)
    ).fetchone()["id"]

    raw_json = json.dumps(row, ensure_ascii=False, sort_keys=True, default=json_default)
    digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
    con.execute(
        "INSERT OR IGNORE INTO payloads(sha256,encoding,body,byte_count) VALUES(?,'json',?,?)",
        (digest, raw_json.encode("utf-8"), len(raw_json.encode("utf-8"))),
    )
    payload_id = con.execute("SELECT id FROM payloads WHERE sha256=?", (digest,)).fetchone()["id"]
    obs_cur = con.execute(
        """INSERT INTO observations(listing_id,source_id,run_id,payload_id,observed_at,observation_kind,
           fetch_state,final_url,parser_version,content_hash)
           VALUES(?,?,?, ?,?,'listing','observed',?,'jobspy-v2',?)""",
        (listing_id, source_id, run_id, payload_id, observed_at, source_url, digest),
    )
    observation_id = obs_cur.lastrowid

    description = row_value(row, "description")
    con.execute(
        """INSERT INTO job_texts(job_id,language_code,description,description_html,responsibilities,
           qualifications,preferred_qualifications,education,experience_text,benefits_text,
           application_instructions,working_conditions,summary,observation_id)
           VALUES(?, 'und', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(job_id,language_code) DO UPDATE SET
           description=COALESCE(excluded.description,job_texts.description),
           description_html=COALESCE(excluded.description_html,job_texts.description_html),
           responsibilities=COALESCE(excluded.responsibilities,job_texts.responsibilities),
           qualifications=COALESCE(excluded.qualifications,job_texts.qualifications),
           preferred_qualifications=COALESCE(excluded.preferred_qualifications,job_texts.preferred_qualifications),
           education=COALESCE(excluded.education,job_texts.education),
           experience_text=COALESCE(excluded.experience_text,job_texts.experience_text),
           benefits_text=COALESCE(excluded.benefits_text,job_texts.benefits_text),
           application_instructions=COALESCE(excluded.application_instructions,job_texts.application_instructions),
           working_conditions=COALESCE(excluded.working_conditions,job_texts.working_conditions),
           summary=COALESCE(excluded.summary,job_texts.summary),
           observation_id=excluded.observation_id""",
        (job_id, description, row_value(row, "description_html"),
         row_value(row, "responsibilities"), row_value(row, "qualifications"),
         row_value(row, "preferred_qualifications"), row_value(row, "education"),
         row_value(row, "experience_range", "experience_text"), row_value(row, "benefits", "benefits_text"),
         row_value(row, "application_instructions"), row_value(row, "working_conditions"),
         row_value(row, "summary"), observation_id),
    )

    if location_label:
        loc_key = stable_id("loc", normalized_text(location_label))
        con.execute(
            """INSERT OR IGNORE INTO locations(location_key,raw_label,city,region,country_code,postal_code)
               VALUES(?,?,?,?,?,?)""",
            (loc_key, str(location_label), location_city, location_region, location_country_code, location_postal),
        )
        location_id = con.execute("SELECT id FROM locations WHERE location_key=?", (loc_key,)).fetchone()["id"]
        con.execute(
            """INSERT OR IGNORE INTO job_locations(job_id,location_id,role,observation_id)
               VALUES(?,?,?,?)""",
            (job_id, location_id, "remote_eligible" if map_work_mode(row) in ("remote", "remote_optional") else "worksite", observation_id),
        )

    skills_value = row_value(row, "skills")
    if isinstance(skills_value, str):
        skills = [x.strip() for x in re.split(r"[,;|]", skills_value) if x.strip()]
    elif isinstance(skills_value, list):
        skills = [str(x).strip() for x in skills_value if str(x).strip()]
    else:
        skills = []
    for skill in dict.fromkeys(skills):
        term_key = normalized_text(skill)
        con.execute("INSERT OR IGNORE INTO terms(kind,namespace,term_key,label) VALUES('skill','jobspy',?,?)", (term_key, skill))
        term_id = con.execute("SELECT id FROM terms WHERE kind='skill' AND namespace='jobspy' AND term_key=?", (term_key,)).fetchone()["id"]
        con.execute(
            "INSERT OR IGNORE INTO job_terms(job_id,term_id,role,observation_id,confidence) VALUES(?,?,'mentioned',?,1.0)",
            (job_id, term_id, observation_id),
        )

    employment = row_value(row, "job_type", "employment_type")
    if employment:
        con.execute(
            "INSERT OR IGNORE INTO job_employment_types(job_id,employment_type,observation_id) VALUES(?,?,?)",
            (job_id, str(employment).casefold(), observation_id),
        )
    comp_min, comp_max = row_value(row, "min_amount"), row_value(row, "max_amount")
    currency, interval = row_value(row, "currency"), row_value(row, "interval")
    salary_raw = row_value(row, "salary_source", "compensation")
    if any(x is not None for x in (comp_min, comp_max, salary_raw)):
        period_map = {"yearly": "year", "annually": "year", "monthly": "month", "weekly": "week", "daily": "day", "hourly": "hour"}
        period = period_map.get(str(interval).casefold(), str(interval).casefold() if interval else None)
        if period not in {"hour", "day", "week", "biweek", "month", "quarter", "year", "contract", "other"}:
            period = "other" if period else None
        currency = str(currency).upper()[:3] if currency else None
        if currency and len(currency) != 3:
            currency = None
        con.execute(
            """INSERT INTO compensation(job_id,observation_id,component,currency,pay_period,min_exact,max_exact,
               raw_text,method) VALUES(?,?,'base',?,?,?,?,?,'source')""",
            (job_id, observation_id, currency, period, str(comp_min) if comp_min is not None else None,
             str(comp_max) if comp_max is not None else None, str(salary_raw) if salary_raw is not None else None),
        )

    # Keep a transparent record of field coverage; absence is not treated as a negative value.
    evidence_fields = {
        "title": title, "company.name": company_name, "description": description,
        "posted_at": posted, "location": location_label, "work_mode": map_work_mode(row),
        "employment_type": employment, "compensation.min": comp_min, "compensation.max": comp_max,
        "apply_url": apply_url, "easy_apply": row_value(row, "is_easy_apply"),
    }
    for field_path, value in evidence_fields.items():
        state = "observed" if value is not None else "not_exposed"
        con.execute(
            """INSERT OR REPLACE INTO field_evidence(job_id,field_path,observation_id,state,method,
               confidence,value_json,evidence_ref,checked_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (job_id, field_path, observation_id, state, "source" if value is not None else "source",
             1.0 if value is not None else None, json.dumps(value, default=json_default) if value is not None else None,
             source_url, observed_at),
        )

    event_key = stable_id("evt", f"{source_id}:{source_job_key}:discovered")
    con.execute(
        """INSERT OR IGNORE INTO job_events(job_id,listing_id,observation_id,event_type,occurred_at,event_key,details_json)
           VALUES(?,?,?,'discovered',?,?,?)""",
        (job_id, listing_id, observation_id, observed_at, event_key, json.dumps({"source": site})),
    )
    search_desc = description or ""
    skills = row_value(row, "skills") or ""
    con.execute(
        """INSERT INTO job_search(job_id,title,company,description,skills,locations)
           VALUES(?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET title=excluded.title,
           company=excluded.company,description=excluded.description,skills=excluded.skills,locations=excluded.locations""",
        (job_id, title, company_name or "", search_desc, str(skills), str(location_label or "")),
    )

    return {
        "job_id": public_job_id, "listing_id": listing_id, "source_job_key": source_job_key,
        "title": title, "company": company_name, "location": location_label, "posted_at": posted,
        "source_url": source_url, "apply_url": apply_url, "source": site,
        "raw_source_data": row,
    }


def create_run(con, source_id, observed_at, offset, page_size):
    cur = con.execute(
        """INSERT INTO scrape_runs(source_id,started_at,status,scan_kind,pagination_state,
           observed_total,pages,diagnostics_json) VALUES(?,?,'running',?,'unknown',0,0,?)""",
        (source_id, observed_at, "full" if offset == 0 else "incremental",
         json.dumps({"offset": offset, "page_size": page_size})),
    )
    return cur.lastrowid


def scrape_one_site(site: str, request: SearchRequest, term: str):
    if scrape_jobs is None:
        raise RuntimeError("python-jobspy is not installed. Install requirements.txt.")
    started = now()
    with LOCK:
        con = connect()
        try:
            source = con.execute("SELECT id FROM sources WHERE source_key=?", ("jobspy:" + site,)).fetchone()
            if source:
                source_id = source["id"]
            else:
                cur = con.execute(
                    """INSERT INTO sources(source_key,provider,source_type,careers_url,enabled,policy_status,parser_version)
                       VALUES(?,?,'job_board',?,1,'unreviewed','jobspy-v2')""",
                    ("jobspy:" + site, site, SITE_HOME.get(site, "https://example.com/")),
                )
                source_id = cur.lastrowid
            run_id = create_run(con, source_id, started, request.offset, request.page_size)
            con.commit()
        finally:
            con.close()

    params = {
        "site_name": [site], "search_term": term, "location": request.location,
        "results_wanted": request.page_size, "distance": request.distance_miles,
        "job_type": request.job_type, "is_remote": request.remote, "easy_apply": request.easy_apply,
        "linkedin_company_ids": request.company_ids or None, "country_indeed": request.country_indeed,
        "offset": request.offset, "fetch_description": request.fetch_description,
        "description_format": request.description_format, "verbose": 0,
    }
    hours_old = POSTED_HOURS[request.posted_within]
    if hours_old is not None:
        params["hours_old"] = hours_old
    params = {k: v for k, v in params.items() if v is not None}
    try:
        frame = scrape_jobs(**params)
        raw_rows = frame.to_dict(orient="records") if frame is not None else []
        source_errors = clean(getattr(frame, "attrs", {}).get("errors", {})) if frame is not None else {}
        source_warnings = clean(getattr(frame, "attrs", {}).get("warnings", {})) if frame is not None else {}
        finished = now()
        with LOCK:
            con = connect()
            try:
                con.execute("BEGIN")
                items = [save_record(con, site, row, run_id, finished) for row in raw_rows]
                exhausted = len(raw_rows) < request.page_size
                status = "partial" if source_errors else "success"
                pagination = "exhausted_uncounted" if exhausted else "unknown"
                con.execute(
                    """UPDATE scrape_runs SET finished_at=?,status=?,pagination_state=?,observed_total=?,
                       pages=1,error_code=?,diagnostics_json=? WHERE id=?""",
                    (finished, status, pagination, len(raw_rows), "source_error" if source_errors else None,
                     json.dumps({"offset": request.offset, "page_size": request.page_size,
                                 "errors": source_errors, "warnings": source_warnings}, default=json_default), run_id),
                )
                con.execute(
                    """INSERT INTO source_checkpoints(source_id,stream,cursor_json,watermark,run_id,updated_at)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(source_id,stream) DO UPDATE SET
                       cursor_json=excluded.cursor_json,watermark=excluded.watermark,run_id=excluded.run_id,
                       updated_at=excluded.updated_at""",
                    (source_id, "search:" + stable_id("q", term + "|" + request.location), 
                     json.dumps({"next_offset": request.offset + len(raw_rows), "page_size": request.page_size}),
                     finished, run_id, finished),
                )
                con.commit()
            except Exception:
                con.rollback()
                raise
            finally:
                con.close()
        return {
            "site": site, "count": len(items), "jobs": items,
            "has_more": len(raw_rows) >= request.page_size,
            "next_offset": request.offset + request.page_size,
            "pagination_state": "unknown" if len(raw_rows) >= request.page_size else "exhausted_uncounted",
            "errors": source_errors or {}, "warnings": source_warnings or {},
            "run_id": run_id,
        }
    except Exception as exc:
        finished = now()
        with LOCK:
            con = connect()
            try:
                con.execute(
                    """UPDATE scrape_runs SET finished_at=?,status='failed',error_code='scrape_failed',
                       diagnostics_json=? WHERE id=?""",
                    (finished, json.dumps({"message": str(exc)[:1000]}), run_id),
                )
                con.commit()
            finally:
                con.close()
        return {"site": site, "count": 0, "jobs": [], "has_more": False,
                "next_offset": request.offset, "pagination_state": "unknown",
                "errors": {"scrape": str(exc)}, "warnings": {}, "run_id": run_id}


@app.get("/", response_class=HTMLResponse)
def home():
    return HTMLResponse(PAGE)


@app.get("/health")
def health():
    try:
        init_db()
        con = connect()
        version = con.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        con.close()
        return {"status": "ok", "database": str(DB_PATH), "schema_version": version,
                "jobspy_installed": scrape_jobs is not None}
    except Exception as exc:
        raise HTTPException(503, str(exc))


@app.post("/api/search")
def search_jobs(request: SearchRequest):
    if scrape_jobs is None:
        raise HTTPException(503, "python-jobspy is not installed. Run: python -m pip install -r requirements.txt")
    term = " ".join(x for x in (request.title, request.keywords or "") if x).strip()
    results = [scrape_one_site(site, request, term) for site in request.sites]
    jobs_by_key = {}
    for result in results:
        for job in result["jobs"]:
            jobs_by_key[job["source"] + ":" + job["source_job_key"]] = job
    jobs = list(jobs_by_key.values())
    jobs.sort(key=lambda x: x.get("posted_at") or "", reverse=True)
    source_errors = {x["site"]: x["errors"] for x in results if x["errors"]}
    source_warnings = {x["site"]: x["warnings"] for x in results if x["warnings"]}
    has_more = any(x["has_more"] for x in results)
    return {
        "schema_version": 2,
        "search": {
            "title": request.title, "keywords": request.keywords, "location": request.location,
            "posted_within": request.posted_within, "hours_old": POSTED_HOURS[request.posted_within],
            "company_ids": request.company_ids, "easy_apply": request.easy_apply,
            "job_type": request.job_type, "remote": request.remote, "sites": request.sites,
            "page_size_per_site": request.page_size, "offset": request.offset,
            "searched_at": now(),
        },
        "count": len(jobs), "jobs": jobs,
        "pagination": {
            "offset": request.offset, "page_size_per_site": request.page_size,
            "has_more": has_more, "next_offset": request.offset + request.page_size if has_more else None,
            "per_source": [{"site": x["site"], "count": x["count"], "has_more": x["has_more"],
                            "pagination_state": x["pagination_state"], "run_id": x["run_id"]} for x in results],
            "note": "Job-board totals are often undisclosed. has_more is estimated from a full page; short pages are marked exhausted_uncounted.",
        },
        "source_errors": source_errors, "source_warnings": source_warnings,
        "database": {"persisted": True, "path": str(DB_PATH), "schema_version": 2},
        "notes": [
            "Every returned provider field is preserved in raw_source_data and in the payload archive.",
            "Fields not exposed by the provider remain null or are marked not_exposed; no missing values are invented.",
            "The scraper cannot guarantee all jobs on a platform; source access, ranking, result caps and rate limits apply.",
        ],
    }


@app.get("/api/jobs")
def list_jobs(limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0)):
    """Read persisted active jobs with stable newest-first pagination."""
    with LOCK:
        con = connect()
        try:
            total = con.execute("SELECT COUNT(*) FROM jobs WHERE lifecycle='active'").fetchone()[0]
            rows = con.execute(
                """SELECT j.public_id,j.title,j.posted_at,j.work_mode,c.name AS company_name,
                   jt.description,l.source_url,l.apply_url,l.easy_apply,s.provider
                   FROM jobs j LEFT JOIN companies c ON c.id=j.company_id
                   LEFT JOIN job_texts jt ON jt.job_id=j.id
                   LEFT JOIN job_listings l ON l.job_id=j.id
                   LEFT JOIN sources s ON s.id=l.source_id
                   WHERE j.lifecycle='active' ORDER BY COALESCE(j.posted_at,'') DESC,j.id DESC
                   LIMIT ? OFFSET ?""", (limit, offset)
            ).fetchall()
            return {"count": len(rows), "total": total, "offset": offset, "limit": limit,
                    "has_more": offset + len(rows) < total, "jobs": [dict(r) for r in rows]}
        finally:
            con.close()


@app.get("/api/stats")
def stats():
    with LOCK:
        con = connect()
        try:
            return {
                "jobs": con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "active_jobs": con.execute("SELECT COUNT(*) FROM jobs WHERE lifecycle='active'").fetchone()[0],
                "companies": con.execute("SELECT COUNT(*) FROM companies").fetchone()[0],
                "listings": con.execute("SELECT COUNT(*) FROM job_listings").fetchone()[0],
                "sources": con.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
                "scrape_runs": con.execute("SELECT COUNT(*) FROM scrape_runs").fetchone()[0],
                "unresolved_listings": con.execute("SELECT COUNT(*) FROM unresolved_listings").fetchone()[0],
            }
        finally:
            con.close()


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenApplyBot · Job Search</title>
<style>
:root{font-family:Inter,system-ui;color:#172033;background:#f5f7fb}body{margin:0;padding:28px}
main{max-width:1100px;margin:auto}.panel{background:#fff;border:1px solid #e4e8f0;border-radius:16px;padding:24px;box-shadow:0 8px 30px #14213d0a}
h1{margin:0 0 6px}.muted{color:#68738a}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
label{display:block;font-size:13px;font-weight:650;margin-bottom:6px}input,select{box-sizing:border-box;padding:11px;border:1px solid #d7ddea;border-radius:9px;background:white}
.grid>div>input,.grid>div>select{width:100%}.full{grid-column:1/-1}.checks{display:flex;gap:16px;flex-wrap:wrap}.checks label{font-weight:500}
button{background:#185adb;color:white;border:0;border-radius:9px;padding:11px 18px;font-weight:700;cursor:pointer}
button:disabled{opacity:.5;cursor:wait}.actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:18px}
.job{padding:16px 0;border-top:1px solid #e8ebf2}.job h3{margin:0 0 5px}.job a{color:#1557c0}
.job p{margin:8px 0;white-space:pre-wrap}.pill{display:inline-block;border:1px solid #dbe2ed;border-radius:20px;padding:3px 8px;font-size:12px;margin:3px}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#101827;color:#e7edf7;padding:16px;border-radius:10px;max-height:450px;overflow:auto}
@media(max-width:650px){body{padding:12px}.grid{grid-template-columns:1fr}.full{grid-column:auto}}
</style></head><body><main><div class="panel">
<h1>OpenApplyBot Job Search</h1><p class="muted">Search job boards, save complete source records to the v2 database, and load additional pages.</p>
<form id="search" class="grid">
<div><label>Job title *</label><input name="title" required placeholder="e.g. Software Engineer"></div>
<div><label>Location *</label><input name="location" required placeholder="e.g. Pune, India"></div>
<div class="full"><label>Keywords / skills</label><input name="keywords" placeholder="Python, SQL, React"></div>
<div><label>Posted within</label><select name="posted_within"><option value="24h">Past 24 hours</option><option value="7d">Past 7 days</option><option value="30d">Past 30 days</option><option value="any">Any time</option></select></div>
<div><label>Employment type</label><select name="job_type"><option value="">Any</option><option value="fulltime">Full-time</option><option value="parttime">Part-time</option><option value="contract">Contract</option><option value="temporary">Temporary</option><option value="internship">Internship</option></select></div>
<div><label>LinkedIn company IDs</label><input name="company_ids" placeholder="163025, 1441"></div>
<div><label>Results per site / page</label><input name="page_size" type="number" min="1" max="100" value="25"></div>
<div><label>Job sources</label><div class="checks">
<label><input type="checkbox" name="sites" value="linkedin" checked> LinkedIn</label>
<label><input type="checkbox" name="sites" value="indeed"> Indeed</label>
<label><input type="checkbox" name="sites" value="glassdoor"> Glassdoor</label>
<label><input type="checkbox" name="sites" value="zip_recruiter"> ZipRecruiter</label>
<label><input type="checkbox" name="sites" value="naukri"> Naukri</label>
<label><input type="checkbox" name="sites" value="seek"> SEEK</label>
<label><input type="checkbox" name="sites" value="bayt"> Bayt</label>
<label><input type="checkbox" name="sites" value="google"> Google Jobs</label></div></div>
<div><label>Country for Indeed / Glassdoor / SEEK</label><input name="country_indeed" value="india"></div>
<div class="full checks">
<label><input type="checkbox" name="easy_apply"> Easy Apply only</label>
<label><input type="checkbox" name="remote"> Remote only</label>
<label><input type="checkbox" name="fetch_description" checked> Fetch full descriptions (slower)</label>
</div>
</form>
<div class="actions"><button id="searchBtn" type="submit" form="search">Search jobs</button><span id="status" class="muted"></span></div>
<div id="summary" class="muted"></div><div id="results"></div>
<div class="actions"><button id="moreBtn" type="button" hidden>See more jobs</button><button id="dbBtn" type="button">Show saved database jobs</button></div>
<details><summary>View raw JSON response</summary><pre id="json"></pre></details>
</div></main>
<script>
const form=document.querySelector('#search'),status=document.querySelector('#status'),results=document.querySelector('#results');
const moreBtn=document.querySelector('#moreBtn'),searchBtn=document.querySelector('#searchBtn');
let currentQuery=null,nextOffset=0,hasMore=false,seen=new Set(),lastResponse=null;
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function renderJobs(jobs){
 for(const j of jobs){
  const key=j.source+':'+j.source_job_key;if(seen.has(key))continue;seen.add(key);
  const article=document.createElement('article');article.className='job';
  article.innerHTML='<h3>'+esc(j.title)+'</h3><div>'+esc(j.company||'Company not provided')+' · '+esc(j.location||'Location not provided')+'</div>'+
   '<small class="muted">'+esc(j.source)+' · '+esc(j.posted_at||'Posting date unavailable')+'</small>'+
   '<p>'+esc((j.raw_source_data&&j.raw_source_data.description)||'')+'</p>'+
   '<a target="_blank" rel="noopener" href="'+esc(j.apply_url||j.source_url||'#')+'">View job / apply</a>'+
   '<div><span class="pill">Saved to database</span></div>';
  results.appendChild(article);
 }
}
async function loadPage(offset){
 if(!currentQuery)return;
 status.textContent=offset===0?'Searching selected job boards…':'Fetching more jobs…';
 moreBtn.disabled=true;searchBtn.disabled=true;
 const body={...currentQuery,offset};
 try{
  const res=await fetch('/api/search',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const data=await res.json();if(!res.ok)throw Error(data.detail||'Search failed');
  lastResponse=data;document.querySelector('#json').textContent=JSON.stringify(data,null,2);
  renderJobs(data.jobs||[]);
  nextOffset=data.pagination?.next_offset??offset;
  hasMore=!!data.pagination?.has_more;
  moreBtn.hidden=!hasMore;
  document.querySelector('#summary').textContent='Fetched '+data.count+' jobs this page · '+seen.size+' unique jobs shown · '+Object.keys(data.source_errors||{}).length+' sources with errors · saved to SQLite.';
  status.textContent='Search complete.';
 }catch(err){status.textContent='Error: '+err.message}
 finally{moreBtn.disabled=false;searchBtn.disabled=false}
}
form.addEventListener('submit',e=>{
 e.preventDefault();const fd=new FormData(form);
 const sites=fd.getAll('sites');if(!sites.length){status.textContent='Choose at least one source.';return}
 currentQuery={title:fd.get('title'),location:fd.get('location'),keywords:fd.get('keywords')||null,
  posted_within:fd.get('posted_within'),job_type:fd.get('job_type')||null,
  company_ids:(fd.get('company_ids')||'').split(',').map(x=>Number(x.trim())).filter(Number.isInteger).filter(x=>x>0),
  page_size:Number(fd.get('page_size')),country_indeed:fd.get('country_indeed'),sites,
  easy_apply:fd.has('easy_apply')?true:null,remote:fd.has('remote')?true:null,
  fetch_description:fd.has('fetch_description')};
 results.innerHTML='';seen.clear();nextOffset=0;hasMore=false;loadPage(0);
});
moreBtn.addEventListener('click',()=>{if(hasMore)loadPage(nextOffset)});
document.querySelector('#dbBtn').addEventListener('click',async()=>{
 status.textContent='Loading saved database jobs…';
 try{const res=await fetch('/api/jobs?limit=25&offset=0');const data=await res.json();results.innerHTML='';seen.clear();
  for(const j of data.jobs){const a=document.createElement('article');a.className='job';
   a.innerHTML='<h3>'+esc(j.title)+'</h3><div>'+esc(j.company_name||'Company unavailable')+'</div><small class="muted">'+esc(j.provider||'')+' · '+esc(j.posted_at||'')+'</small><p>'+esc(j.description||'')+'</p><a target="_blank" rel="noopener" href="'+esc(j.apply_url||j.source_url||'#')+'">View job / apply</a>';
   results.appendChild(a)}
  status.textContent='Showing '+data.count+' of '+data.total+' saved jobs.';
 }catch(err){status.textContent='Database read failed: '+err.message}
});
</script></body></html>"""
