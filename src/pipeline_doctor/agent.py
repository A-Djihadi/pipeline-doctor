"""Agent auto-heberge : scrute les runs CI en echec, diagnostique (Ollama), notifie Slack.

Usage :
    python -m pipeline_doctor.agent --once              # un seul passage (cron)
    python -m pipeline_doctor.agent --interval 300      # boucle (service systemd)
    python -m pipeline_doctor.agent --once --dry-run    # sans envoyer ni journaliser

Variables d'environnement :
    PD_REPO        owner/repo a surveiller (ex. A-Djihadi/pipeline-doctor)
    PD_WORKFLOW    nom de fichier du workflow (defaut ci.yml)
    GITHUB_TOKEN   token lecture seule (Actions: read) pour lister runs et lire logs
    PD_DB          chemin du journal SQLite (defaut diagnostics.db)
    OLLAMA_URL, OLLAMA_MODEL, SLACK_WEBHOOK_URL (voir .env.example)
    PD_ENGINE      "linear" (defaut, stdlib) ou "graph" (LangGraph + Langfuse, ADR-0005)
    PD_SOURCES     "github" (defaut), "jenkins", ou "github,jenkins"
    PD_JENKINS_URL / PD_JENKINS_JOBS / PD_JENKINS_USER / PD_JENKINS_TOKEN
                   (requis si "jenkins" est active ; voir .env.example)
    PD_JENKINS_PER_JOB / PD_JENKINS_MAX_LOG_BYTES (defauts 10 / 2 MiB ; le premier : nombre de
                   builds lus au tout premier passage)

Builds lus : tous les echecs des dernieres 24 heures. Au tout premier passage d'un workflow ou d'un
job, seulement ceux des 10 derniers builds ; les plus anciens ne sont jamais annonces.

Politique d'idempotence : un run (GitHub) ou un build (Jenkins) est traite une seule
fois (journal). Si le diagnostic LLM echoue, on notifie quand meme avec « diagnostic
indisponible » et on journalise `llm_error`. Une alerte qui n'est pas partie attend dans la
base et chaque passage commence par la renvoyer, sans relire le log ni redemander un
diagnostic : `notify_error`, puis `notify_failed` (final) apres 24 heures. Un log illisible
(`log_error`) est relu plusieurs fois, meme si le build a quitte la liste ; au bout de
2 heures l'alerte part sans diagnostic (`log_failed`). Il ne bloque pas les autres runs.
L'annonce d'un correctif attend de la meme facon si Slack la refuse.
Les sources sont isolees : l'echec de l'une n'empeche pas l'autre.
Un seul passage a la fois par base (verrou `<PD_DB>.lock`).
"""
import argparse
import contextlib
import json
import os
import sys
import time
from dataclasses import dataclass

from .github import failed_job_ids, job_log, list_jobs, list_runs, run_url
from .jenkins import LISTED_BUILDS, JenkinsError, build_url, check_base_url, console_log, list_failed_builds
from .fixflow import FixSettings, run_fix
from .journal import FIX_MESSAGE, LOG_FAILED, LOG_PENDING, NOTIFY_DEADLINE, NOTIFY_FAILED, NOTIFY_PENDING
from .journal import due_logs, forget_pending, log_failure, message_failure, pending_messages, queue_message
from .journal import end_first_pass, ignored_until
from .journal import has_fix, is_build_processed, is_pending, is_processed, record, record_build, set_status
from .journal import init as init_journal
from .llm import ask_ollama, normalize_diagnosis
from .sanitizer import sanitize
from .slack import build_diagnosis_payload, build_unreadable_payload, send

MAX_CHARS = 12000
WINDOW = 24 * 3600    # chaque passage lit tous les echecs de cette duree
KNOWN_SOURCES = ("github", "jenkins")


