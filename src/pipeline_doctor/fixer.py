"""Logique pure du correctif (aucune I/O, aucun reseau, aucun acces a l'environnement).

Le modele (Ollama) est un callable injecte `ask(system, user) -> dict`. Toutes les
decisions deterministes (eligibilite, candidats, application, gardes)
vivent ici, testables avec des dicts, sans dependance.
"""
import difflib
import math
import re
from dataclasses import dataclass

from . import fixrules, rules
from .sanitizer import redact

FIXABLE_CATEGORIES = frozenset({"compilation", "dependency", "tests"})
MAX_FILES = 3
MAX_READ_ONLY = 2
MAX_FILE_CHARS = 20_000
MAX_CHANGED_LINES = 40
MIN_CONFIDENCE = 0.6
FIX_PROMPT_VERSION = "fix-v2"
BRANCH_PREFIX = "pipeline-doctor/fix-"


class FixRejected(Exception):
    """Le correctif est refuse (ou aucun correctif possible). `status` in
    {"skipped", "no_fix", "rejected"}."""

    def __init__(self, status: str, reason: str):
        super().__init__(f"{status}:{reason}")
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class Edit:
    path: str
    search: str
    replace: str


@dataclass(frozen=True)
class Proposal:
    files: tuple[str, ...]        # chemins edites, tries
    original: dict[str, str]      # path -> texte original (tel que lu)
    patched: dict[str, str]       # path -> texte corrige (style EOL d'origine restaure)
    diff: str                     # diff unifie, "a/<path>" "b/<path>", 3 lignes de contexte
    summary: str                  # resume du modele, <= 200 chars, une ligne
    confidence: float


FIX_SYSTEM_PROMPT = """Tu es un ingenieur DevOps senior. On te donne le diagnostic d'un build CI en echec et
le contenu exact de quelques fichiers du depot. Reponds UNIQUEMENT avec un objet JSON de cette forme :
{"edits": [{"path": "...", "search": "...", "replace": "..."}], "summary": "...", "confidence": 0.0}
- N'edite que les fichiers listes dans « Files you may edit ». Les tests de « Read only » servent a comprendre.
- Deux changements sont permis : corriger du code source, ou changer le numero de version d'un paquet ou d'une
  image deja declares. N'ajoute ni adresse, ni appel reseau, ni commande, ni commentaire qui desactive un controle.
- « search » doit etre copie mot pour mot depuis le fichier et etre unique dans ce fichier.
- Propose le plus petit changement qui supprime la cause racine.
- Renvoie {"edits": []} si aucun changement sur et correct n'existe.
- N'utilise jamais de contournement : pas de --force, --legacy-peer-deps, --no-verify,
  pas de tests ignores ou desactives, pas de verification TLS coupee, pas de chmod 777.
- N'ajoute jamais d'identifiants, de tokens ni d'URL avec identifiants.
- N'edite jamais un test, un script ni la configuration du build, des outils ou de la CI.
- « summary » est une phrase, « confidence » un nombre entre 0 et 1."""


# ---------------------------------------------------------------- candidats

# Extensions reconnues comme fichiers de code/configuration editables.
_EXT = (r"pyi|py|java|kts|kt|scala|groovy|jsx|mjs|cjs|js|tsx|ts|go|rs|rb|php|"
        r"cs|cc|cpp|c|hpp|h|swift|xml|json|toml|ya?ml|cfg|ini|txt|gradle|properties|sql")
_PATH_RUN = re.compile(r"[\w./\\-]+")
_PATH_EXT = re.compile(r"\.(?:" + _EXT + r")")

_MANIFESTS = ("package.json", "requirements.txt", "pyproject.toml",
              "pom.xml", "build.gradle", "build.gradle.kts", "go.mod", "Cargo.toml",
              "Gemfile", "composer.json")


def _path_tokens(text: str):
    """Suites de caracteres de chemin, coupees apres leur derniere extension connue.

    Deux passes au lieu d'une seule regex : sur une longue suite sans extension, celle-ci
    recommencait depuis chaque caractere.
    """
    for run in _PATH_RUN.finditer(text):
        end = None
        for ext in _PATH_EXT.finditer(run.group(), 1):    # 1 : au moins un caractere avant le point
            end = ext.end()
        if end:
            yield run.group()[:end]


def _map_token(token: str, index: dict, max_depth: int) -> str | None:
    """Resout un jeton vers un chemin d'arbre par plus long suffixe sur `/`.

    Un suffixe plus profond que l'arbre (`max_depth`) ne peut pas y figurer.
    """
    parts = token.rsplit("/", max_depth)[-max_depth:]
    for i in range(len(parts)):
        tail = "/".join(parts[i:])
        if tail in index:
            candidates = index[tail]
            if len(candidates) == 1:
                return candidates[0]
            return None  # suffixe ambigu : deux chemins de meme longueur
    return None


