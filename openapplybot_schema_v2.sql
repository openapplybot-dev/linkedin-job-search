-- OpenApplyBot universal job warehouse v2; SQLite >=3.38 with JSON and FTS5.
-- UTC timestamps as ISO 8601, amounts as decimal strings plus optional numeric search values.
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
BEGIN;
CREATE TABLE schema_version(version INTEGER PRIMARY KEY, installed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
INSERT INTO schema_version(version) VALUES(2);
CREATE TABLE companies(
 id INTEGER PRIMARY KEY, public_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL, legal_name TEXT,
 primary_domain TEXT, website_url TEXT, logo_url TEXT, description TEXT, industry TEXT,
 headquarters_city TEXT, headquarters_region TEXT, headquarters_country_code TEXT,
 employee_count INTEGER CHECK(employee_count>=0), employee_count_range TEXT, founded_year INTEGER,
 company_type TEXT, recruiting_agency INTEGER CHECK(recruiting_agency IN(0,1)),
 parent_company_id INTEGER REFERENCES companies(id), first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 extra_json TEXT CHECK(extra_json IS NULL OR json_valid(extra_json)));
CREATE INDEX company_domain ON companies(primary_domain);
CREATE TABLE company_identifiers(company_id INTEGER NOT NULL REFERENCES companies(id), namespace TEXT NOT NULL,
 external_id TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN(0,1)),
 PRIMARY KEY(namespace,external_id,company_id)) WITHOUT ROWID;
CREATE UNIQUE INDEX verified_company_identity ON company_identifiers(namespace,external_id) WHERE verified=1;
CREATE TABLE company_metrics(company_id INTEGER NOT NULL REFERENCES companies(id), metric TEXT NOT NULL,
 observed_at TEXT NOT NULL, source_key TEXT NOT NULL, value_json TEXT NOT NULL CHECK(json_valid(value_json)),
 PRIMARY KEY(company_id,metric,observed_at,source_key)) WITHOUT ROWID;
CREATE TABLE sources(id INTEGER PRIMARY KEY, source_key TEXT NOT NULL UNIQUE, provider TEXT NOT NULL,
 source_type TEXT NOT NULL CHECK(source_type IN('employer','ats','job_board','aggregator','agency','other')),
 company_id INTEGER REFERENCES companies(id), tenant_key TEXT, careers_url TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN(0,1)), policy_status TEXT NOT NULL DEFAULT 'unreviewed',
 parser_version TEXT, settings_json TEXT CHECK(settings_json IS NULL OR json_valid(settings_json)));
CREATE TABLE scrape_runs(id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES sources(id),
 started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL CHECK(status IN('running','success','partial','failed','restricted')),
 scan_kind TEXT NOT NULL CHECK(scan_kind IN('full','incremental','detail_retry')),
 pagination_state TEXT NOT NULL DEFAULT 'unknown' CHECK(pagination_state IN('verified','exhausted_uncounted','mismatch','unknown','not_applicable')),
 reported_total INTEGER CHECK(reported_total>=0), observed_total INTEGER CHECK(observed_total>=0), pages INTEGER CHECK(pages>=0),
 error_code TEXT, diagnostics_json TEXT CHECK(diagnostics_json IS NULL OR json_valid(diagnostics_json)), UNIQUE(id,source_id));
CREATE INDEX runs_source_time ON scrape_runs(source_id,started_at DESC);
CREATE TABLE source_checkpoints(source_id INTEGER NOT NULL REFERENCES sources(id), stream TEXT NOT NULL,
 cursor_json TEXT CHECK(cursor_json IS NULL OR json_valid(cursor_json)), watermark TEXT,
 run_id INTEGER, updated_at TEXT NOT NULL, PRIMARY KEY(source_id,stream),
 FOREIGN KEY(run_id,source_id) REFERENCES scrape_runs(id,source_id)) WITHOUT ROWID;
