"""
lambda_function.py - job_analyzer
Reads pending jobs from RDS, fetches resume from S3,
calls Claude API to score each job, writes results back to RDS.
"""

import json
import logging
import os
from io import BytesIO

import zipfile
from xml.etree import ElementTree as ET

import boto3
import pymysql
import requests
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ── Config ────────────────────────────────────────────────────────────────────

SECRET_NAME          = os.environ["SECRET_NAME"]
ANTHROPIC_SECRET_NAME = os.environ["ANTHROPIC_SECRET_NAME"]
RESUME_BUCKET        = os.environ["RESUME_BUCKET"]
RESUME_KEY           = os.environ["RESUME_KEY"]
AWS_REGION           = os.environ.get("AWS_REGION", "ca-central-1")
CLAUDE_MODEL         = os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5-20251001")
BATCH_SIZE           = int(os.environ.get("BATCH_SIZE", "50"))
MIN_SCORE_FOR_COVER_LETTER = int(os.environ.get("MIN_SCORE", "70"))

SYSTEM_PROMPT = """You are a professional career advisor and technical recruiter with deep expertise in software engineering roles. Analyze the match between a candidate's resume and a job posting.

Respond ONLY with a valid JSON object in this exact format (no markdown, no extra text):
{
  "match_score": <integer 0-100>,
  "match_reason": "<2-3 sentences on why the candidate is a good fit>",
  "gap_analysis": "<2-3 sentences on skills or experience gaps>",
  "application_advice": "<1-2 sentences on whether to apply and how to position>"
}"""

COVER_LETTER_PROMPT = """Write a concise, tailored cover letter (3 paragraphs, under 250 words) for this job.

Instructions:
- Opening: specific reason for interest in this company/role
- Middle: 2 most relevant technical experiences from the resume
- Closing: call to action, mention PGWP eligibility (no sponsorship needed, up to 3 years)
- Tone: professional, direct, no fluff
- Do NOT start with "I am writing to..."

Respond with the cover letter text only, no subject line or salutation header."""

# ── Secrets Manager ───────────────────────────────────────────────────────────

def get_secret(secret_name: str) -> dict:
    client = boto3.client("secretsmanager", region_name=AWS_REGION)
    try:
        response = client.get_secret_value(SecretId=secret_name)
    except ClientError as e:
        logger.error("Failed to retrieve secret %s: %s", secret_name, e)
        raise
    return json.loads(response["SecretString"])

# ── Resume ────────────────────────────────────────────────────────────────────

def load_resume_text() -> str:
    s3 = boto3.client("s3", region_name=AWS_REGION)
    obj = s3.get_object(Bucket=RESUME_BUCKET, Key=RESUME_KEY)

    with zipfile.ZipFile(BytesIO(obj["Body"].read())) as z:
        xml = z.read("word/document.xml")

    root = ET.fromstring(xml)
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs = []
    for para in root.iter(f"{W}p"):
        text = "".join(t.text or "" for t in para.iter(f"{W}t"))
        if text.strip():
            paragraphs.append(text.strip())

    return "\n".join(paragraphs)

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
    )


def fetch_pending_jobs(conn, limit: int) -> list[dict]:
    with conn.cursor() as cursor:
        cursor.execute(
            """SELECT id, title, company, location, description,
                      salary_min, salary_max, contract_time, search_query, url
               FROM jobs
               WHERE status = 'pending'
               ORDER BY posted_at DESC
               LIMIT %s""",
            (limit,),
        )
        return cursor.fetchall()


def save_analysis(conn, job_id: int, result: dict, cover_letter: str = None):
    with conn.cursor() as cursor:
        cursor.execute(
            """UPDATE jobs
               SET match_score        = %s,
                   match_reason       = %s,
                   gap_analysis       = %s,
                   application_advice = %s,
                   cover_letter       = %s,
                   status             = 'analyzed',
                   analyzed_at        = NOW()
               WHERE id = %s""",
            (
                result["match_score"],
                result["match_reason"],
                result["gap_analysis"],
                result["application_advice"],
                cover_letter,
                job_id,
            ),
        )
    conn.commit()


