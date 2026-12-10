"""LinkedIn/public job-board search API backed by JobSpy.

The service intentionally uses public job-board search results; it does not log in to
LinkedIn, bypass authentication, solve CAPTCHAs, or evade rate limits.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Literal

import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator

try:
    from jobspy import scrape_jobs
except ImportError:  # lets the API explain the missing optional runtime dependency
    scrape_jobs = None

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("openapplybot")

app = FastAPI(title="OpenApplyBot Job Search", version="1.0.0")


class SearchRequest(BaseModel):
    title: str = Field(..., min_length=2, max_length=160, description="Job title or role")
    location: str = Field(..., min_length=2, max_length=160)
    keywords: str | None = Field(default=None, max_length=500)
    posted_within: Literal["24h", "7d", "30d", "any"] = "24h"
    company_ids: list[int] = Field(default_factory=list, max_length=25)
    easy_apply: bool | None = None
    job_type: Literal["fulltime", "parttime", "contract", "temporary", "internship", "perdiem", "other", "volunteer"] | None = None
    remote: bool | None = None
    distance_miles: int = Field(default=50, ge=1, le=500)
    results_per_site: int = Field(default=25, ge=1, le=100)
    sites: list[Literal["linkedin", "indeed", "glassdoor", "zip_recruiter", "naukri", "seek", "bayt", "bdjobs", "hellowork"]] = Field(default_factory=lambda: ["linkedin"])
    country_indeed: str = "usa"
    offset: int = Field(default=0, ge=0, le=500)
    fetch_description: bool = False

    @field_validator("company_ids")
    @classmethod
    def valid_company_ids(cls, values):
        if any(v <= 0 for v in values):
            raise ValueError("LinkedIn company IDs must be positive integers")
        return values

    @field_validator("sites")
    @classmethod
    def non_empty_sites(cls, values):
        if not values:
            raise ValueError("Select at least one job site")
        return list(dict.fromkeys(values))


POSTED_HOURS = {"24h": 24, "7d": 24 * 7, "30d": 24 * 30, "any": None}


def clean(value):
    if value is None:
        return None
    if pd.isna(value):
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def jobspy_record(row: dict) -> dict:
    """Map JobSpy's JobPost fields into the OpenApplyBot warehouse vocabulary."""
    site = clean(row.get("site")) or "unknown"
    url = clean(row.get("job_url")) or clean(row.get("job_url_direct"))
    external_id = clean(row.get("id"))
    source_key = external_id or url or f"{site}:{clean(row.get('title'))}:{clean(row.get('company'))}"
    posted = clean(row.get("date_posted"))
    if posted and len(posted) == 10:
        posted += "T00:00:00+00:00"

    return {
        "title": clean(row.get("title")) or "Untitled",
        "company": {
            "name": clean(row.get("company")),
            "website_url": clean(row.get("company_url_direct")) or clean(row.get("company_url")),
            "industry": clean(row.get("company_industry")),
            "description": clean(row.get("company_description")),
            "logo_url": clean(row.get("company_logo")),
        },
        "location": clean(row.get("location")),
        "description": clean(row.get("description")),
        "posted_at": posted,
        "source": {
            "provider": site,
            "source_key": f"{site}:{source_key}",
            "source_url": url,
            "apply_url": clean(row.get("job_url_direct")) or url,
            "easy_apply": clean(row.get("is_easy_apply")),
        },
        "employment_type": clean(row.get("job_type")),
        "work_mode": "remote" if clean(row.get("is_remote")) is True else None,
        "seniority": clean(row.get("job_level")),
        "department": clean(row.get("job_function")),
        "compensation": {
            "currency": clean(row.get("currency")),
            "pay_period": clean(row.get("interval")),
            "min": clean(row.get("min_amount")),
            "max": clean(row.get("max_amount")),
            "raw": clean(row.get("salary_source")),
        },
        "skills": clean(row.get("skills")),
        "experience_range": clean(row.get("experience_range")),
        "company_rating": clean(row.get("company_rating")),
        "company_reviews_count": clean(row.get("company_reviews_count")),
        "first_seen_at": datetime.now(timezone.utc).isoformat(),
        "lifecycle": "active",
        "extra": {
            "external_job_id": external_id,
            "job_url_direct": clean(row.get("job_url_direct")),
            "company_addresses": clean(row.get("company_addresses")),
            "company_num_employees": clean(row.get("company_num_employees")),
            "company_revenue": clean(row.get("company_revenue")),
            "vacancy_count": clean(row.get("vacancy_count")),
            "work_from_home_type": clean(row.get("work_from_home_type")),
            "emails": clean(row.get("emails")),
        },
    }