CREATE TABLE jobs(id INTEGER PRIMARY KEY, public_id TEXT NOT NULL UNIQUE, company_id INTEGER REFERENCES companies(id),
 title TEXT NOT NULL, normalized_title TEXT, department TEXT, team TEXT, job_family TEXT, seniority TEXT,
 work_mode TEXT CHECK(work_mode IN('onsite','hybrid','remote','remote_optional','other')),
 office_days_per_week INTEGER CHECK(office_days_per_week BETWEEN 0 AND 7),
 hours_per_week REAL CHECK(hours_per_week>=0 AND hours_per_week<=168), shift TEXT, contract_duration TEXT,
 experience_min_months INTEGER CHECK(experience_min_months>=0), experience_max_months INTEGER CHECK(experience_max_months>=0),
 visa_sponsorship INTEGER CHECK(visa_sponsorship IN(0,1)), relocation INTEGER CHECK(relocation IN(0,1)),
 paid INTEGER CHECK(paid IN(0,1)), openings INTEGER CHECK(openings>=0),
 work_authorization TEXT, travel_requirement TEXT, security_clearance TEXT,
 posted_at TEXT, reposted_at TEXT, source_modified_at TEXT, valid_through TEXT, start_date TEXT,
 first_seen_at TEXT NOT NULL,last_seen_at TEXT NOT NULL,last_verified_at TEXT,closed_at TEXT,
 lifecycle TEXT NOT NULL DEFAULT 'unknown' CHECK(lifecycle IN('active','missing','closed','unknown')),
 language_code TEXT, extra_json TEXT CHECK(extra_json IS NULL OR json_valid(extra_json)),
 CHECK(experience_min_months IS NULL OR experience_max_months IS NULL OR experience_min_months<=experience_max_months));
CREATE INDEX jobs_company ON jobs(company_id,lifecycle,posted_at DESC);
CREATE INDEX jobs_active_date ON jobs(posted_at DESC,id DESC) WHERE lifecycle='active';
CREATE INDEX jobs_active_mode ON jobs(work_mode,posted_at DESC,id DESC) WHERE lifecycle='active';
CREATE TABLE job_listings(id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id),
 source_id INTEGER NOT NULL REFERENCES sources(id), source_job_key TEXT NOT NULL, external_job_id TEXT,
 requisition_id TEXT, source_url TEXT NOT NULL, canonical_url TEXT, apply_url TEXT,
 apply_kind TEXT CHECK(apply_kind IN('employer','ats','board','external','unknown')),
 direct_apply INTEGER CHECK(direct_apply IN(0,1)), easy_apply INTEGER CHECK(easy_apply IN(0,1)),
 first_seen_at TEXT NOT NULL,last_seen_at TEXT NOT NULL,last_checked_at TEXT,
 source_created_at TEXT,source_posted_at TEXT,source_modified_at TEXT,valid_through TEXT,closed_at TEXT,
 lifecycle TEXT NOT NULL DEFAULT 'unknown' CHECK(lifecycle IN('active','missing','closed','unknown')),
 detail_state TEXT NOT NULL DEFAULT 'not_attempted' CHECK(detail_state IN('not_attempted','fetched','partial','failed','restricted')),
 last_seen_run_id INTEGER, UNIQUE(source_id,source_job_key), UNIQUE(id,source_id),
 FOREIGN KEY(last_seen_run_id,source_id) REFERENCES scrape_runs(id,source_id));
CREATE INDEX listing_job ON job_listings(job_id,lifecycle);
CREATE INDEX listing_canonical ON job_listings(canonical_url);
CREATE INDEX listing_requisition ON job_listings(source_id,requisition_id);
CREATE INDEX listing_retry ON job_listings(source_id,detail_state,last_checked_at) WHERE detail_state<>'fetched';
CREATE TABLE payloads(id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE CHECK(length(sha256)=64),
 encoding TEXT NOT NULL CHECK(encoding IN('json','json+gzip','html+gzip','text+gzip')),
 body BLOB, archive_path TEXT, byte_count INTEGER NOT NULL CHECK(byte_count>=0),
 CHECK((body IS NOT NULL)+(archive_path IS NOT NULL)=1));
CREATE TABLE observations(id INTEGER PRIMARY KEY, listing_id INTEGER NOT NULL, source_id INTEGER NOT NULL,
 run_id INTEGER NOT NULL, payload_id INTEGER REFERENCES payloads(id), observed_at TEXT NOT NULL,
 observation_kind TEXT NOT NULL CHECK(observation_kind IN('listing','detail','closure','error')),
 http_status INTEGER CHECK(http_status BETWEEN 100 AND 599), fetch_state TEXT NOT NULL,
 final_url TEXT, parser_version TEXT, content_hash TEXT, changed_fields_json TEXT CHECK(changed_fields_json IS NULL OR json_valid(changed_fields_json)),
 FOREIGN KEY(listing_id,source_id) REFERENCES job_listings(id,source_id), FOREIGN KEY(run_id,source_id) REFERENCES scrape_runs(id,source_id));
