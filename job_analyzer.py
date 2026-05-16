"""
job_analyzer.py
Triggered by EventBridge after job_fetcher completes.
Reads unanalyzed jobs from RDS, fetches resume from S3,
calls Claude API to analyze job-resume match, stores results in job_analyses.
"""

import json
import logging
import os
from io import BytesIO

import anthropic
import boto3
import pymysql
from botocore.exceptions import ClientError
from docx import Document

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ── Config ─────────────────────────────────────────────────────────────────────

SECRETS_MANAGER_SECRET_NAME = os.environ["SECRET_NAME"]
AWS_REGION                   = os.environ.get("AWS_REGION", "ca-central-1")
RESUME_BUCKET                = os.environ["RESUME_BUCKET"]
RESUME_KEY                   = os.environ["RESUME_KEY"]
CLAUDE_MODEL                 = os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5")
BATCH_SIZE                   = int(os.environ.get("BATCH_SIZE", "50"))

SYSTEM_PROMPT = (
    "You are a professional career advisor and technical recruiter with deep expertise "
    "in software engineering roles. Analyze the match between a candidate's resume and "
    "a job posting.\n\n"
    "Respond ONLY with a valid JSON object in this exact format:\n"
    "{\n"
    '  "match_score": <integer 0-100>,\n'
    '  "match_reasons": "<2-3 sentences on why the candidate is a good fit>",\n'
    '  "gap_analysis": "<2-3 sentences on skills or experience gaps>",\n'
    '  "application_advice": "<1-2 sentences on whether to apply and how to position>"\n'
    "}"
)

# ── Secrets Manager ────────────────────────────────────────────────────────────

def get_secret(secret_name: str) -> dict:
    client = boto3.client("secretsmanager", region_name=AWS_REGION)
    try:
        response = client.get_secret_value(SecretId=secret_name)
    except ClientError as e:
        logger.error("Failed to retrieve secret %s: %s", secret_name, e)
        raise
    return json.loads(response["SecretString"])

# ── Resume ─────────────────────────────────────────────────────────────────────

def load_resume_text() -> str:
    s3 = boto3.client("s3", region_name=AWS_REGION)
    obj = s3.get_object(Bucket=RESUME_BUCKET, Key=RESUME_KEY)
    doc = Document(BytesIO(obj["Body"].read()))
    return "\n".join(p.text for p in doc.paragraphs if p.text.strip())

# ── RDS ────────────────────────────────────────────────────────────────────────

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
        auth_plugin_map={"caching_sha2_password": "mysql_native_password"},
    )


def fetch_unanalyzed_jobs(conn, limit: int) -> list[dict]:
    with conn.cursor() as cursor:
        cursor.execute(
            """SELECT j.id, j.title, j.company, j.location, j.description,
                      j.salary_min, j.salary_max, j.contract_time, j.search_query
               FROM jobs j
               LEFT JOIN job_analyses ja ON ja.job_id = j.id
               WHERE ja.id IS NULL
               ORDER BY j.posted_at DESC
               LIMIT %s""",
            (limit,),
        )
        return cursor.fetchall()


def insert_analysis(conn, job_id: int, result: dict, model: str):
    with conn.cursor() as cursor:
        cursor.execute(
            """INSERT INTO job_analyses
                   (job_id, match_score, match_reasons, gap_analysis, application_advice, model)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON DUPLICATE KEY UPDATE
                   match_score        = VALUES(match_score),
                   match_reasons      = VALUES(match_reasons),
                   gap_analysis       = VALUES(gap_analysis),
                   application_advice = VALUES(application_advice),
                   model              = VALUES(model),
                   analyzed_at        = NOW()""",
            (
                job_id,
                result["match_score"],
                result["match_reasons"],
                result["gap_analysis"],
                result["application_advice"],
                model,
            ),
        )
    conn.commit()

# ── Pipeline run log ───────────────────────────────────────────────────────────

def log_run_start(conn) -> int:
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO pipeline_runs (lambda_name, status) VALUES ('job_analyzer', 'running')"
        )
        conn.commit()
        return cursor.lastrowid