@app.get("/", response_class=HTMLResponse)
def home():
    return HTMLResponse(PAGE)


@app.get("/health")
def health():
    return {"status": "ok", "jobspy_installed": scrape_jobs is not None}


@app.post("/api/search")
def search_jobs(request: SearchRequest):
    if scrape_jobs is None:
        raise HTTPException(500, "Install dependencies with: pip install -r requirements.txt")

    term = request.title
    if request.keywords:
        term = f"{term} {request.keywords}".strip()

    hours_old = POSTED_HOURS[request.posted_within]
    params = {
        "site_name": request.sites,
        "search_term": term,
        "location": request.location,
        "results_wanted": request.results_per_site,
        "distance": request.distance_miles,
        "job_type": request.job_type,
        "is_remote": request.remote,
        "easy_apply": request.easy_apply,
        "linkedin_company_ids": request.company_ids or None,
        "country_indeed": request.country_indeed,
        "offset": request.offset,
        "fetch_description": request.fetch_description,
        "verbose": 0,
    }
    if hours_old is not None:
        params["hours_old"] = hours_old
    params = {key: value for key, value in params.items() if value is not None}

    try:
        frame = scrape_jobs(**params)
        raw_jobs = frame.to_dict(orient="records") if frame is not None else []
        jobs = [jobspy_record(row) for row in raw_jobs]
        jobs.sort(key=lambda job: job.get("posted_at") or "", reverse=True)
        errors = getattr(frame, "attrs", {}).get("errors", {}) if frame is not None else {}
        warnings = getattr(frame, "attrs", {}).get("warnings", {}) if frame is not None else {}
        return {
            "schema_version": 2,
            "search": {
                "title": request.title,
                "keywords": request.keywords,
                "location": request.location,
                "posted_within": request.posted_within,
                "hours_old": hours_old,
                "company_ids": request.company_ids,
                "easy_apply": request.easy_apply,
                "job_type": request.job_type,
                "remote": request.remote,
                "sites": request.sites,
                "results_per_site": request.results_per_site,
                "searched_at": datetime.now(timezone.utc).isoformat(),
            },
            "count": len(jobs),
            "jobs": jobs,
            "source_errors": errors,
            "source_warnings": warnings,
            "notes": [
                "Results are live search observations, not a guarantee that a role is still open.",
                "Some LinkedIn filters are not exposed by JobSpy; unsupported filters are not silently simulated.",
                "The response uses OpenApplyBot warehouse field names and preserves source-specific values in extra.",
            ],
        }
    except Exception as exc:
        logger.exception("Job search failed")
        raise HTTPException(502, f"Job search failed: {exc}") from exc


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenApplyBot · Job Search</title>
<style>
:root{font-family:Inter,ui-sans-serif,system-ui;color:#172033;background:#f5f7fb}body{margin:0;padding:32px}
main{max-width:1050px;margin:auto}.panel{background:white;border:1px solid #e4e8f0;border-radius:16px;padding:24px;box-shadow:0 8px 30px #14213d0a}
h1{margin:0 0 6px}.muted{color:#68738a}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
label{display:block;font-size:13px;font-weight:650;margin-bottom:6px}input,select{width:100%;box-sizing:border-box;padding:11px;border:1px solid #d7ddea;border-radius:9px;background:white}
.full{grid-column:1/-1}.checks{display:flex;gap:16px;flex-wrap:wrap}.checks label{font-weight:500}
button{margin-top:18px;background:#185adb;color:white;border:0;border-radius:9px;padding:12px 20px;font-weight:700;cursor:pointer}
#status{margin:16px 0}.job{padding:16px 0;border-top:1px solid #e8ebf2}.job h3{margin:0 0 5px}.job a{color:#1557c0}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#101827;color:#e7edf7;padding:16px;border-radius:10px;max-height:450px;overflow:auto}
@media(max-width:650px){body{padding:14px}.grid{grid-template-columns:1fr}.full{grid-column:auto}}
</style></head><body><main>
<div class="panel"><h1>Find your next role</h1><p class="muted">Search LinkedIn and other job boards with filters. Newest postings appear first.</p>
<form id="search" class="grid">
<div><label>Job title *</label><input name="title" required placeholder="e.g. Product Manager"></div>
<div><label>Location *</label><input name="location" required placeholder="e.g. United States, New York"></div>
<div class="full"><label>Keywords / skills</label><input name="keywords" placeholder="Python, SaaS, SQL"></div>
<div><label>Posted within</label><select name="posted_within"><option value="24h">Past 24 hours</option><option value="7d">Past 7 days</option><option value="30d">Past 30 days</option><option value="any">Any time</option></select></div>
<div><label>Employment type</label><select name="job_type"><option value="">Any</option><option value="fulltime">Full-time</option><option value="parttime">Part-time</option><option value="contract">Contract</option><option value="temporary">Temporary</option><option value="internship">Internship</option></select></div>
<div><label>LinkedIn company IDs (comma separated)</label><input name="company_ids" placeholder="163025, 1441"></div>
<div><label>Results per site</label><input name="results_per_site" type="number" min="1" max="100" value="25"></div>
<div><label>Job sites</label><div class="checks">
<label><input type="checkbox" name="sites" value="linkedin" checked> LinkedIn</label>
<label><input type="checkbox" name="sites" value="indeed"> Indeed</label>
<label><input type="checkbox" name="sites" value="glassdoor"> Glassdoor</label>
<label><input type="checkbox" name="sites" value="zip_recruiter"> ZipRecruiter</label>
<label><input type="checkbox" name="sites" value="naukri"> Naukri</label></div></div>
<div><label>Country for Indeed / Glassdoor</label><input name="country_indeed" value="usa"></div>
<div class="full checks">
<label><input type="checkbox" name="easy_apply"> LinkedIn Easy Apply only</label>
<label><input type="checkbox" name="remote"> Remote only</label>
<label><input type="checkbox" name="fetch_description"> Fetch full descriptions (slower)</label>
</div>
<button type="submit">Search jobs</button>
</form><div id="status" class="muted"></div><div id="results"></div><details><summary>View raw JSON response</summary><pre id="json"></pre></details>
</div></main>
<script>
const form=document.querySelector('#search'),status=document.querySelector('#status'),results=document.querySelector('#results');
form.addEventListener('submit',async e=>{
 e.preventDefault();status.textContent='Searching selected job boards…';results.innerHTML='';document.querySelector('#json').textContent='';
 const fd=new FormData(form),body={title:fd.get('title'),location:fd.get('location'),keywords:fd.get('keywords')||null,posted_within:fd.get('posted_within'),job_type:fd.get('job_type')||null,company_ids:(fd.get('company_ids')||'').split(',').map(x=>Number(x.trim())).filter(Boolean),results_per_site:Number(fd.get('results_per_site')),country_indeed:fd.get('country_indeed'),sites:fd.getAll('sites'),easy_apply:fd.has('easy_apply')?true:null,remote:fd.has('remote')?true:null,fetch_description:fd.has('fetch_description')};
 try{const res=await fetch('/api/search',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});const data=await res.json();if(!res.ok)throw Error(data.detail||'Search failed');
 status.textContent=data.count+' jobs found. Source errors: '+Object.keys(data.source_errors||{}).length;
 document.querySelector('#json').textContent=JSON.stringify(data,null,2);
 results.innerHTML=data.jobs.map(j=>'<article class="job"><h3>'+esc(j.title)+'</h3><div>'+esc(j.company?.name||'Company not provided')+' · '+esc(j.location||'Location not provided')+'</div><small class="muted">'+esc(j.source?.provider||'')+' · '+esc(j.posted_at||'Posting date not provided')+'</small><p><a target="_blank" rel="noopener" href="'+esc(j.source?.apply_url||j.source?.source_url||'#')+'">View job / apply</a></p></article>').join('')||'<p>No jobs found for these filters.</p>';
 }catch(err){status.textContent='Error: '+err.message}
});
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
</script></body></html>"""