CREATE INDEX obs_listing_time ON observations(listing_id,observed_at DESC);
CREATE INDEX obs_run ON observations(run_id);
CREATE TABLE field_evidence(job_id INTEGER NOT NULL REFERENCES jobs(id), field_path TEXT NOT NULL,
 observation_id INTEGER NOT NULL REFERENCES observations(id),
 state TEXT NOT NULL CHECK(state IN('observed','explicit_null','not_exposed','not_requested','unresolved','fetch_failed','restricted','not_applicable','inferred')),
 method TEXT NOT NULL CHECK(method IN('source','normalized','rule','model','manual')),
 confidence REAL CHECK(confidence BETWEEN 0 AND 1), value_json TEXT CHECK(value_json IS NULL OR json_valid(value_json)),
 evidence_ref TEXT, checked_at TEXT NOT NULL, PRIMARY KEY(job_id,field_path,observation_id),
 CHECK(state NOT IN('observed','inferred') OR value_json IS NOT NULL)) WITHOUT ROWID;
CREATE TABLE job_texts(job_id INTEGER NOT NULL REFERENCES jobs(id), language_code TEXT NOT NULL,
 description TEXT, description_html TEXT, responsibilities TEXT, qualifications TEXT,
 preferred_qualifications TEXT, education TEXT, experience_text TEXT, benefits_text TEXT,
 application_instructions TEXT, working_conditions TEXT, summary TEXT,
 observation_id INTEGER REFERENCES observations(id), PRIMARY KEY(job_id,language_code)) WITHOUT ROWID;
CREATE TABLE locations(id INTEGER PRIMARY KEY, location_key TEXT NOT NULL UNIQUE, raw_label TEXT,
 city TEXT, region TEXT, region_code TEXT, country_code TEXT, postal_code TEXT, street_address TEXT,
 latitude REAL CHECK(latitude BETWEEN -90 AND 90), longitude REAL CHECK(longitude BETWEEN -180 AND 180),
 timezone TEXT, geocode_provider TEXT, geocode_confidence REAL CHECK(geocode_confidence BETWEEN 0 AND 1));
CREATE TABLE job_locations(job_id INTEGER NOT NULL REFERENCES jobs(id),location_id INTEGER NOT NULL REFERENCES locations(id),
 role TEXT NOT NULL CHECK(role IN('worksite','remote_eligible','remote_excluded','other')),
 observation_id INTEGER REFERENCES observations(id),PRIMARY KEY(job_id,location_id,role)) WITHOUT ROWID;
CREATE INDEX job_location_filter ON job_locations(location_id,role,job_id);
CREATE INDEX locations_country_city ON locations(country_code,city);
CREATE TABLE job_employment_types(job_id INTEGER NOT NULL REFERENCES jobs(id),employment_type TEXT NOT NULL,
 observation_id INTEGER REFERENCES observations(id),PRIMARY KEY(job_id,employment_type)) WITHOUT ROWID;
CREATE INDEX employment_filter ON job_employment_types(employment_type,job_id);
CREATE TABLE compensation(id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), observation_id INTEGER REFERENCES observations(id),
 component TEXT NOT NULL CHECK(component IN('base','bonus','equity','commission','stipend','total','other')),
 currency TEXT CHECK(currency IS NULL OR length(currency)=3), pay_period TEXT CHECK(pay_period IN('hour','day','week','biweek','month','quarter','year','contract','other')),
 amount_exact TEXT,min_exact TEXT,max_exact TEXT,raw_text TEXT, annual_min_usd REAL,annual_max_usd REAL,
 fx_rate TEXT,fx_date TEXT,annualization_basis TEXT,location_id INTEGER REFERENCES locations(id),
 method TEXT NOT NULL CHECK(method IN('source','normalized','rule','model','manual')),
 CHECK(annual_min_usd IS NULL OR annual_min_usd>=0), CHECK(annual_max_usd IS NULL OR annual_max_usd>=0),
 CHECK(annual_min_usd IS NULL OR annual_max_usd IS NULL OR annual_min_usd<=annual_max_usd));
