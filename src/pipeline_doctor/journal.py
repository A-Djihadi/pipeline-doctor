"""Journal des diagnostics (SQLite, stdlib) : idempotence + historique.

Chaque run CI en echec est traite une seule fois : son id est enregistre,
pour ne jamais re-notifier le meme echec au passage suivant. L'historique
(posologie) servira de base a la session 4 (journal des diagnostics).

Exceptions, reprises plus tard, `MAX_NOTIFY_ATTEMPTS` essais au plus par run, de plus en plus espaces :
- une alerte Slack qui n'est pas partie (`notify_error`, puis `notify_failed`) ;
- un log illisible (`log_error`, puis `log_failed`).
"""
import calendar
import json
import sqlite3
import time

MAX_NOTIFY_ATTEMPTS = 5
# Attente minimale apres chaque essai rate, en minutes. Avec un passage toutes les 5 minutes, les
# essais tombent a 0, 5, 20, 55 et 120 minutes. Une minute de marge : l'heure notee est celle de
# la fin de l'essai, pas du debut du passage.
RETRY_DELAYS = (4, 14, 34, 64)
NOTIFY_PENDING = "notify_error"    # sera repris
NOTIFY_FAILED = "notify_failed"    # abandon, etat final
LOG_PENDING = "log_error"          # log illisible, sera repris
LOG_FAILED = "log_failed"          # abandon, etat final
_PENDING = (NOTIFY_PENDING, LOG_PENDING)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()))


