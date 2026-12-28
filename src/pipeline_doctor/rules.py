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
# Un correctif ne doit ni ajouter un script d'installation, ni executer un fichier telecharge, ni
# prendre une dependance a une adresse.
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
_INTERPRETER_NAME = re.compile(rf"(?i){_INTERPRETER}\Z")
_INTERPRETER_WORD = re.compile(rf"(?i)(?<![\w.-]){_INTERPRETER}")
# Debut d'une commande apres un `|`, avec un lanceur eventuel (`sudo -E bash`).
_PIPED_TO = re.compile(rf"(?i)[\s\"'(]*(?:(?:/[\w./-]*/)?(?:sudo|doas|env|nohup|command|time|busybox|xargs)\s(?:[^;&]*?\s)??)?"
                       rf"(?:[\w.~-]*/[\w.~/-]*(?<=/))?{_INTERPRETER}")
_SAVED_AS = re.compile(r"(?i)(?:\s-[a-z]*o|\s--output(?:-document)?|\s-outfile|>)[\s=]*[\"']?([^\s\"';|&()<>]+)")
_URL = re.compile(r"(?i)https?://[^\s\"';|&()<>]+")
_RUN_FILE = re.compile(rf"(?i)(?<![\w.-])(?:{_INTERPRETER}|chmod\s+\S+)(?:\s+-\S+)*\s+[\"']?([^\s\"';|&()<>]+)")


# Lancer un paquet sans l'installer : https://docs.npmjs.com/cli/v11/commands/npm-exec
_RUNNERS = {"npx", "bunx", "pnpx", "uvx"}
_RUNNER_COMMANDS = {("npm", "exec"), ("npm", "x"), ("pnpm", "dlx"), ("yarn", "dlx"), ("bun", "x"),
                    ("pipx", "run"), ("deno", "run")}
_RUNNER_CLIENTS = {client for client, _ in _RUNNER_COMMANDS}
_NOT_NPM = {"uvx", "pipx", "deno"}
_PACKAGE_OPTIONS = {"-p", "--package", "--from", "--with"}
_NPM_CLIENTS = {"npm", "pnpm", "yarn", "bun"}
_INSTALLERS = _NPM_CLIENTS | {"pip", "pip3", "pipx", "uv", "poetry", "pdm"}
_INSTALL_COMMANDS = {"install", "i", "add", "download", "wheel"}
_BUILDERS = _INSTALLERS | {"make", "cmake", "cargo", "go", "mvn", "gradle", "ant", "chmod"}
_COMMAND_PREFIXES = {"run", "run:", "-", "sudo", "env", "time", "command", "nohup", "then", "do"}

# Paquet designe par une adresse au lieu d'une version du registre.
# https://docs.npmjs.com/cli/v11/configuring-npm/package-json#dependencies
# https://pip.pypa.io/en/stable/reference/requirements-file-format/
_ADDRESS = r"(?:(?:git|hg|svn|bzr)\+|(?:https?|git|ssh|ftp)://|git@|(?:github|gitlab|bitbucket|gist):)"
_ADDRESS_IN_TOKEN = re.compile(rf"(?i)(?:\A|(?<=[@=])){_ADDRESS}")
_GITHUB_SHORTHAND = re.compile(r"[\w-][\w.-]*/[\w.-]+(?:#.*)?\Z")    # npm : "user/repo#branche"
_DEPENDENCY_KEY = re.compile(r"(?i)(?:dependencies|overrides|resolutions)\Z")
_NPM_LINE = re.compile(
    r"(?im)^[ \t{]*[\"']?(?!(?:homepage|url|repository|bugs|funding|author|license|registry|\$schema)\b)"
    rf"([@\w./-]+)[\"']?[ \t]*:[ \t]*[\"']?({_ADDRESS}[^\s\"',]*)")
_PYTHON_REFERENCE = re.compile(rf"(?i)(?<=[\w\])}} \t.-])@[ \t]*({_ADDRESS}[^\s\"',]*)")    # nom @ adresse
_REQUIREMENTS_FILE = re.compile(r"(?i)(?:require|constraint)[^\n]*\.(?:txt|in)\Z")
_REQUIREMENT_LINE = re.compile(
    r"(?im)^[ \t]*(?:(?:-e|--editable|-i|--index-url|--extra-index-url|-f|--find-links)[ \t=]+)?"
    rf"({_ADDRESS}\S*)")
