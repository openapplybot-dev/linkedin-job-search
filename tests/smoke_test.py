"""SQLite v2 warehouse ingestion smoke test; no network scraping is performed."""
import json
import os
import tempfile
from pathlib import Path

os.environ["OPENAPPLYBOT_DB"] = str(Path(tempfile.gettempdir()) / "openapplybot-smoke.sqlite3")

import app


def main():
    if Path(app.DB_PATH).exists():
        Path(app.DB_PATH).unlink()
    app.init_db()
    observed = app.now()
    con = app.connect()
    try:
        cur = con.execute(
            """INSERT INTO sources(source_key,provider,source_type,careers_url,parser_version)
               VALUES('jobspy:test','test','job_board','https://example.test/jobs','smoke-test')"""
        )
        source_id = cur.lastrowid
        run_id = app.create_run(con, source_id, observed, 0, 10)
        con.commit()
        record = app.save_record(
            con,
            "test",
            {
                "id": "job-123",
                "title": "Senior Python Engineer",
                "company": "Example Labs",
                "company_url": "https://example.test",
                "company_num_employees": "51-200",
                "company_rating": 4.5,
                "location": "Pune, Maharashtra, India",
                "job_url": "https://example.test/jobs/123",
                "job_url_direct": "https://example.test/apply/123",
                "description": "Build Python services and APIs.",
                "responsibilities": "Build and maintain services.",
                "qualifications": "Python and SQL",
                "job_type": "fulltime",
                "date_posted": "2026-12-01",
                "is_remote": False,
                "min_amount": 120000,
                "max_amount": 150000,
                "currency": "USD",
                "interval": "yearly",
                "skills": ["Python", "SQL"],
                "is_easy_apply": False,
            },
            run_id,
            observed,
        )
        con.commit()
        assert record["title"] == "Senior Python Engineer"
        assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM job_listings").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM payloads").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM job_terms").fetchone()[0] == 2
        assert con.execute("SELECT description FROM job_texts").fetchone()[0].startswith("Build Python")
        assert con.execute("SELECT COUNT(*) FROM compensation").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM job_fts").fetchone()[0] == 1
        print(json.dumps({"ok": True, "job": record["job_id"]}))
    finally:
        con.close()


if __name__ == "__main__":
    main()
