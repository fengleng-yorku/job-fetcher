"""
lambda_function.py - job_fetcher
Triggered by EventBridge twice daily.
Fetches jobs from Adzuna API and inserts new records into RDS.
"""

import json
import logging
import os
from datetime import datetime, timezone

import boto3
import pymysql
import requests
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ── Config ────────────────────────────────────────────────────────────────────

SECRETS_MANAGER_SECRET_NAME = os.environ["SECRET_NAME"]   # e.g. "job-pipeline/db-credentials"
ADZUNA_SECRET_NAME           = os.environ["ADZUNA_SECRET_NAME"]  # e.g. "job-pipeline/adzuna"
AWS_REGION                   = os.environ.get("AWS_REGION", "ca-central-1")

SEARCH_QUERIES    = ["cloud engineer", "backend developer java", "platform engineer", "devops engineer"]
SEARCH_LOCATION   = "toronto"
SEARCH_COUNTRY    = "ca"
RESULTS_PER_PAGE  = 50    # Adzuna max
MAX_DAYS_OLD      = 1     # only fetch jobs posted in the last 24 hours

# ── Secrets Manager ───────────────────────────────────────────────────────────

def get_secret(secret_name: str) -> dict:
    client = boto3.client("secretsmanager", region_name=AWS_REGION)
    try:
        response = client.get_secret_value(SecretId=secret_name)
    except ClientError as e:
        logger.error("Failed to retrieve secret %s: %s", secret_name, e)
        raise
    return json.loads(response["SecretString"])

# ── Adzuna API ────────────────────────────────────────────────────────────────

def fetch_jobs(query: str, app_id: str, app_key: str) -> list[dict]:
    url = (
        f"https://api.adzuna.com/v1/api/jobs/{SEARCH_COUNTRY}/search/1"
        f"?app_id={app_id}"
        f"&app_key={app_key}"
        f"&results_per_page={RESULTS_PER_PAGE}"
        f"&what={requests.utils.quote(query)}"
        f"&where={SEARCH_LOCATION}"
        f"&sort_by=date"
        f"&max_days_old={MAX_DAYS_OLD}"
        f"&content-type=application/json"
    )
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    results = data.get("results", [])
    logger.info("Query '%s' returned %d results", query, len(results))
    return results


def parse_job(raw: dict, query: str) -> dict:
    """Extract and normalise fields from a single Adzuna result."""
    # Parse ISO8601 datetime string -> MySQL DATETIME string
    posted_at = None
    created_str = raw.get("created")
    if created_str:
        try:
            dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
            posted_at = dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass

    return {
        "adzuna_id":        str(raw.get("id", "")),
        "title":            raw.get("title", "")[:255],
        "company":          (raw.get("company") or {}).get("display_name", "")[:255],
        "location":         (raw.get("location") or {}).get("display_name", "")[:255],
        "description":      raw.get("description", ""),
        "url":              raw.get("redirect_url", "")[:1024],
        "salary_min":       raw.get("salary_min"),
        "salary_max":       raw.get("salary_max"),
        "salary_predicted": raw.get("salary_is_predicted"),
        "contract_time":    raw.get("contract_time", "")[:32],
        "contract_type":    raw.get("contract_type", "")[:32],
        "posted_at":        posted_at,
        "search_query":     query[:128],
    }

# ── RDS ───────────────────────────────────────────────────────────────────────

def get_db_connection(db_secret: dict):
    return pymysql.connect(
        host=db_secret["host"],
        user=db_secret["username"],
        password=db_secret["password"],
        database=db_secret.get("dbname", "job_pipeline"),
        port=int(db_secret.get("port", 3306)),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
        auth_plugin_map={"caching_sha2_password": "mysql_native_password"},  # add this line
    )


INSERT_SQL = """
    INSERT IGNORE INTO jobs
        (adzuna_id, title, company, location, description, url,
         salary_min, salary_max, salary_predicted,
         contract_time, contract_type, posted_at, search_query)
    VALUES
        (%(adzuna_id)s, %(title)s, %(company)s, %(location)s, %(description)s, %(url)s,
         %(salary_min)s, %(salary_max)s, %(salary_predicted)s,
         %(contract_time)s, %(contract_type)s, %(posted_at)s, %(search_query)s)
"""


def insert_jobs(conn, jobs: list[dict]) -> int:
    """Insert jobs using INSERT IGNORE (skips duplicates). Returns count of new rows inserted."""
    inserted = 0
    with conn.cursor() as cursor:
        for job in jobs:
            cursor.execute(INSERT_SQL, job)
            inserted += cursor.rowcount   # rowcount = 0 if duplicate, 1 if new
    conn.commit()
    return inserted

# ── Pipeline run log ──────────────────────────────────────────────────────────

def log_run_start(conn) -> int:
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO pipeline_runs (lambda_name, status) VALUES ('job_fetcher', 'success')"
        )
        conn.commit()
        return cursor.lastrowid


def log_run_finish(conn, run_id: int, jobs_fetched: int, jobs_inserted: int,
                   status: str = "success", error_msg: str = None):
    with conn.cursor() as cursor:
        cursor.execute(
            """UPDATE pipeline_runs
               SET status = %s,
                   jobs_fetched = %s,
                   jobs_analyzed = %s,
                   error_msg = %s,
                   finished_at = NOW()
               WHERE id = %s""",
            (status, jobs_fetched, jobs_inserted, error_msg, run_id)
        )
    conn.commit()

# ── Handler ───────────────────────────────────────────────────────────────────

def lambda_handler(event, context):
    logger.info("job_fetcher started")

    logger.info("Loading DB secret...")
    db_secret = get_secret(SECRETS_MANAGER_SECRET_NAME)
    logger.info("DB secret loaded")

    logger.info("Loading Adzuna secret...")
    adzuna_secret = get_secret(ADZUNA_SECRET_NAME)
    logger.info("Adzuna secret loaded")

    # Load secrets
    db_secret     = get_secret(SECRETS_MANAGER_SECRET_NAME)
    adzuna_secret = get_secret(ADZUNA_SECRET_NAME)
    app_id  = adzuna_secret["app_id"]
    app_key = adzuna_secret["app_key"]

    conn = get_db_connection(db_secret)
    run_id = log_run_start(conn)

    total_fetched  = 0
    total_inserted = 0

    try:
        seen_ids: set[str] = set()

        for query in SEARCH_QUERIES:
            try:
                raw_jobs = fetch_jobs(query, app_id, app_key)
            except Exception as e:
                logger.error("Failed to fetch query '%s': %s", query, e)
                continue

            parsed = []
            for raw in raw_jobs:
                job = parse_job(raw, query)
                if not job["adzuna_id"] or job["adzuna_id"] in seen_ids:
                    continue
                seen_ids.add(job["adzuna_id"])
                parsed.append(job)

            total_fetched += len(parsed)
            inserted = insert_jobs(conn, parsed)
            total_inserted += inserted
            logger.info("Query '%s': %d fetched, %d new inserted", query, len(parsed), inserted)

        log_run_finish(conn, run_id, total_fetched, total_inserted)
        logger.info("job_fetcher finished: %d fetched, %d inserted", total_fetched, total_inserted)

        return {
            "statusCode": 200,
            "body": {
                "jobs_fetched":  total_fetched,
                "jobs_inserted": total_inserted,
            }
        }

    except Exception as e:
        logger.exception("job_fetcher failed: %s", e)
        log_run_finish(conn, run_id, total_fetched, total_inserted,
                       status="error", error_msg=str(e)[:512])
        raise

    finally:
        conn.close()