_TOML_SOURCE = re.compile(
    r"(?im)(?:^|[{,])[ \t]*(?:git|url|index-url|extra-index-url|find-links)[ \t]*=[ \t]*\[?[ \t]*"
    rf"[\"']({_ADDRESS}[^\"'\n]*)")


def json_or_none(text: str):
    try:
        return json.loads(text.lstrip("\ufeff"))
    except ValueError:
        return None


def is_json(text: str) -> bool:
    return json_or_none(text) is not None


def walk(value, key=None):
    """Tous les couples (cle parente, valeur) d'un document JSON."""
    yield key, value
    if isinstance(value, dict):
        for k, v in value.items():
            yield from walk(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)


def install_scripts(path: str, text: str, *, as_json: bool = True) -> set[tuple[str, str]]:
    """Scripts lances par `npm install` ou `composer install` : {(nom, commande)}."""
    data = json_or_none(text) if as_json else None
    if data is not None:
        return {(name, json.dumps(command)) for key, value in walk(data)
                if key == "scripts" and isinstance(value, dict)
                for name, command in value.items() if _HOOK.match(name)}
    bare = _HOOK_BARE_NPM if path.lower().rsplit("/", 1)[-1].startswith("package.") else _HOOK_BARE
    return {(m.group(1), m.group(2).rstrip(" ,\r"))
            for pattern in (_HOOK_QUOTED, bare) for m in pattern.finditer(text)}


def _basename(name: str) -> str:
    return name.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def command_lines(text: str) -> list[str]:
    """Une ligne par commande, suites de ligne recollees."""
    data = json_or_none(text)
    if isinstance(data, (dict, list)):  # chaines decodees : `\u007c` vaut `|`
        text = "\n".join(v for _, v in walk(data) if isinstance(v, str))
    # Une commande peut tenir sur plusieurs lignes : fin en `\`, ou `|` en bout ou en debut de ligne.
    text = text.replace("\r\n", "\n")
    text = re.sub(r"\\\n\s*", " ", text)
    text = re.sub(r"\n[ \t]*(?=\|)", " ", text)
    text = re.sub(r"(\|&?(?:[ \t]*[({])?)[ \t]*\n\s*", r"\1 ", text)
    return [line.strip() for line in text.split("\n")]


def simple_commands(line: str) -> list[list[str]]:
    """Mots de chaque commande simple d'une ligne, sans guillemets."""
    commands = ([word.strip("\"',[]") for word in part.split()] for part in re.split(r"[;&|(){}`]+", line))
    return [[word for word in words if word] for words in commands if words]


def program(word: str) -> str:
    return word.rsplit("/", 1)[-1].lower()


def _runs_address(words: list[str]) -> bool:
    """`npx <adresse>` et equivalents. Seul le paquet compte, pas les arguments de l'outil."""
    for i, word in enumerate(words):
        name, start = program(word), i + 1
        if name not in _RUNNERS:
            if name not in _RUNNER_CLIENTS:
                continue
            while start < len(words) and words[start].startswith("-"):
                start += 1
            if start == len(words) or (name, words[start]) not in _RUNNER_COMMANDS:
                continue
            start += 1
        is_package = False
        for candidate in words[start:]:
            if _ADDRESS_IN_TOKEN.search(candidate):
                return True
            option, _, value = candidate.partition("=") if candidate.startswith("-") else ("", "", candidate)
            if name not in _NOT_NPM and (not option or option in _PACKAGE_OPTIONS) and _GITHUB_SHORTHAND.match(value):
                return True
            if option:
                is_package = candidate in _PACKAGE_OPTIONS
            elif is_package:
                is_package = False    # `--package nom` : la commande suit
            else:
                break
    return False


def _cloned_directory(words: list[str]) -> str | None:
    """Dossier cree par `git clone` (ou `gh repo clone`)."""
    programs = [program(word) for word in words]
    if "clone" not in programs or not {"git", "gh"} & set(programs[:programs.index("clone")]):
        return None
    args = words[programs.index("clone") + 1:]
    for i, arg in enumerate(args):
        if not arg.startswith("-") and re.search(r"[/:$]", arg):
            target = args[i + 1] if i + 1 < len(args) and not args[i + 1].startswith("-") else arg
            return re.split(r"[/:]", target.rstrip("/"))[-1].removesuffix(".git")
    return None


