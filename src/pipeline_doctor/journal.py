"""Journal des diagnostics (SQLite, stdlib) : idempotence + historique.

Chaque run CI en echec est traite une seule fois : son id est enregistre,
pour ne jamais re-notifier le meme echec au passage suivant. L'historique
(posologie) servira de base a la session 4 (journal des diagnostics).

Exceptions : les builds dont l'alerte n'est pas partie attendent dans `pending_alerts`, et sont repris
depuis cette table meme s'ils ont quitte la liste lue par l'agent :
- un message que Slack n'a pas accepte (`notify_error`, puis `notify_failed` apres `NOTIFY_DEADLINE`) ;
- l'annonce d'un correctif, sur le meme principe ;
- un log illisible (`log_error`), relu selon `RETRY_DELAYS`. Apres `LOG_DEADLINE`, l'alerte part sans
  diagnostic (`log_failed`).
"""
import json
import sqlite3
import time
from dataclasses import dataclass

# Log illisible : attente minimale apres chaque essai rate, en minutes. Avec un passage toutes les
# 5 minutes, les essais tombent a 0, 5, 20, 55 et 120 minutes. Une minute de marge : l'heure notee
# est celle de la fin de l'essai, pas du debut du passage.
RETRY_DELAYS = (4, 14, 34, 64)
LOG_DEADLINE = 119 * 60            # ensuite, l'alerte part sans diagnostic
NOTIFY_DEADLINE = 24 * 3600        # ensuite, le message est abandonne
NOTIFY_PENDING = "notify_error"    # message en attente
NOTIFY_FAILED = "notify_failed"    # abandon, etat final
LOG_PENDING = "log_error"          # log illisible, sera repris
LOG_FAILED = "log_failed"          # alerte partie sans diagnostic, etat final
_PENDING = (NOTIFY_PENDING, LOG_PENDING)
FIX_MESSAGE = "github_fix"         # `source` de l'annonce d'un correctif ; son statut est dans fix_proposals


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
        CREATE TABLE IF NOT EXISTS pending_alerts (
            source       TEXT NOT NULL,         -- "github" | "jenkins" | "github_fix"
            source_ref   TEXT NOT NULL,         -- run_id as text, or build_key
            scope        TEXT NOT NULL,         -- repo, or Jenkins base URL
            build        TEXT NOT NULL,         -- JSON: what is needed to read the log again
            payload      TEXT,                  -- JSON: cleaned Slack message, NULL while the log is unreadable
            final_status TEXT,                  -- status to record once the message is delivered
            attempts     INTEGER NOT NULL,      -- failed attempts so far
            first_at     INTEGER NOT NULL,      -- Unix time of the first and last failed attempts
            last_at      INTEGER NOT NULL,
            PRIMARY KEY (source, source_ref)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS watched_builds (
            source  TEXT NOT NULL,         -- "github" | "jenkins"
            scope   TEXT NOT NULL,         -- repo, or Jenkins base URL
            name    TEXT NOT NULL,         -- workflow, or job path
            ignored INTEGER NOT NULL,      -- builds up to this number are older than the first pass
            PRIMARY KEY (source, scope, name)
        )
        """
    )
    conn.commit()
    return conn


def ignored_until(conn: sqlite3.Connection, source, scope, name) -> int | None:
    """Dernier build trop ancien pour etre annonce. None : aucun passage complet jusqu'ici."""
    row = conn.execute("SELECT ignored FROM watched_builds WHERE source = ? AND scope = ? AND name = ?",
                       (source, scope, name)).fetchone()
    return row[0] if row else None


def end_first_pass(conn: sqlite3.Connection, source, scope, name, ignored):
    """Sans effet aux passages suivants."""
    conn.execute("INSERT OR IGNORE INTO watched_builds VALUES (?, ?, ?, ?)", (source, scope, name, ignored))
    conn.commit()


def _is_final(conn: sqlite3.Connection, table, key, ref) -> bool:
    row = conn.execute(f"SELECT status FROM {table} WHERE {key} = ?", (ref,)).fetchone()
    return row is not None and row[0] not in _PENDING


def is_processed(conn: sqlite3.Connection, run_id) -> bool:
    """Faux si le run est inconnu, ou si son alerte n'est pas partie."""
    return _is_final(conn, "diagnostics", "run_id", run_id)


def set_status(conn: sqlite3.Connection, source, source_ref, status):
    if source != FIX_MESSAGE:
        table, key = (("diagnostics", "run_id") if source == "github"
                      else ("jenkins_diagnostics", "build_key"))
        conn.execute(f"UPDATE {table} SET status = ?, processed_at = ? WHERE {key} = ?",
                     (status, _now(), source_ref))
    conn.commit()


# ---------------------------------------------------------------- alertes en attente
# `queue_message` et `forget_pending` ne valident pas la transaction : l'ecriture du statut, juste
# apres, valide les deux d'un coup. Un arret entre les deux ferait partir l'alerte deux fois.

@dataclass(frozen=True)
class Pending:
    source_ref: str
    build: dict
    payload: dict | None
    final_status: str | None
    attempts: int
    first_at: int
    last_at: int


def is_pending(conn: sqlite3.Connection, source, source_ref) -> bool:
    row = conn.execute("SELECT 1 FROM pending_alerts WHERE source = ? AND source_ref = ?",
                       (source, str(source_ref))).fetchone()
    return row is not None


def _pending(conn, source, scope, condition):
    # Les moins essayes d'abord : un message que Slack refuse toujours ne retient pas les autres.
    rows = conn.execute(
        "SELECT source_ref, build, payload, final_status, attempts, first_at, last_at FROM pending_alerts "
        f"WHERE source = ? AND scope = ? AND {condition} ORDER BY attempts, first_at, source_ref",
        (source, scope)).fetchall()
    return [Pending(ref, json.loads(build), json.loads(payload) if payload else None, *rest)
            for ref, build, payload, *rest in rows]


def pending_messages(conn: sqlite3.Connection, source, scope) -> list[Pending]:
    return _pending(conn, source, scope, "payload IS NOT NULL")


def due_logs(conn: sqlite3.Connection, source, scope) -> list[Pending]:
    """Logs illisibles a relire maintenant."""
    return [p for p in _pending(conn, source, scope, "payload IS NULL") if _log_is_due(p)]


def _log_is_due(pending: Pending) -> bool:
    now = time.time()
    wait = 60 * RETRY_DELAYS[min(pending.attempts, len(RETRY_DELAYS)) - 1]
    # Une duree negative (horloge reculee) ne doit pas bloquer la reprise.
    return not 0 <= now - pending.last_at < wait or now - pending.first_at >= LOG_DEADLINE


def queue_message(conn: sqlite3.Connection, source, source_ref, scope, build, payload, final_status):
    """Message non parti. Le delai d'abandon court a partir de maintenant."""
    now = int(time.time())
    conn.execute(
        "INSERT OR REPLACE INTO pending_alerts VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
        (source, str(source_ref), scope, json.dumps(build), json.dumps(payload), final_status, now, now))


def log_failure(conn: sqlite3.Connection, source, source_ref, scope, build) -> bool:
    """Compte un essai de lecture rate. Vrai si l'alerte doit partir sans diagnostic."""
    now = int(time.time())
    conn.execute(
        "INSERT INTO pending_alerts VALUES (?, ?, ?, ?, NULL, NULL, 1, ?, ?) "
        "ON CONFLICT (source, source_ref) DO UPDATE SET attempts = attempts + 1, last_at = excluded.last_at",
        (source, str(source_ref), scope, json.dumps(build), now, now))
    conn.commit()
    attempts, first_at = conn.execute(
        "SELECT attempts, first_at FROM pending_alerts WHERE source = ? AND source_ref = ?",
        (source, str(source_ref))).fetchone()
    return attempts > len(RETRY_DELAYS) or now - first_at >= LOG_DEADLINE


def message_failure(conn: sqlite3.Connection, source, source_ref):
    conn.execute("UPDATE pending_alerts SET attempts = attempts + 1, last_at = ? "
                 "WHERE source = ? AND source_ref = ?", (int(time.time()), source, str(source_ref)))
    conn.commit()


def forget_pending(conn: sqlite3.Connection, source, source_ref):
    conn.execute("DELETE FROM pending_alerts WHERE source = ? AND source_ref = ?",
                 (source, str(source_ref)))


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


def is_build_processed(conn: sqlite3.Connection, build_key) -> bool:
    """Faux si le build est inconnu, ou si son alerte n'est pas partie."""
    return _is_final(conn, "jenkins_diagnostics", "build_key", build_key)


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
