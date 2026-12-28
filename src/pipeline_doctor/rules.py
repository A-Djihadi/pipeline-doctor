"""Classification par regles (stdlib) : categorie d'echec + diagnostic de secours.

Deux usages dans le graphe LangGraph :
1. `classify` : etiqueter le log (maven, npm, tests, docker, oom, reseau...) pour
   orienter le prompt et alimenter les metriques (combien d'echecs par categorie).
2. `fallback_rules` : si Ollama est injoignable, produire quand meme un diagnostic
   deterministe, marque `source = "rules"` (degradation gracieuse, pas de silence).

Chaque regle ne cite comme preuve QUE des lignes reellement presentes dans le log.
"""
import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    category: str
    pattern: re.Pattern
    cause: str
    fix: str
    confidence: float


# Ordre = priorite : la premiere regle qui matche gagne (le reseau passe avant les
# dependances, car un timeout pypi finit souvent par « No matching distribution »).
RULES = [
    Rule("compilation", re.compile(r"COMPILATION ERROR|cannot find symbol|error: cannot find symbol|"
                                   r"error TS\d{4}:"),
         "Erreur de compilation : un symbole (methode, classe) reference n'existe pas.",
         "Verifier la signature appelee (renommage, methode manquante dans l'interface) puis recompiler.",
         0.7),
    # Avant reseau et dependances : un disque plein casse souvent un `npm ci` ou un `docker build`.
    Rule("disk", re.compile(r"(?i)no space left on device|\bENOSPC\b|insufficient space"),
         "Disque plein sur le runner : l'ecriture (cache, image, node_modules) a echoue.",
         "Liberer de l'espace (docker system prune, nettoyage des caches) ou agrandir le disque du runner.",
         0.75),
    Rule("network",re.compile(r"Could not resolve host|Temporary failure in name resolution|"
                               r"Connection timed out|ETIMEDOUT|ECONNREFUSED|i/o timeout|"
                               r"TLS handshake timeout|\btimed out\b"),
         "Probleme reseau : DNS, timeout ou service distant injoignable.",
         "Rejouer le job ; si persistant, verifier DNS/proxy/pare-feu et l'etat du service distant.",
         0.55),
    Rule("dependency", re.compile(r"npm ERR! code ERESOLVE|Could not resolve dependencies|"
                                  r"ERESOLVE unable to resolve dependency tree|No matching distribution found"),
         "Conflit ou absence de dependance lors de la resolution du gestionnaire de paquets.",
         "Aligner les versions en conflit (lockfile) ou epingler la version compatible.",
         0.65),
    Rule("tests", re.compile(r"Tests run: \d+, Failures: [1-9]|FAILED tests/|AssertionError|"
                             r"\d+ failed, \d+ passed|There (?:was|were) \d+ failures?"),
         "Des tests unitaires echouent (assertion non verifiee).",
         "Lire le premier test en echec, reproduire en local, corriger le code ou le test.",
         0.6),
    Rule("oom", re.compile(r"OOMKilled|exit code 137|java\.lang\.OutOfMemoryError|"
                           r"JavaScript heap out of memory|Killed\s+signal 9"),
         "Le processus a ete tue par manque de memoire (OOM).",
         "Augmenter la memoire du runner/pod ou limiter la heap (-Xmx, --max-old-space-size).",
         0.75),
    Rule("registry_auth", re.compile(r"denied: requested access to the resource is denied|"
                                     r"unauthorized: authentication required|pull access denied|"
                                     r"401 Unauthorized"),
         "Echec d'authentification aupres d'un registre (images ou paquets).",
         "Verifier le secret/identite du pipeline (expiration, droits pull/push sur le registre).",
         0.7),
    Rule("config", re.compile(r"environment variable .* (?:is )?not set|KeyError: '[A-Z_]+'|"
                              r"secret .* not found|Missing required (?:input|variable)"),
         "Configuration manquante : variable d'environnement ou secret absent.",
         "Declarer la variable/secret dans le pipeline (et l'environnement cible).",
         0.6),
]


def _evidence(log: str, pattern: re.Pattern, limit: int = 3) -> list[str]:
    lines = [ln.strip() for ln in log.splitlines() if pattern.search(ln)]
    seen, out = set(), []
    for ln in lines:
        if ln not in seen:
            seen.add(ln)
            out.append(ln)
        if len(out) == limit:
            break
    return out