def _diagnose(raw, cleaned, session_id, metadata):
    """Selection du moteur (PD_ENGINE). Retourne (diagnosis, status, source).

    `source` vaut "llm" (lineaire reussi), "rules" (repli du graphe) ou "" (erreur LLM).
    """
    diagnosis = None
    status = "diagnosed"
    source = ""
    graph_engine = os.environ.get("PD_ENGINE") == "graph"
    if graph_engine:
        from .graph import run as run_graph  # extra optionnel
    try:
        if graph_engine:
            result = run_graph(raw, session_id=session_id, metadata=metadata)
            diagnosis = normalize_diagnosis(result.get("diagnosis"))
            source = result.get("source") or ""
            if source == "rules":
                status = "rules_fallback"
        else:
            diagnosis = normalize_diagnosis(ask_ollama(cleaned))
            source = "llm"
    except Exception as exc:  # Ollama injoignable, JSON invalide ou inattendu
        print(f"[agent] diagnostic LLM impossible : {exc}", file=sys.stderr)
        status = "llm_error"
    return diagnosis, status, source


@dataclass(frozen=True)
class _Build:
    """Un build en echec, GitHub ou Jenkins. `context` suffit a le reprendre depuis la base."""
    source: str
    scope: str        # depot, ou adresse de l'instance Jenkins
    ref: str          # id du run, ou cle du build
    title: str
    name: str
    branch: str
    number: int
    url: str
    context: dict

    def save(self, conn, diagnosis, status):
        if self.source == "github":
            record(conn, self.number, self.scope, self.context["workflow"], self.branch, diagnosis, status)
        else:
            record_build(conn, self.ref, self.scope, self.context["job"], self.number, diagnosis, status)


def _github_build(repo, workflow, run) -> _Build:
    head_repo = (run.get("head_repository") or {}).get("full_name")
    context = {"workflow": workflow, "run": {
        "id": run["id"], "name": run.get("name"), "head_branch": run.get("head_branch"),
        "head_sha": run.get("head_sha"), "head_repository": {"full_name": head_repo}}}
    return _Build("github", repo, str(run["id"]), repo, run.get("name") or "CI", run.get("head_branch") or "-",
                  run["id"], run_url(repo, str(run["id"])), context)


def _jenkins_build(base, job, number) -> _Build:
    key = build_url(base, job, number)
    return _Build("jenkins", base, key, f"jenkins:{job}", "Jenkins", "-", number, key,
                  {"job": job, "number": number})


def _new_failures(conn, source, scope, name, last_day, latest, number=lambda build: build):
    """Echecs a examiner, et numero du dernier build trop ancien pour etre annonce.

    `last_day` et `latest` lisent les echecs des dernieres 24 heures et les derniers builds : tous pour
    GitHub, les seuls echecs pour Jenkins.
    """
    ignored = ignored_until(conn, source, scope, name)
    recent = last_day()
    if ignored is not None:
        return [build for build in recent if number(build) > ignored], ignored
    # Premier passage. `latest` est lu en second : un build qui finit entre les deux n'est pas perdu.
    builds = latest()
    seen = {number(build) for build in builds}
    older = {number(build) for build in recent} - seen
    if source == "github" and seen:    # y compris un run plus ancien encore en cours
        older.add(min(seen) - 1)
    return builds, max(older, default=0)


def _resend(conn, source, scope, webhook) -> int:
    """Renvoie les messages en attente, jusqu'au premier echec. Retourne le nombre parti."""
    sent = 0
    if webhook:
        for pending in pending_messages(conn, source, scope):
            try:
                send(webhook, pending.payload)
            except Exception as exc:
                print(f"[agent] renvoi Slack impossible ({pending.source_ref}) : {exc}", file=sys.stderr)
                message_failure(conn, source, pending.source_ref)
                break
            forget_pending(conn, source, pending.source_ref)
            set_status(conn, source, pending.source_ref, pending.final_status)
            sent += 1
    for pending in pending_messages(conn, source, scope):
        if time.time() - pending.first_at >= NOTIFY_DEADLINE:
            print(f"[agent] alerte abandonnee ({pending.source_ref}).", file=sys.stderr)
            forget_pending(conn, source, pending.source_ref)
            set_status(conn, source, pending.source_ref, NOTIFY_FAILED)
    return sent


