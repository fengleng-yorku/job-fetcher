# Job Pipeline

An automated serverless pipeline that fetches job postings from Adzuna, scores them against your resume using Claude AI, and emails you the best matches with a ready-to-send cover letter draft.

## Architecture

```
EventBridge (cron, twice daily)
        │
        ▼
  JOB_FETCHER Lambda
  ├── Pulls jobs from Adzuna API (4 search queries, Toronto)
  ├── Deduplicates by Adzuna ID
  └── Writes new jobs to RDS MySQL (status = 'pending')
        │
        ▼
  JOB_ANALYZER Lambda
  ├── Reads resume .docx from S3
  ├── Fetches pending jobs from RDS
  ├── Calls Claude Haiku to score each job (0–100 match score)
  ├── Generates a cover letter for jobs scoring ≥ 70
  ├── Writes results back to RDS (status = 'analyzed')
  └── Publishes high-score jobs to SNS → email notification
```

## Components

### JOB_FETCHER

Triggered by EventBridge on a schedule. Queries the Adzuna Jobs API for postings from the last 24 hours across four categories:

- `cloud engineer`
- `backend developer java`
- `platform engineer`
- `devops engineer`

Each query fetches up to 50 results. Duplicates are skipped via `INSERT IGNORE` on the `adzuna_id` column.

### JOB_ANALYZER

Reads the user's resume from S3 (`.docx` format, parsed from raw XML), then processes pending jobs in batches of 50. For each job:

1. Sends resume + job description to Claude (Haiku model) for structured scoring
2. Returns `match_score`, `match_reason`, `gap_analysis`, and `application_advice`
3. If score ≥ 70, generates a tailored cover letter draft
4. Saves everything back to the `jobs` table and sends an SNS email digest

## AWS Services Used

| Service | Purpose |
|---|---|
| Lambda | Compute for both functions |
| EventBridge | Scheduled triggers |
| RDS (MySQL) | Job storage and run logs |
| Secrets Manager | DB credentials, Adzuna API keys, Anthropic API key |
| S3 | Resume file storage |
| SNS | Email notifications |

## Environment Variables

### JOB_FETCHER

| Variable | Description |
|---|---|
| `SECRET_NAME` | Secrets Manager secret for RDS credentials |
| `ADZUNA_SECRET_NAME` | Secrets Manager secret for Adzuna `app_id` / `app_key` |
| `AWS_REGION` | AWS region (default: `ca-central-1`) |

### JOB_ANALYZER

| Variable | Description |
|---|---|
| `SECRET_NAME` | Secrets Manager secret for RDS credentials |
| `ANTHROPIC_SECRET_NAME` | Secrets Manager secret for Claude API key |
| `RESUME_BUCKET` | S3 bucket containing the resume |
| `RESUME_KEY` | S3 object key for the resume `.docx` file |
| `CLAUDE_MODEL` | Claude model ID (default: `claude-haiku-4-5-20251001`) |
| `BATCH_SIZE` | Jobs to analyze per invocation (default: `50`) |
| `MIN_SCORE` | Minimum score to trigger cover letter + notification (default: `70`) |
| `SNS_TOPIC_ARN` | SNS topic ARN for email alerts |

## Database Schema

The pipeline uses two tables:

**`jobs`** — one row per job posting, updated in-place as it moves through the pipeline:

```
adzuna_id, title, company, location, description, url,
salary_min, salary_max, salary_predicted,
contract_time, contract_type, posted_at, search_query,
status (pending → analyzed | error),
match_score, match_reason, gap_analysis, application_advice,
cover_letter, analyzed_at, error_msg
```

**`pipeline_runs`** — one row per Lambda invocation for observability:

```
lambda_name, status, jobs_fetched, jobs_analyzed, jobs_notified,
error_msg, started_at, finished_at
```

## Deployment

Each Lambda is packaged and deployed independently using its deploy script. Both scripts bundle dependencies for the `manylinux2014_x86_64` platform (Lambda's runtime environment).

```bash
# Deploy job fetcher
cd JOB_FETCHER
./deploy_fetcher.sh job_fetcher

# Deploy job analyzer
cd JOB_ANALYZER
./deploy_analyzer.sh JobAnalyzer
```

Requirements: AWS CLI configured with permissions to update Lambda functions.

## Notification Format

High-match jobs are delivered as a single SNS email digest containing, for each job:

- Match score and title
- Company, location, salary
- Why you match (2–3 sentences)
- Skill gaps (2–3 sentences)
- Application advice
- Cover letter draft (if score ≥ 70)