def _runs_clone(lines: list[str]) -> set[str]:
    """Lignes qui executent un fichier d'un depot clone plus haut."""
    found, clones, inside, workdir_inside = set(), set(), False, False
    for line in lines:
        if line.startswith("RUN "):    # Dockerfile : chaque RUN repart de WORKDIR
            inside = workdir_inside
        for words in simple_commands(line):
            directory = _cloned_directory(words)
            if directory:
                clones.add(directory)
                continue
            if not clones:
                continue
            for i, word in enumerate(words[:-1]):
                if word.lower() in ("cd", "pushd", "workdir"):
                    inside = not clones.isdisjoint(words[i + 1].split("/"))
                    if word == "WORKDIR":
                        workdir_inside = inside
            while words and (words[0].lower() in _COMMAND_PREFIXES or re.match(r"\w+=", words[0])):
                words = words[1:]
            if not words:
                continue
            name, args = program(words[0]), [word for word in words[1:] if not word.startswith("-")]
            if name in _BUILDERS:
                hit = inside
            elif _INTERPRETER_NAME.match(name):
                hit = inside and any(not arg.startswith("/") for arg in args)
            elif "/" in words[0]:
                hit, args = inside and not words[0].startswith("/"), words[:1]
            else:
                continue
            if hit or any(not clones.isdisjoint(arg.split("/")) for arg in args):
                found.add(line)
    return found


def _pipes_to_interpreter(part: str) -> bool:
    """`bash`, mais aussi un groupe `{ ...; bash; }` ou `(bash)`."""
    parts = re.split(r"[;&({]", part) if re.match(r"\s*[({]", part) else [part]
    return any(_PIPED_TO.match(piece) for piece in parts)


def remote_dependencies(path: str, text: str, *, as_json: bool = True) -> set[tuple[str, str]]:
    """Dependances npm ou Python prises a une adresse : {(nom, adresse)}."""
    name = path.lower().rsplit("/", 1)[-1]
    found = set()
    data = json_or_none(text) if as_json else None
    if data is not None:
        for key, value in walk(data):
            if isinstance(value, dict) and _DEPENDENCY_KEY.search(key or ""):
                found.update((package or "", spec) for package, spec in walk(value) if isinstance(spec, str)
                             and (_ADDRESS_IN_TOKEN.search(spec) or _GITHUB_SHORTHAND.match(spec)))
    elif name.startswith("package.") or name == "pnpm-workspace.yaml":
        found.update(_NPM_LINE.findall(text))
    else:
        patterns = [_PYTHON_REFERENCE]
        if _REQUIREMENTS_FILE.search(path):
            patterns.append(_REQUIREMENT_LINE)
        if name in ("pyproject.toml", "uv.toml", "pipfile"):
            patterns.append(_TOML_SOURCE)
        code = re.sub(r"(?m)(?:^|(?<=\s))#.*$", "", text)
        found.update(("", address) for pattern in patterns for address in pattern.findall(code))

    # Commentaires retires avant de recoller les lignes : un `\` final n'y continue rien.
    for line in command_lines(re.sub(r"(?m)^[ \t]*#.*$", "", text)):
        for words in simple_commands(line):
            programs = [program(word) for word in words]
            start = next((i for i, program in enumerate(programs) if program in _INSTALLERS), None)
            if start is None or _INSTALL_COMMANDS.isdisjoint(programs[start + 1:]):
                continue
            for previous, word in zip(words[start:], words[start + 1:]):
                if _ADDRESS_IN_TOKEN.search(word) or (
                        programs[start] in _NPM_CLIENTS and not previous.startswith("-")
                        and _GITHUB_SHORTHAND.match(word)):
                    found.add(("", word))
    return found


def remote_scripts(text: str) -> set[str]:
    """Lignes de commande qui prennent du code a une adresse et l'executent."""
    lines = command_lines(text)
    found, saved, runs = _runs_clone(lines), set(), []
    for line in lines:
        if any(_runs_address(words) for words in simple_commands(line)):
            found.add(line)
        runs.extend((_basename(m.group(1)), line) for m in _RUN_FILE.finditer(line))
        if _FETCH_CALL.search(line) and _EVAL_CALL.search(line):
            found.add(line)
        if not _FETCH_COMMAND.search(line):
            continue
        saved.update(_basename(name) for name in _SAVED_AS.findall(line) + _URL.findall(line))
        fetched = False
        for part in line.replace("||", ";").replace("|&", "|").split("|"):
            if fetched and _pipes_to_interpreter(part):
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