def _deliver(conn, build, payload, diagnosis, status, webhook):
    """Envoie l'alerte et journalise. Un message non parti est garde dans la base."""
    sent = True
    if webhook:
        try:
            send(webhook, payload)
        except Exception as exc:
            print(f"[agent] envoi Slack impossible ({build.ref}) : {exc}", file=sys.stderr)
            queue_message(conn, build.source, build.ref, build.scope, build.context, payload, status)
            sent, status = False, NOTIFY_PENDING
    else:
        print("SLACK_WEBHOOK_URL absent : notification ignoree.", file=sys.stderr)
    if sent:
        forget_pending(conn, build.source, build.ref)
    build.save(conn, diagnosis, status)
    print(f"[agent] {build.ref} traite (status={status}).", file=sys.stderr)


def _handle(conn, build, read, metadata, webhook, dry_run):
    """Lit, nettoie, diagnostique, alerte.

    Retourne (traite, diagnostic, source du diagnostic, log nettoye). `read` retourne None
    s'il n'y a rien a diagnostiquer.
    """
    try:
        raw = read()
        if raw is None:
            forget_pending(conn, build.source, build.ref)
            build.save(conn, None, "no_failed_job")
            print(f"[agent] {build.ref} : aucun job en echec, marque.", file=sys.stderr)
            return False, None, "", ""
        cleaned, n_redacted = sanitize(raw, MAX_CHARS)
        session = build.url if build.source == "jenkins" else f"{build.scope}#{build.ref}"
        diagnosis, status, source = _diagnose(raw, cleaned, session_id=session, metadata=metadata)
        payload = build_diagnosis_payload(build.title, build.name, build.branch, build.number, build.url,
                                          n_redacted, diagnosis, cleaned)
    except ImportError:  # installation incomplete (mode graphe) : le build n'y est pour rien
        raise
    except Exception as exc:
        print(f"[agent] log illisible ({build.ref}) : {exc}", file=sys.stderr)
        if dry_run:
            return False, None, "", ""
        if not log_failure(conn, build.source, build.ref, build.scope, build.context):
            build.save(conn, None, LOG_PENDING)
            return False, None, "", ""
        payload = build_unreadable_payload(build.title, build.name, build.branch, build.number, build.url)
        _deliver(conn, build, payload, None, LOG_FAILED, webhook)
        return True, None, "", ""

    if dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _deliver(conn, build, payload, diagnosis, status, webhook)
    return True, diagnosis, source, cleaned


def poll_once(repo, token, workflow, db_path, webhook, dry_run=False, fix=None):
    """Un passage : renvoie les alertes en attente, puis traite les runs en echec non encore vus.

    Retourne le nombre d'alertes traitees."""
    conn = init_journal(db_path)

    def read(run_id):
        failed = failed_job_ids(list_jobs(repo, str(run_id), token))
        return "\n\n".join(job_log(repo, str(jid), token) for jid in failed) if failed else None

    def handle(run, workflow):
        run_id = run["id"]
        build = _github_build(repo, workflow, run)
        done, diagnosis, source, cleaned = _handle(
            conn, build, lambda: read(run_id), {"repo": repo, "run_id": run_id, "branch": build.branch},
            webhook, dry_run)
        # Un seul correctif par run, meme si son log a ete relu.
        if done and cleaned and fix is not None and not has_fix(conn, "github", run_id):
            try:
                run_fix(conn, repo, run, diagnosis, source, cleaned, fix, webhook, dry_run)
            except Exception as exc:
                print(f"[agent] correctif impossible (run {run_id}) : {exc}", file=sys.stderr)
        return done

    try:
        processed = 0
        if not dry_run:
            processed += _resend(conn, "github", repo, webhook)
            _resend(conn, FIX_MESSAGE, repo, webhook)
            for pending in due_logs(conn, "github", repo):
                processed += handle(pending.build["run"], pending.build["workflow"])
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - WINDOW))
        runs, ignored = _new_failures(conn, "github", repo, workflow,
                                      lambda: list_runs(repo, workflow, token, since=since),
                                      lambda: list_runs(repo, workflow, token), lambda run: run["id"])
        for run in runs:
            if run.get("conclusion") != "failure":
                continue
            if is_processed(conn, run["id"]) or is_pending(conn, "github", run["id"]):
                continue
            processed += handle(run, workflow)
        if not dry_run:
            end_first_pass(conn, "github", repo, workflow, ignored)
    finally:
        conn.close()
    return processed


