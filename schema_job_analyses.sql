-- Run this against your RDS instance before deploying job_analyzer

CREATE TABLE IF NOT EXISTS job_analyses (
    id                 INT AUTO_INCREMENT PRIMARY KEY,
    job_id             INT          NOT NULL,
    match_score        INT,
    match_reasons      TEXT,
    gap_analysis       TEXT,
    application_advice TEXT,
    model              VARCHAR(64),
    analyzed_at        DATETIME     DEFAULT NOW(),
    UNIQUE  KEY uq_job (job_id),
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