def mark_job_error(conn, job_id: int, error: str):
    with conn.cursor() as cursor:
        cursor.execute(
            "UPDATE jobs SET status = 'error', error_msg = %s WHERE id = %s",
            (error[:512], job_id),
        )
    conn.commit()

# ── Pipeline run log ──────────────────────────────────────────────────────────

def log_run_start(conn) -> int:
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO pipeline_runs (lambda_name, status) VALUES ('job_analyzer', 'running')"
        )
        conn.commit()
        return cursor.lastrowid


def log_run_finish(conn, run_id: int, jobs_fetched: int, jobs_analyzed: int,
                   jobs_notified: int = 0, status: str = "success", error_msg: str = None):
    with conn.cursor() as cursor:
        cursor.execute(
            """UPDATE pipeline_runs
               SET status         = %s,
                   jobs_fetched   = %s,
                   jobs_analyzed  = %s,
                   jobs_notified  = %s,
                   error_msg      = %s,
                   finished_at    = NOW()
               WHERE id = %s""",
            (status, jobs_fetched, jobs_analyzed, jobs_notified, error_msg, run_id),
        )
    conn.commit()

# ── Claude API ────────────────────────────────────────────────────────────────

def call_claude(api_key: str, system: str, user_message: str) -> str:
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = {
        "model": CLAUDE_MODEL,
        "max_tokens": 1024,
        "system": system,
        "messages": [{"role": "user", "content": user_message}],
    }
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers=headers,
        json=body,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["content"][0]["text"].strip()


def analyze_job(api_key: str, resume_text: str, job: dict) -> dict:
    salary = "N/A"
    if job.get("salary_min") and job.get("salary_max"):
        salary = f"${job['salary_min']:,.0f} – ${job['salary_max']:,.0f} CAD"
    elif job.get("salary_min"):
        salary = f"${job['salary_min']:,.0f}+ CAD"

    user_message = (
        f"Candidate resume:\n\n{resume_text}\n\n"
        f"---\n\n"
        f"Job posting:\n"
        f"Title: {job['title']}\n"
        f"Company: {job['company']}\n"
        f"Location: {job['location']}\n"
        f"Contract: {job.get('contract_time') or 'N/A'}\n"
        f"Salary: {salary}\n\n"
        f"Description:\n{job['description']}"
    )

    raw = call_claude(api_key, SYSTEM_PROMPT, user_message)

    # Strip markdown code fences if present
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]

    return json.loads(raw.strip())


def generate_cover_letter(api_key: str, resume_text: str, job: dict) -> str:
    user_message = (
        f"Candidate resume:\n\n{resume_text}\n\n"
        f"---\n\n"
        f"Job posting:\n"
        f"Title: {job['title']}\n"
        f"Company: {job['company']}\n"
        f"Location: {job['location']}\n\n"
        f"Description:\n{job['description']}"
    )
    return call_claude(api_key, COVER_LETTER_PROMPT, user_message)

# ── SNS ───────────────────────────────────────────────────────────────────────

def send_sns_notification(topic_arn: str, high_score_jobs: list[dict]):
    if not high_score_jobs:
        return 0

    sns = boto3.client("sns", region_name=AWS_REGION)

    lines = [f"Job Pipeline Report — {len(high_score_jobs)} high-match job(s) found\n"]
    lines.append("=" * 60)

    for job in high_score_jobs:
        salary = "N/A"
        if job.get("salary_min") and job.get("salary_max"):
            salary = f"${job['salary_min']:,.0f} – ${job['salary_max']:,.0f} CAD"

        lines.append(f"\n[Score: {job['match_score']}] {job['title']}")
        lines.append(f"Company:  {job['company']}")
        lines.append(f"Location: {job['location']}")
        lines.append(f"Salary:   {salary}")
        lines.append(f"URL:      {job['url']}")
        lines.append(f"\nWhy you match:\n{job['match_reason']}")
        lines.append(f"\nGaps:\n{job['gap_analysis']}")
        lines.append(f"\nAdvice:\n{job['application_advice']}")
        if job.get("cover_letter"):
            lines.append(f"\nCover Letter Draft:\n{job['cover_letter']}")
        lines.append("\n" + "-" * 60)

    message = "\n".join(lines)

    sns.publish(
        TopicArn=topic_arn,
        Subject=f"Job Pipeline: {len(high_score_jobs)} high-match job(s) found",
        Message=message,
    )
    return len(high_score_jobs)