def init(path: str) -> sqlite3.Connection:
    """Ouvre (et cree si besoin) la base, retourne la connexion."""
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS diagnostics (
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
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jenkins_diagnostics (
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
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fix_proposals (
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
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notify_attempts (
            source       TEXT NOT NULL,         -- "github" | "jenkins"
            source_ref   TEXT NOT NULL,         -- run_id as text, or build_key
            attempts     INTEGER NOT NULL,      -- failed attempts so far
            PRIMARY KEY (source, source_ref)
        )
        """
    )
    conn.commit()
    return conn


def run_status(conn: sqlite3.Connection, run_id) -> str | None:
    row = conn.execute("SELECT status FROM diagnostics WHERE run_id = ?", (run_id,)).fetchone()
    return row[0] if row else None


def is_processed(conn: sqlite3.Connection, run_id) -> bool:
    """Faux si le run est inconnu, ou s'il doit etre repris."""
    return run_status(conn, run_id) not in (None, *_PENDING)


def set_run_status(conn: sqlite3.Connection, run_id, status):
    conn.execute("UPDATE diagnostics SET status = ?, processed_at = ? WHERE run_id = ?",
                 (status, _now(), run_id))
    conn.commit()


def _count_failure(conn: sqlite3.Connection, source, source_ref) -> bool:
    """Compte un essai rate ; vrai si c'etait le dernier."""
    conn.execute(
        "INSERT INTO notify_attempts (source, source_ref, attempts) VALUES (?, ?, 1) "
        "ON CONFLICT (source, source_ref) DO UPDATE SET attempts = attempts + 1",
        (source, str(source_ref)),
    )
    conn.commit()
    attempts = conn.execute(
        "SELECT attempts FROM notify_attempts WHERE source = ? AND source_ref = ?",
        (source, str(source_ref)),
    ).fetchone()[0]
    return attempts >= MAX_NOTIFY_ATTEMPTS


def is_waiting(conn: sqlite3.Connection, source, source_ref) -> bool:
    """Vrai si le dernier essai rate est trop recent pour recommencer."""
    table, key = (("diagnostics", "run_id") if source == "github"
                  else ("jenkins_diagnostics", "build_key"))
    last = conn.execute(f"SELECT processed_at FROM {table} WHERE {key} = ?", (source_ref,)).fetchone()
    count = conn.execute("SELECT attempts FROM notify_attempts WHERE source = ? AND source_ref = ?",
                         (source, str(source_ref))).fetchone()
    if not last or not count:
        return False
    elapsed = time.time() - calendar.timegm(time.strptime(last[0], "%Y-%m-%dT%H:%M:%SZ"))
    # Une duree negative (horloge reculee) ne doit pas bloquer la reprise.
    return 0 <= elapsed < 60 * RETRY_DELAYS[min(count[0], len(RETRY_DELAYS)) - 1]


def notify_failure(conn: sqlite3.Connection, source, source_ref) -> str:
    """Alerte non partie : statut a journaliser (repris plus tard, ou final)."""
    return NOTIFY_FAILED if _count_failure(conn, source, source_ref) else NOTIFY_PENDING


def log_failure(conn: sqlite3.Connection, source, source_ref) -> str:
    """Log illisible : statut a journaliser (repris plus tard, ou final)."""
    return LOG_FAILED if _count_failure(conn, source, source_ref) else LOG_PENDING


def record(conn: sqlite3.Connection, run_id, repo, workflow, branch, diagnosis, status):
    """Enregistre (ou remplace) l'entree d'un run. diagnosis peut etre None."""
    d = diagnosis or {}
    conn.execute(
        """
        INSERT OR REPLACE INTO diagnostics
            (run_id, repo, workflow, branch, cause, confidence, fix, evidence, status, processed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            repo,
            workflow,
            branch,
            d.get("cause"),
            d.get("confidence"),
            d.get("fix"),
            json.dumps(d.get("evidence", [])),
            status,
            _now(),
        ),
    )
    conn.commit()


def build_status(conn: sqlite3.Connection, build_key) -> str | None:
    row = conn.execute(
        "SELECT status FROM jenkins_diagnostics WHERE build_key = ?", (build_key,)
    ).fetchone()
    return row[0] if row else None


def is_build_processed(conn: sqlite3.Connection, build_key) -> bool:
    """Faux si le build est inconnu, ou s'il doit etre repris."""
    return build_status(conn, build_key) not in (None, *_PENDING)


def set_build_status(conn: sqlite3.Connection, build_key, status):
    conn.execute("UPDATE jenkins_diagnostics SET status = ?, processed_at = ? WHERE build_key = ?",
                 (status, _now(), build_key))
    conn.commit()


def record_build(conn: sqlite3.Connection, build_key, instance, job, number, diagnosis, status):
    """Enregistre (ou remplace) l'entree d'un build Jenkins. diagnosis peut etre None."""
    d = diagnosis or {}
    conn.execute(
        """
        INSERT OR REPLACE INTO jenkins_diagnostics
            (build_key, instance, job, number, cause, confidence, fix, evidence, status, processed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            build_key,
            instance,
            job,
            number,
            d.get("cause"),
            d.get("confidence"),
            d.get("fix"),
            json.dumps(d.get("evidence", [])),
            status,
            _now(),
        ),
    )
    conn.commit()


def record_fix(conn: sqlite3.Connection, row: dict):
    """Enregistre (ou remplace) une proposition de correctif. `created_at` est pose ici."""
    files = row.get("files")
    if isinstance(files, list):
        files = json.dumps(files)
    conn.execute(
        """
        INSERT OR REPLACE INTO fix_proposals
            (source, source_ref, repo, base_branch, base_sha, head_branch,
             status, reason, files, diff, pr_number, pr_url, model, prompt_version, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            row.get("source"),
            row.get("source_ref"),
            row.get("repo"),
            row.get("base_branch"),
            row.get("base_sha"),
            row.get("head_branch"),
            row.get("status"),
            row.get("reason"),
            files,
            row.get("diff"),
            row.get("pr_number"),
            row.get("pr_url"),
            row.get("model"),
            row.get("prompt_version"),
            _now(),
        ),
    )
    conn.commit()


def has_fix(conn: sqlite3.Connection, source, source_ref) -> bool:
    """Vrai si une tentative de correctif (quelle que soit son issue) est deja journalisee."""
    row = conn.execute("SELECT 1 FROM fix_proposals WHERE source = ? AND source_ref = ?",
                       (source, str(source_ref))).fetchone()
    return row is not None


def fixes_since(conn: sqlite3.Connection, repo, since_iso) -> int:
    """Nombre de propositions `proposed`/`pr_opened` du repo depuis `since_iso`."""
    row = conn.execute(
        "SELECT COUNT(*) FROM fix_proposals "
        "WHERE repo = ? AND status IN ('proposed', 'pr_opened') AND created_at >= ?",
        (repo, since_iso),
    ).fetchone()
    return row[0]
