-- Dump of a journal written by the agent at c8f42e9 (made-up runs).
BEGIN TRANSACTION;
CREATE TABLE diagnostics (
            run_id       INTEGER PRIMARY KEY,
            repo         TEXT NOT NULL,
            workflow     TEXT,
            branch       TEXT,
            cause        TEXT,
            confidence   REAL,
            fix          TEXT,
            evidence     TEXT,
            status       TEXT NOT NULL,
            processed_at TEXT NOT NULL
        );
INSERT INTO "diagnostics" VALUES(1,'o/r','ci.yml','main','c',0.9,'f','["boom"]','diagnosed','2026-12-28T02:04:04Z');
INSERT INTO "diagnostics" VALUES(2,'o/r','ci.yml','main','c',0.9,'f','["boom"]','notify_error','2026-12-28T02:04:04Z');
CREATE TABLE fix_proposals (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            source         TEXT NOT NULL,       -- "github" (v2)
            source_ref     TEXT NOT NULL,       -- run_id as text
            repo           TEXT NOT NULL,
            base_branch    TEXT,
            base_sha       TEXT,
            head_branch    TEXT,                -- pipeline-doctor/fix-<run_id> (pr mode)
            status         TEXT NOT NULL,       -- skipped | no_fix | rejected | proposed | pr_opened | error
            reason         TEXT,                -- reason code, NULL for proposed/pr_opened
            files          TEXT,                -- JSON list of edited (or candidate) paths
            diff           TEXT,                -- guarded diff, only for proposed/pr_opened
            pr_number      INTEGER,
            pr_url         TEXT,
            model          TEXT,
            prompt_version TEXT,
            created_at     TEXT NOT NULL,
            UNIQUE (source, source_ref)
        );
CREATE TABLE jenkins_diagnostics (
            build_key    TEXT PRIMARY KEY,      -- build_url(base, job, number)
            instance     TEXT NOT NULL,         -- base URL
            job          TEXT NOT NULL,         -- job path as configured ("team/app/main")
            number       INTEGER NOT NULL,
            cause        TEXT,
            confidence   REAL,
            fix          TEXT,
            evidence     TEXT,                  -- JSON list
            status       TEXT NOT NULL,
            processed_at TEXT NOT NULL
        );
INSERT INTO "jenkins_diagnostics" VALUES('https://jenkins.lan/job/app/7/','https://jenkins.lan','app',7,'c',0.9,'f','["boom"]','notify_error','2026-12-28T02:04:05Z');
DELETE FROM "sqlite_sequence";
COMMIT;