def poll_jenkins_once(base, jobs, user, token, db_path, webhook, dry_run=False,
                      per_job=10, max_log_bytes=2_097_152) -> int:
    """Un passage Jenkins, sur le meme principe que `poll_once`."""
    conn = init_journal(db_path)

    def handle(job, number):
        return _handle(
            conn, _jenkins_build(base, job, number),
            lambda: console_log(base, job, number, user, token, max_tail_bytes=max_log_bytes),
            {"source": "jenkins", "job": job, "build": number}, webhook, dry_run)[0]

    try:
        processed = 0
        if not dry_run:
            processed += _resend(conn, "jenkins", base, webhook)
            for pending in due_logs(conn, "jenkins", base):
                processed += handle(pending.build["job"], pending.build["number"])
        for job in jobs:
            try:
                failed, ignored = _new_failures(
                    conn, "jenkins", base, job,
                    lambda: list_failed_builds(base, job, user, token, per_job=LISTED_BUILDS, since=time.time() - WINDOW),
                    lambda: list_failed_builds(base, job, user, token, per_job=per_job))
            except Exception as exc:
                print(f"[agent] Jenkins indisponible (job {job}) : {exc}", file=sys.stderr)
                continue
            for number in failed:
                key = build_url(base, job, number)
                if not is_build_processed(conn, key) and not is_pending(conn, "jenkins", key):
                    processed += handle(job, number)
            if not dry_run:
                end_first_pass(conn, "jenkins", base, job, ignored)
    finally:
        conn.close()
    return processed


