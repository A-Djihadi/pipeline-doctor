"""Acces lecture seule a l'API GitHub Actions (stdlib uniquement).

On ne fait que LIRE : lister les jobs d'un run, recuperer le log d'un job.
Aucune dependance tierce, aucune ecriture sur le depot.
"""
import base64
import json
import os
import urllib.request
from urllib.parse import quote, urlencode, urlparse

API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Suivre une redirection sans repasser `Authorization` vers un autre hote.

    Le endpoint des logs renvoie un 302 vers un blob Azure signe (SAS) : lui
    renvoyer `Authorization: Bearer ...` entraine un 401.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlparse(new.full_url).netloc != urlparse(req.full_url).netloc:
            new.headers = {k: v for k, v in new.headers.items()
                           if k.lower() != "authorization"}
        return new


_OPENER = urllib.request.build_opener(_SafeRedirect())


def _request(url: str, token: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "pipeline-doctor",
        },
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        return resp.read()


def list_jobs(repo: str, run_id: str, token: str) -> list[dict]:
    """Liste les jobs d'un run d'Action (id, name, conclusion, status, ...)."""
    url = f"{API_URL}/repos/{repo}/actions/runs/{run_id}/jobs"
    return json.loads(_request(url, token)).get("jobs", [])


def list_runs(repo: str, workflow: str, token: str, per_page: int = 10, since: str | None = None) -> list[dict]:
    """Derniers runs d'un workflow (workflow = nom de fichier, ex. ci.yml).

    Avec `since` (date ISO) : tous les runs en echec crees depuis, page par page. GitHub s'arrete a
    1000 resultats :
    https://docs.github.com/en/rest/actions/workflow-runs?apiVersion=2022-11-28#list-workflow-runs-for-a-workflow
    """
    url = f"{API_URL}/repos/{repo}/actions/workflows/{workflow}/runs"
    if since is None:
        return json.loads(_request(f"{url}?per_page={per_page}", token)).get("workflow_runs", [])
    runs: list[dict] = []
    for page in range(1, 11):
        query = urlencode({"status": "failure", "created": f">={since}", "per_page": 100, "page": page})
        found = json.loads(_request(f"{url}?{query}", token)).get("workflow_runs", [])
        runs += found
        if len(found) < 100:
            break
    return runs


def job_log(repo: str, job_id: str, token: str) -> str:
    """Log brut d'un job (texte, pas de zip ni de redirection)."""
    url = f"{API_URL}/repos/{repo}/actions/jobs/{job_id}/logs"
    return _request(url, token).decode("utf-8", errors="replace")


def failed_job_ids(jobs: list[dict]) -> list[int]:
    """IDs des jobs dont la conclusion est 'failure'."""
    return [int(j["id"]) for j in jobs if j.get("conclusion") == "failure"]


def run_url(repo: str, run_id: str) -> str:
    return f"https://github.com/{repo}/actions/runs/{run_id}"


# ---------------------------------------------------------------- helpers fix flow (GET only)

def get_tree(repo: str, sha: str, token: str) -> tuple[dict[str, str], bool]:
    """Arbre Git recursif du commit : ({path: mode} pour les blobs, truncated)."""
    url = f"{API_URL}/repos/{repo}/git/trees/{sha}?recursive=1"
    data = json.loads(_request(url, token))
    tree = {entry["path"]: entry["mode"]
            for entry in data.get("tree", []) if entry.get("type") == "blob"}
    return tree, bool(data.get("truncated"))


def get_file(repo: str, path: str, sha: str, token: str) -> str | None:
    """Contenu UTF-8 d'un fichier au commit `sha` (None si non UTF-8 ou absent)."""
    url = f"{API_URL}/repos/{repo}/contents/{quote(path, safe='/')}?ref={sha}"
    data = json.loads(_request(url, token))
    content = data.get("content")
    if content is None:
        return None
    try:
        return base64.b64decode(content).decode("utf-8")
    except UnicodeDecodeError:
        return None


def branch_sha(repo: str, branch: str, token: str) -> str:
    """SHA du tip d'une branche."""
    url = f"{API_URL}/repos/{repo}/branches/{quote(branch, safe='/')}"
    data = json.loads(_request(url, token))
    return data["commit"]["sha"]


def open_fix_prs(repo: str, base: str, fork_owner: str, token: str) -> list[int]:
    """Numeros des PR ouvertes du bot sur cette base (head du fork + prefixe fix)."""
    url = f"{API_URL}/repos/{repo}/pulls?state=open&base={base}&per_page=100"
    data = json.loads(_request(url, token))
    out: list[int] = []
    for pr in data:
        head = pr.get("head") or {}
        ref = head.get("ref") or ""
        owner = ((head.get("repo") or {}).get("owner") or {}).get("login")
        if owner == fork_owner and ref.startswith("pipeline-doctor/fix-"):
            out.append(pr["number"])
    return out