# ── Handler ───────────────────────────────────────────────────────────────────

def lambda_handler(event, context):
    logger.info("job_analyzer started")

    # send_notification_only mode: skip analysis, just send SNS for already-analyzed high-score jobs
    if event.get("send_notification_only"):
        db_secret = get_secret(SECRET_NAME)
        conn = get_db_connection(db_secret)
        with conn.cursor() as cursor:
            cursor.execute(
                """SELECT id, title, company, location, url,
                          salary_min, salary_max, match_score,
                          match_reason, gap_analysis, application_advice, cover_letter
                   FROM jobs
                   WHERE match_score >= %s
                   ORDER BY match_score DESC""",
                (MIN_SCORE_FOR_COVER_LETTER,)
            )
            jobs = cursor.fetchall()
        conn.close()
        topic_arn = os.environ.get("SNS_TOPIC_ARN", "")
        notified = send_sns_notification(topic_arn, jobs)
        logger.info("send_notification_only: %d jobs notified", notified)
        return {"statusCode": 200, "body": {"jobs_notified": notified}}

    db_secret       = get_secret(SECRET_NAME)
    anthropic_secret = get_secret(ANTHROPIC_SECRET_NAME)
    api_key         = anthropic_secret["api_key"]
    topic_arn       = os.environ.get("SNS_TOPIC_ARN", "")

    conn   = get_db_connection(db_secret)
    run_id = log_run_start(conn)

    jobs           = []
    total_analyzed = 0
    high_score_jobs = []

    try:
        resume_text = load_resume_text()
        logger.info("Resume loaded (%d chars)", len(resume_text))

        jobs = fetch_pending_jobs(conn, BATCH_SIZE)
        logger.info("Found %d pending jobs", len(jobs))

        if not jobs:
            log_run_finish(conn, run_id, 0, 0)
            return {"statusCode": 200, "body": {"jobs_found": 0, "jobs_analyzed": 0}}

        for job in jobs:
            try:
                result = analyze_job(api_key, resume_text, job)
                score  = result["match_score"]

                cover_letter = None
                if score >= MIN_SCORE_FOR_COVER_LETTER:
                    cover_letter = generate_cover_letter(api_key, resume_text, job)
                    logger.info("Cover letter generated for job %d (score=%d)", job["id"], score)

                save_analysis(conn, job["id"], result, cover_letter)
                total_analyzed += 1
                logger.info("Job %d [%s @ %s]: score=%d", job["id"], job["title"], job["company"], score)

                if score >= MIN_SCORE_FOR_COVER_LETTER:
                    job.update(result)
                    job["cover_letter"] = cover_letter
                    high_score_jobs.append(job)

            except Exception as e:
                logger.error("Failed to analyze job %d: %s", job["id"], e)
                mark_job_error(conn, job["id"], str(e))
                continue

        # Send SNS notification for high-score jobs
        notified = 0
        if topic_arn and high_score_jobs:
            notified = send_sns_notification(topic_arn, high_score_jobs)
            logger.info("SNS notification sent for %d jobs", notified)

        log_run_finish(conn, run_id, len(jobs), total_analyzed, notified)
        logger.info("job_analyzer finished: %d/%d analyzed, %d notified",
                    total_analyzed, len(jobs), notified)

        return {
            "statusCode": 200,
            "body": {
                "jobs_found":    len(jobs),
                "jobs_analyzed": total_analyzed,
                "jobs_notified": notified,
            },
        }

    except Exception as e:
        logger.exception("job_analyzer failed: %s", e)
        log_run_finish(conn, run_id, len(jobs), total_analyzed,
                       status="error", error_msg=str(e)[:512])
        raise

    finally:
        conn.close()