def log_run_finish(conn, run_id: int, jobs_fetched: int, jobs_analyzed: int,
                   status: str = "success", error_msg: str = None):
    with conn.cursor() as cursor:
        cursor.execute(
            """UPDATE pipeline_runs
               SET status       = %s,
                   jobs_fetched = %s,
                   jobs_analyzed = %s,
                   error_msg    = %s,
                   finished_at  = NOW()
               WHERE id = %s""",
            (status, jobs_fetched, jobs_analyzed, error_msg, run_id),
        )
    conn.commit()

# ── Claude analysis ────────────────────────────────────────────────────────────

def analyze_job(client: anthropic.Anthropic, resume_text: str, job: dict) -> dict:
    """
    Call Claude to score a single job against the resume.
    The resume block is marked for prompt caching — after the first call within
    this Lambda invocation the prefix is cached, saving ~90% on subsequent calls.
    """
    salary = "N/A"
    if job.get("salary_min") and job.get("salary_max"):
        salary = f"${job['salary_min']:,.0f} – ${job['salary_max']:,.0f}"
    elif job.get("salary_min"):
        salary = f"${job['salary_min']:,.0f}+"

    job_text = (
        f"Title: {job['title']}\n"
        f"Company: {job['company']}\n"
        f"Location: {job['location']}\n"
        f"Contract: {job.get('contract_time') or 'N/A'}\n"
        f"Salary: {salary}\n\n"
        f"Description:\n{job['description']}"
    )

    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=512,
        system=SYSTEM_PROMPT,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        # Resume is the same for every job — cache this prefix.
                        "text": f"Candidate resume:\n\n{resume_text}\n\nAnalyze the following job posting for this candidate:",
                        "cache_control": {"type": "ephemeral"},
                    },
                    {
                        "type": "text",
                        "text": job_text,
                    },
                ],
            }
        ],
    )

    logger.info(
        "Job %d (%s): cache_read=%d cache_creation=%d output=%d",
        job["id"],
        job["title"][:40],
        response.usage.cache_read_input_tokens,
        response.usage.cache_creation_input_tokens,
        response.usage.output_tokens,
    )

    raw = response.content[0].text.strip()
    # Strip markdown code fences if Claude wraps the JSON
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    return json.loads(raw.strip())

# ── Handler ────────────────────────────────────────────────────────────────────

def lambda_handler(event, context):
    logger.info("job_analyzer started")

    db_secret = get_secret(SECRETS_MANAGER_SECRET_NAME)
    conn = get_db_connection(db_secret)
    run_id = log_run_start(conn)

    total_analyzed = 0
    jobs = []

    try:
        resume_text = load_resume_text()
        logger.info("Resume loaded (%d chars)", len(resume_text))

        jobs = fetch_unanalyzed_jobs(conn, BATCH_SIZE)
        logger.info("Found %d unanalyzed jobs", len(jobs))

        if not jobs:
            log_run_finish(conn, run_id, 0, 0)
            return {"statusCode": 200, "body": {"jobs_found": 0, "jobs_analyzed": 0}}

        # ANTHROPIC_API_KEY is read from the Lambda environment variable
        claude = anthropic.Anthropic()

        for job in jobs:
            try:
                result = analyze_job(claude, resume_text, job)
                insert_analysis(conn, job["id"], result, CLAUDE_MODEL)
                total_analyzed += 1
                logger.info(
                    "Analyzed job %d (%s @ %s): score=%d",
                    job["id"], job["title"], job["company"], result["match_score"],
                )
            except Exception as e:
                logger.error("Failed to analyze job %d: %s", job["id"], e)
                continue

        log_run_finish(conn, run_id, len(jobs), total_analyzed)
        logger.info("job_analyzer finished: %d/%d analyzed", total_analyzed, len(jobs))

        return {
            "statusCode": 200,
            "body": {
                "jobs_found":    len(jobs),
                "jobs_analyzed": total_analyzed,
            },
        }

    except Exception as e:
        logger.exception("job_analyzer failed: %s", e)
        log_run_finish(conn, run_id, len(jobs), total_analyzed,
                       status="error", error_msg=str(e)[:512])
        raise

    finally:
        conn.close()