def classify(log: str) -> dict:
    """Retourne {category, cause, fix, confidence, evidence} ; category='unknown' si rien."""
    for rule in RULES:
        ev = _evidence(log, rule.pattern)
        if ev:
            return {"category": rule.category, "cause": rule.cause, "fix": rule.fix,
                    "confidence": rule.confidence, "evidence": ev}
    return {"category": "unknown", "cause": "Aucune signature connue dans le log.",
            "fix": "Analyse manuelle necessaire.", "confidence": 0.1, "evidence": []}


# Correctifs qui font passer le build sans traiter la cause (le modele en propose spontanement).
UNSAFE_FIX = re.compile(
    r"(?i)(?<![\w-])--force\b|--legacy-peer-deps|--no-verify|-DskipTests|-Dmaven\.test\.skip|"
    r"\bskip[_ -]?tests?\b|@Disabled|@Ignore|pytest\.mark\.skip|--insecure|verify\s*=\s*False|"
    r"NODE_TLS_REJECT_UNAUTHORIZED|sslVerify\s*(?:=\s*)?false|chmod\s+777")


# ---------------------------------------------------------------- execution de code
# Un correctif ne doit ni ajouter un script d'installation, ni executer un fichier telecharge.
# Filtre par motifs, au mieux : la relecture humaine reste le dernier controle (ADR-0008).

# npm : https://docs.npmjs.com/cli/v11/using-npm/scripts#life-cycle-operation-order
_NPM_HOOKS = "preinstall|install|postinstall|prepublish|preprepare|prepare|postprepare"
_COMPOSER_HOOKS = r"(?:pre|post)-[a-z-]{0,40}(?:install|update|autoload-dump|create-project)[a-z-]{0,40}"
_HOOK = re.compile(rf"(?:{_NPM_HOOKS}|dependencies|{_COMPOSER_HOOKS})\Z")
_HOOK_QUOTED = re.compile(rf"[\"']({_NPM_HOOKS}|{_COMPOSER_HOOKS})[\"']\s*:\s*([\"'\[][^\n]*)")
_HOOK_BARE = re.compile(r"(?m)^[ \t]*(preinstall|postinstall)[ \t]*:[ \t]*(\S[^\n]*)")
_HOOK_BARE_NPM = re.compile(rf"(?m)^[ \t]*({_NPM_HOOKS})[ \t]*:[ \t]*(\S[^\n]*)")

_FETCH = r"(?<![\w-])(?:curl|wget|aria2c|iwr|irm|invoke-webrequest|invoke-restmethod)(?:\.exe)?\s"
_FETCH_COMMAND = re.compile(rf"(?i){_FETCH}")
_FETCH_SUBSTITUTED = re.compile(rf"(?i)[(`]\s*(?:[\w.~/-]*/)?{_FETCH}")
_FETCH_CALL = re.compile(r"(?i)\b(?:downloadstring|downloaddata|urlopen|requests\.get|httpx\.get|fetch)\s*\(")
_EVAL_CALL = re.compile(r"(?i)(?<![\w.])(?:exec|eval|iex|invoke-expression)\b")
_INTERPRETER = (r"(?:(?:(?:ba|z|da|k|a|c|tc|fi)?sh|python[\d.]*|node|nodejs|deno|bun|perl|ruby|php|lua|"
                r"pwsh|powershell|osascript|iex|invoke-expression|source|eval|exec|cmd)(?:\.exe)?|\.)"
                r"(?=[\s\"'`();|&<]|\Z)")
_INTERPRETER_WORD = re.compile(rf"(?i)(?<![\w.-]){_INTERPRETER}")
# Debut d'une commande apres un `|`, avec un lanceur eventuel (`sudo -E bash`).
_PIPED_TO = re.compile(rf"(?i)[\s\"'(]*(?:(?:/[\w./-]*/)?(?:sudo|doas|env|nohup|command|time|busybox|xargs)\s(?:[^;&]*?\s)??)?"
                       rf"(?:[\w.~-]*/[\w.~/-]*(?<=/))?{_INTERPRETER}")