def _cited_paths(log: str, tree: dict[str, str]) -> list[str]:
    """Fichiers ordinaires du `tree` cites par le log, ceux des lignes d'erreur d'abord."""
    index = {}
    max_depth = max((path.count("/") + 1 for path in tree), default=1)
    for path in tree:
        parts = path.split("/")
        for i in range(len(parts)):
            index.setdefault("/".join(parts[i:]), []).append(path)

    seen: dict[str, None] = {}    # ordonne, sans doublon

    def add_from(text: str) -> None:
        for token in _path_tokens(text):
            mapped = _map_token(token.replace("\\", "/"), index, max_depth)
            if mapped:
                seen.setdefault(mapped)

    add_from(rules.error_windows(log))
    add_from(log)
    return [path for path in seen if tree[path] == "100644"]


def candidate_paths(log: str, tree: dict[str, str], category: str) -> list[str]:
    """Fichiers que le modele pourra modifier, dans l'ordre de premiere apparition."""
    paths = _cited_paths(log, tree)
    if category == "dependency":
        paths += [name for name in _MANIFESTS if tree.get(name) == "100644" and name not in paths]
    return [path for path in paths if fixrules.is_editable(path)][:MAX_FILES]


def read_only_paths(log: str, tree: dict[str, str]) -> list[str]:
    """Tests cites par le log : le modele les lit pour corriger le code, sans pouvoir les modifier."""
    return [path for path in _cited_paths(log, tree)
            if fixrules.is_test(path) and fixrules.is_readable(path)][:MAX_READ_ONLY]


def _has_secret(text: str) -> bool:
    return redact(text)[1] > 0


def without_secrets(fetched: dict[str, str | None]) -> dict[str, str]:
    """Garde les fichiers UTF-8, bornes en taille et sans secret."""
    return {path: text for path, text in fetched.items()
            if text is not None and len(text) <= MAX_FILE_CHARS and not _has_secret(text)}


def select_files(fetched: dict[str, str | None]) -> dict[str, str]:
    """Fichiers a modifier. Leve FixRejected s'il n'en reste aucun."""
    kept = without_secrets(fetched)
    if not kept:
        if any(text and len(text) <= MAX_FILE_CHARS and _has_secret(text) for text in fetched.values()):
            raise FixRejected("skipped", "secret_in_source")
        raise FixRejected("skipped", "no_candidate_files")
    return kept


# ---------------------------------------------------------------- prompt

def build_prompt(diagnosis: dict, log: str, files: dict[str, str], read_only: dict[str, str] | None = None) -> str:
    """Message utilisateur : diagnostic, fenetres d'erreur, tests a lire, fichiers a modifier."""
    lines = [
        "Diagnostic",
        f"category: {diagnosis.get('category', '')}",
        f"cause: {diagnosis.get('cause', '')}",
        f"suggested fix: {diagnosis.get('fix', '')}",
        "",
        "Error lines (sanitized):",
        rules.error_windows(log)[-4000:],
    ]
    for title, group in (("Read only", read_only or {}), ("Files you may edit", files)):
        if group:
            lines += ["", title]
        for path, text in group.items():
            lines += [f"=== {path}", text.replace("\r\n", "\n").rstrip("\n")]
    return "\n".join(lines)


# ---------------------------------------------------------------- parsing

def parse_edits(obj: dict) -> tuple[list[Edit], str, float]:
    """Valide la reponse du modele. Leve FixRejected("no_fix", ...) sinon."""
    if not isinstance(obj, dict):
        raise FixRejected("no_fix", "bad_json")
    raw = obj.get("edits")
    if not isinstance(raw, list):
        raise FixRejected("no_fix", "bad_json")
    if not raw:
        raise FixRejected("no_fix", "no_edits")
    edits: list[Edit] = []
    for item in raw:
        if not isinstance(item, dict):
            raise FixRejected("no_fix", "bad_json")
        path, search, replace = item.get("path"), item.get("search"), item.get("replace")
        if not (isinstance(path, str) and isinstance(search, str) and search
                and isinstance(replace, str)):
            raise FixRejected("no_fix", "bad_json")
        edits.append(Edit(path=path, search=search, replace=replace))
    summary = " ".join(str(obj.get("summary") or "").splitlines())[:200]
    try:
        confidence = float(obj.get("confidence", 0))
    except (TypeError, ValueError, OverflowError):
        confidence = 0.0
    if not math.isfinite(confidence) or isinstance(obj.get("confidence"), bool):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    return edits, summary, confidence


# ---------------------------------------------------------------- application