@contextlib.contextmanager
def _single_pass(db_path):
    """Verrou a cote de la base. Donne False si un autre passage le tient.

    Le systeme le libere a la fin du processus, meme tue : le fichier reste, sans bloquer.
    """
    try:
        import fcntl
    except ImportError:    # Windows : pas de verrou
        yield True
        return
    with open(f"{db_path}.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _parse_sources(raw: str):
    """Decoupe PD_SOURCES en liste de sources valides ; None si une source est inconnue."""
    sources = []
    for name in raw.split(","):
        name = name.strip()
        if not name:
            continue
        if name not in KNOWN_SOURCES:
            print(f"PD_SOURCES invalide : source inconnue « {name} ».", file=sys.stderr)
            return None
        sources.append(name)
    return sources


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="pipeline-doctor-agent")
    parser.add_argument("--once", action="store_true", help="un seul passage puis sortie")
    parser.add_argument("--interval", type=int, default=0, help="boucle infinie, pause en secondes")
    parser.add_argument("--dry-run", action="store_true", help="n'envoie rien et ne journalise rien")
    args = parser.parse_args(argv)

    sources = _parse_sources(os.environ.get("PD_SOURCES", "github"))
    if sources is None:
        return 2

    # Validation par source (echec rapide ; message v1 strictement identique pour github).
    repo = os.environ.get("PD_REPO") or os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    if "github" in sources and (not repo or not token):
        print("Variables manquantes : PD_REPO et GITHUB_TOKEN.", file=sys.stderr)
        return 2

    jenkins_cfg = None
    if "jenkins" in sources:
        missing = [name for name in
                   ("PD_JENKINS_URL", "PD_JENKINS_JOBS", "PD_JENKINS_USER", "PD_JENKINS_TOKEN")
                   if not os.environ.get(name)]
        if missing:
            print(f"Variables manquantes : {', '.join(missing)}.", file=sys.stderr)
            return 2
        try:
            base = check_base_url(os.environ.get("PD_JENKINS_URL", ""))
        except JenkinsError as exc:
            print(f"{exc}", file=sys.stderr)
            return 2
        jenkins_cfg = {
            "base": base,
            "jobs": [j.strip() for j in os.environ.get("PD_JENKINS_JOBS", "").split(",")
                     if j.strip()],
            "user": os.environ.get("PD_JENKINS_USER", ""),
            "token": os.environ.get("PD_JENKINS_TOKEN", ""),
            "per_job": int(os.environ.get("PD_JENKINS_PER_JOB", "10")),
            "max_log_bytes": int(os.environ.get("PD_JENKINS_MAX_LOG_BYTES", "2097152")),
        }

    workflow = os.environ.get("PD_WORKFLOW", "ci.yml")
    db_path = os.environ.get("PD_DB", "diagnostics.db")
    webhook = os.environ.get("SLACK_WEBHOOK_URL", "")

    fix = None
    fix_mode = os.environ.get("PD_FIX_MODE", "off")
    if fix_mode not in ("off", "propose", "pr"):
        print(f"PD_FIX_MODE invalide : « {fix_mode} ».", file=sys.stderr)
        return 2
    if fix_mode != "off":
        if "github" not in sources:
            print("PD_FIX_MODE ignore : la source « github » n'est pas activee.", file=sys.stderr)
        else:
            if fix_mode == "pr":
                missing = [name for name in ("PD_FIX_FORK", "PD_FIX_TOKEN")
                           if not os.environ.get(name)]
                if missing:
                    print(f"Variables manquantes : {', '.join(missing)}.", file=sys.stderr)
                    return 2
                if os.environ.get("PD_FIX_TOKEN", "") == token:
                    print("PD_FIX_TOKEN doit differer de GITHUB_TOKEN.", file=sys.stderr)
                    return 2
            try:
                max_per_day = int(os.environ.get("PD_FIX_MAX_PER_DAY", "3"))
            except ValueError:
                max_per_day = 3
            fix = FixSettings(
                mode=fix_mode,
                read_token=token,
                fork=os.environ.get("PD_FIX_FORK") if fix_mode == "pr" else None,
                write_token=os.environ.get("PD_FIX_TOKEN") if fix_mode == "pr" else None,
                max_per_day=max_per_day,
            )

    def _poll_sources():
        for source in sources:
            try:
                if source == "github":
                    poll_once(repo, token, workflow, db_path, webhook,
                              dry_run=args.dry_run, fix=fix)
                elif source == "jenkins":
                    poll_jenkins_once(jenkins_cfg["base"], jenkins_cfg["jobs"],
                                      jenkins_cfg["user"], jenkins_cfg["token"],
                                      db_path, webhook, dry_run=args.dry_run,
                                      per_job=jenkins_cfg["per_job"],
                                      max_log_bytes=jenkins_cfg["max_log_bytes"])
            except Exception as exc:  # une source ne doit pas bloquer l'autre
                print(f"[agent] source {source} : {exc}", file=sys.stderr)

    def _pass() -> int:
        if args.dry_run:
            _poll_sources()
            return 0
        try:
            with _single_pass(db_path) as alone:
                if alone:
                    _poll_sources()
                else:
                    print("[agent] un autre passage est en cours : celui-ci s'arrete.", file=sys.stderr)
        except OSError as exc:
            print(f"[agent] verrou impossible : {exc}", file=sys.stderr)
            return 1
        return 0

    if args.interval > 0:
        print(f"[agent] boucle : un passage toutes les {args.interval}s (Ctrl-C pour arreter).",
              file=sys.stderr)
        try:
            while True:
                _pass()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            return 0

    return _pass()


if __name__ == "__main__":
    raise SystemExit(main())