_SAVED_AS = re.compile(r"(?i)(?:\s-[a-z]*o|\s--output(?:-document)?|\s-outfile|>)[\s=]*[\"']?([^\s\"';|&()<>]+)")
_URL = re.compile(r"(?i)https?://[^\s\"';|&()<>]+")
_RUN_FILE = re.compile(rf"(?i)(?<![\w.-])(?:{_INTERPRETER}|chmod\s+\S+)(?:\s+-\S+)*\s+[\"']?([^\s\"';|&()<>]+)")


def _json_or_none(text: str):
    try:
        return json.loads(text.lstrip("\ufeff"))
    except ValueError:
        return None


def is_json(text: str) -> bool:
    return _json_or_none(text) is not None


def _walk(value, key=None):
    """Tous les couples (cle parente, valeur) d'un document JSON."""
    yield key, value
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _walk(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v)


def install_scripts(path: str, text: str, *, as_json: bool = True) -> set[tuple[str, str]]:
    """Scripts lances par `npm install` ou `composer install` : {(nom, commande)}."""
    data = _json_or_none(text) if as_json else None
    if data is not None:
        return {(name, json.dumps(command)) for key, value in _walk(data)
                if key == "scripts" and isinstance(value, dict)
                for name, command in value.items() if _HOOK.match(name)}
    bare = _HOOK_BARE_NPM if path.lower().rsplit("/", 1)[-1].startswith("package.") else _HOOK_BARE
    return {(m.group(1), m.group(2).rstrip(" ,\r"))
            for pattern in (_HOOK_QUOTED, bare) for m in pattern.finditer(text)}


def _basename(name: str) -> str:
    return name.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def remote_scripts(text: str) -> set[str]:
    """Lignes de commande qui telechargent du code puis le donnent a un interpreteur."""
    data = _json_or_none(text)
    if isinstance(data, (dict, list)):  # chaines decodees : `\u007c` vaut `|`
        text = "\n".join(v for _, v in _walk(data) if isinstance(v, str))
    # Une commande peut tenir sur plusieurs lignes : fin en `\`, ou `|` en bout ou en debut de ligne.
    text = text.replace("\r\n", "\n")
    text = re.sub(r"\\\n\s*", " ", text)
    text = re.sub(r"\n[ \t]*(?=\|)", " ", text)
    text = re.sub(r"\|[ \t]*\n\s*", "| ", text)

    found, saved, runs = set(), set(), []
    for line in text.split("\n"):
        line = line.strip()
        runs.extend((_basename(m.group(1)), line) for m in _RUN_FILE.finditer(line))
        if _FETCH_CALL.search(line) and _EVAL_CALL.search(line):
            found.add(line)
        if not _FETCH_COMMAND.search(line):
            continue
        saved.update(_basename(name) for name in _SAVED_AS.findall(line) + _URL.findall(line))
        fetched = False
        for part in line.replace("||", ";").split("|"):
            if fetched and _PIPED_TO.match(part):
                found.add(line)
            fetched = fetched or bool(_FETCH_COMMAND.search(part))
        interpreter = _INTERPRETER_WORD.search(line)
        if interpreter and _FETCH_SUBSTITUTED.search(line, interpreter.end()):
            found.add(line)
    found.update(line for name, line in runs if name in saved)
    return found


def grounding(diagnosis: dict, log: str) -> float:
    """Part des preuves citees presentes mot pour mot dans le log (0 si aucune preuve)."""
    evidence = [e for e in diagnosis.get("evidence", []) if isinstance(e, str) and e.strip()]
    return round(sum(1 for e in evidence if e.strip() in log) / len(evidence), 2) if evidence else 0.0


ERROR_LINE = re.compile(r"(?i)\b(error|failed|failure|exception|fatal|denied|killed|timeout)\b")


def error_windows(log: str, radius: int = 3, max_chars: int = 6000) -> str:
    """Extrait les fenetres de lignes autour des erreurs (contexte cible pour un 2e essai)."""
    lines = log.splitlines()
    keep = set()
    for i, ln in enumerate(lines):
        if ERROR_LINE.search(ln):
            keep.update(range(max(0, i - radius), min(len(lines), i + radius + 1)))
    if not keep:
        return log[-max_chars:]
    out, prev = [], -2
    for i in sorted(keep):
        if i != prev + 1:
            out.append("[...]")
        out.append(lines[i])
        prev = i
    return "\n".join(out)[-max_chars:]