def apply_edits(files: dict[str, str], edits: list[Edit]) -> dict[str, str]:
    """Applique les replacements exacts, en preservant EOL et saut de ligne final."""
    lf = {p: t.replace("\r\n", "\n") for p, t in files.items()}
    crlf = {p: t.count("\r\n") > (t.count("\n") - t.count("\r\n")) for p, t in files.items()}
    nl = {p: t.endswith("\n") for p, t in files.items()}

    for edit in edits:
        if edit.path not in lf:
            raise FixRejected("rejected", "unknown_path")
        current = lf[edit.path]
        n = current.count(edit.search)
        if n == 0:
            raise FixRejected("rejected", "search_not_found")
        if n > 1:
            raise FixRejected("rejected", "search_not_unique")
        lf[edit.path] = current.replace(edit.search, edit.replace, 1)

    out: dict[str, str] = {}
    for p, text in lf.items():
        if nl[p]:
            if not text.endswith("\n"):
                text += "\n"
        elif text.endswith("\n"):
            text = text.rstrip("\n")
        if crlf[p]:
            text = text.replace("\n", "\r\n")
        out[p] = text

    if all(out[p] == files[p] for p in files):
        raise FixRejected("rejected", "no_change")
    return out


def render_diff(original: dict[str, str], patched: dict[str, str]) -> str:
    """Diff unifie, fichiers tries, seuls les fichiers changes."""
    parts: list[str] = []
    for p in sorted(original):
        if p not in patched or original[p] == patched[p]:
            continue
        a = original[p].replace("\r\n", "\n").splitlines(keepends=True)
        b = patched[p].replace("\r\n", "\n").splitlines(keepends=True)
        parts.extend(difflib.unified_diff(a, b, f"a/{p}", f"b/{p}", n=3))
    return "".join(parts)


# ---------------------------------------------------------------- gardes

def guard(original: dict[str, str], patched: dict[str, str], diff: str) -> None:
    """Toutes les gardes, dans l'ordre ; la premiere violation leve FixRejected."""
    changed = [p for p in patched if patched.get(p) != original.get(p)]
    if len(changed) > MAX_FILES:
        raise FixRejected("rejected", "too_many_files")

    added = [ln[1:] for ln in diff.splitlines()
             if ln.startswith("+") and not ln.startswith("+++")]
    removed = [ln[1:] for ln in diff.splitlines()
               if ln.startswith("-") and not ln.startswith("---")]
    if len(added) + len(removed) > MAX_CHANGED_LINES:
        raise FixRejected("rejected", "too_many_lines")

    for p in changed:
        if not fixrules.is_editable(p):
            raise FixRejected("rejected", "denied_path")
        text = patched[p]
        if redact(text)[1] > 0:
            raise FixRejected("rejected", "secret_in_patch")
        if "[REDACTED" in text:
            raise FixRejected("rejected", "redacted_placeholder")
    if redact(diff)[1] > 0:
        raise FixRejected("rejected", "secret_in_patch")

    for line in added:
        if rules.UNSAFE_FIX.search(line):
            raise FixRejected("rejected", "unsafe_fix")

    for p in changed:
        reason = fixrules.refusal(p, original.get(p, ""), patched[p])
        if reason:
            raise FixRejected("rejected", reason)


# ---------------------------------------------------------------- eligibilite

def eligibility(diagnosis: dict | None, log: str, *, source: str) -> str | None:
    """Premiere regle qui echoue gagne ; None si le run est eligible."""
    if diagnosis is None or source != "llm":
        return "not_llm"
    category = diagnosis.get("category")
    if category not in FIXABLE_CATEGORIES:
        return f"category:{category}"
    try:
        confidence = float(diagnosis.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < MIN_CONFIDENCE:
        return "low_confidence"
    if rules.grounding(diagnosis, log) != 1.0:
        return "ungrounded"
    rules_category = rules.classify(log)["category"]
    if rules_category not in ("unknown", category):
        return "category_disagreement"
    return None


# ---------------------------------------------------------------- pipeline

def propose(diagnosis: dict, log: str, files: dict[str, str], ask, read_only: dict[str, str] | None = None) -> Proposal:
    """build_prompt -> ask -> parse -> apply -> diff -> guard -> Proposal."""
    try:
        user = build_prompt(diagnosis, log, files, read_only)
        obj = ask(FIX_SYSTEM_PROMPT, user)
    except Exception:
        raise FixRejected("no_fix", "llm_error") from None
    edits, summary, confidence = parse_edits(obj)
    patched = apply_edits(files, edits)
    diff = render_diff(files, patched)
    guard(files, patched, diff)
    changed = sorted(p for p in patched if patched[p] != files[p])
    return Proposal(
        files=tuple(changed),
        original={p: files[p] for p in changed},
        patched={p: patched[p] for p in changed},
        diff=diff,
        summary=summary,
        confidence=confidence,
    )