CREATE INDEX comp_job ON compensation(job_id);
CREATE INDEX comp_filter ON compensation(component,annual_min_usd,annual_max_usd,job_id);
CREATE TABLE terms(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,namespace TEXT NOT NULL DEFAULT 'local', term_key TEXT NOT NULL,label TEXT NOT NULL, UNIQUE(kind,namespace,term_key));
CREATE TABLE job_terms(job_id INTEGER NOT NULL REFERENCES jobs(id), term_id INTEGER NOT NULL REFERENCES terms(id),
 role TEXT NOT NULL DEFAULT 'mentioned', observation_id INTEGER REFERENCES observations(id),confidence REAL CHECK(confidence BETWEEN 0 AND 1),
 PRIMARY KEY(job_id,term_id,role)) WITHOUT ROWID;
CREATE INDEX term_filter ON job_terms(term_id,role,job_id);
CREATE TABLE company_terms(company_id INTEGER NOT NULL REFERENCES companies(id),term_id INTEGER NOT NULL REFERENCES terms(id),
 role TEXT NOT NULL,first_seen_at TEXT,last_seen_at TEXT,confidence REAL CHECK(confidence BETWEEN 0 AND 1),
 PRIMARY KEY(company_id,term_id,role)) WITHOUT ROWID;
CREATE TABLE job_events(id INTEGER PRIMARY KEY,job_id INTEGER NOT NULL REFERENCES jobs(id),listing_id INTEGER REFERENCES job_listings(id),
 observation_id INTEGER REFERENCES observations(id), event_type TEXT NOT NULL CHECK(event_type IN('discovered','updated','reposted','missing','closed','reopened','merged','split')),
 occurred_at TEXT NOT NULL,event_key TEXT NOT NULL UNIQUE,details_json TEXT CHECK(details_json IS NULL OR json_valid(details_json)));
CREATE INDEX events_job ON job_events(job_id,occurred_at DESC);
CREATE TABLE dedup_candidates(job_a INTEGER NOT NULL REFERENCES jobs(id),job_b INTEGER NOT NULL REFERENCES jobs(id),
 score REAL CHECK(score BETWEEN 0 AND 1),decision TEXT NOT NULL CHECK(decision IN('pending','same','different')),evidence_json TEXT CHECK(evidence_json IS NULL OR json_valid(evidence_json)),
 checked_at TEXT NOT NULL,CHECK(job_a<job_b),PRIMARY KEY(job_a,job_b)) WITHOUT ROWID;
CREATE TABLE job_search(job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,title TEXT NOT NULL,
 company TEXT,description TEXT,skills TEXT,locations TEXT);
CREATE VIRTUAL TABLE job_fts USING fts5(title,company,description,skills,locations,content='job_search',content_rowid='job_id',tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER job_search_ai AFTER INSERT ON job_search BEGIN
 INSERT INTO job_fts(rowid,title,company,description,skills,locations) VALUES(new.job_id,new.title,new.company,new.description,new.skills,new.locations); END;
CREATE TRIGGER job_search_ad AFTER DELETE ON job_search BEGIN
 INSERT INTO job_fts(job_fts,rowid,title,company,description,skills,locations) VALUES('delete',old.job_id,old.title,old.company,old.description,old.skills,old.locations); END;
CREATE TRIGGER job_search_au AFTER UPDATE ON job_search BEGIN
 INSERT INTO job_fts(job_fts,rowid,title,company,description,skills,locations) VALUES('delete',old.job_id,old.title,old.company,old.description,old.skills,old.locations);
 INSERT INTO job_fts(rowid,title,company,description,skills,locations) VALUES(new.job_id,new.title,new.company,new.description,new.skills,new.locations); END;
CREATE VIEW active_jobs AS SELECT j.*,c.name AS company_name,c.primary_domain AS company_domain FROM jobs j LEFT JOIN companies c ON c.id=j.company_id WHERE j.lifecycle='active';
CREATE VIEW unresolved_listings AS SELECT l.* FROM job_listings l WHERE l.detail_state IN('partial','failed','restricted','not_attempted');
COMMIT;
