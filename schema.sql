-- Job Pipeline Schema
-- Database: job_pipeline

CREATE DATABASE IF NOT EXISTS job_pipeline
    CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

USE job_pipeline;

-- ── jobs ──────────────────────────────────────────────────────────────────────
-- One row per unique job posting. Status progresses: pending → analyzed | error

CREATE TABLE IF NOT EXISTS jobs (
    id                  INT UNSIGNED     NOT NULL AUTO_INCREMENT,
    adzuna_id           VARCHAR(64)      NOT NULL,
    title               VARCHAR(255)     NOT NULL DEFAULT '',
    company             VARCHAR(255)     NOT NULL DEFAULT '',
    location            VARCHAR(255)     NOT NULL DEFAULT '',
    description         TEXT,
    url                 VARCHAR(1024)    NOT NULL DEFAULT '',
    salary_min          DECIMAL(12, 2)   DEFAULT NULL,
    salary_max          DECIMAL(12, 2)   DEFAULT NULL,
    salary_predicted    TINYINT(1)       DEFAULT NULL,
    contract_time       VARCHAR(32)      NOT NULL DEFAULT '',
    contract_type       VARCHAR(32)      NOT NULL DEFAULT '',
    posted_at           DATETIME         DEFAULT NULL,
    search_query        VARCHAR(128)     NOT NULL DEFAULT '',

    -- Analysis results (populated by job_analyzer)
    status              ENUM('pending', 'analyzed', 'error') NOT NULL DEFAULT 'pending',
    match_score         TINYINT UNSIGNED DEFAULT NULL,        -- 0–100
    match_reason        TEXT             DEFAULT NULL,
    gap_analysis        TEXT             DEFAULT NULL,
    application_advice  TEXT             DEFAULT NULL,
    cover_letter        TEXT             DEFAULT NULL,
    analyzed_at         DATETIME         DEFAULT NULL,
    error_msg           VARCHAR(512)     DEFAULT NULL,

    created_at          DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP,

    PRIMARY KEY (id),
    UNIQUE KEY uq_adzuna_id (adzuna_id),
    INDEX idx_status     (status),
    INDEX idx_posted_at  (posted_at),
    INDEX idx_match_score (match_score)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;


-- ── pipeline_runs ─────────────────────────────────────────────────────────────
-- One row per Lambda invocation, for observability and debugging

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id              INT UNSIGNED    NOT NULL AUTO_INCREMENT,
    lambda_name     VARCHAR(64)     NOT NULL,
    status          VARCHAR(32)     NOT NULL DEFAULT 'running',  -- running | success | error
    jobs_fetched    INT UNSIGNED    NOT NULL DEFAULT 0,
    jobs_analyzed   INT UNSIGNED    NOT NULL DEFAULT 0,
    jobs_notified   INT UNSIGNED    NOT NULL DEFAULT 0,
    error_msg       VARCHAR(512)    DEFAULT NULL,
    started_at      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at     DATETIME        DEFAULT NULL,

    PRIMARY KEY (id),
    INDEX idx_lambda_name (lambda_name),
    INDEX idx_started_at  (started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
