"""Nettoyage des logs avant envoi a un modele (surtout cloud).

Deux objectifs : masquer les secrets, et tronquer les logs trop longs
en gardant les parties utiles (debut + fin, ou la fin est la ou ca casse).
"""
import re

# password, passwd, passphrase, secret, token, api_key. La premiere lettre est a part : la
# recherche saute les caracteres qui ne peuvent rien commencer.
_KEYWORD = r"[pPsStTaA](?i:(?<=p)ass(?:word|wd|phrase)|(?<=s)ecret|(?<=t)oken|(?<=a)pi[_-]?key)"
_WORDS = ("passw", "passphrase", "secret", "token", "api_key", "api-key", "apikey")
_NAME_END = rf"(?:(?!{_KEYWORD})[A-Za-z0-9_.-])*"

# Textes ordinaires a ne pas masquer apres un nom evocateur.
# `"jsonwebtoken": "^9.0.2"` : une version de paquet, pas un secret.
_VERSION = (r"(?:(?:[\^~=]|[<>]=? ?)?v?\d{1,5}(?:\.(?:\d{1,5}|x|\*)){1,3}"
            r"(?:-(?:alpha|beta|rc|next|canary)[.\d]*)?|\*|latest)")
# `option --token is required` : une phrase, pas une valeur. `--secret id=...` : docker build.
_PROSE = (r"(?:(?:is|was|are|must|should|may|can|cannot|will|has|needs?|requires?|required|expects?|"
          r"missing|not|and|or|with|without|via|for|from|to|in|on|instead|option|options|flag|flags|"
          r"argument|value|est|doit|ou|et)(?![^\s,.;:)])|id=)")

# `pass` et `pwd` sont trop courants pour suffire (`# pass 24`, `PWD=/home/x`) : le contexte tranche.
_SHORT = r"(?:pass|pwd)"
_SHORT_WORDS = ("pass", "pwd")
_FLAG = r"(?:true|false|null|none|ok|yes|no|passed|failed|\d+[\"'])(?![^\s,;)}\]\"'])"


# `${NOM}` seul renvoie a une variable. `${NOM:-valeur}` peut contenir le secret : non exclu.
_PLACEHOLDER = r"[\"']?\$(?:\{\w+\}|\{\{[^{}\n]*\}\})[\"']?(?![^\s,;])"


def _at_start(prefix: str) -> str:
    """`prefix` (de longueur fixe) en debut de mot, y compris juste apres un echappement ecrit
    en toutes lettres (`\\n`, `%20`). Le controle vient apres le prefixe : la
    recherche saute ainsi directement d'un prefixe au suivant."""
    return (rf"{prefix}(?:(?<![\w.-]{prefix})|(?<=\\[nrt]{prefix})|(?<=%[0-9A-Fa-f]{{2}}{prefix})"
            rf"|(?<=\\u[0-9A-Fa-f]{{4}}{prefix}))")


_SLASH = r"(?:\\*/|%2F)"
_TIMESTAMP = r"(?:\d{4}-\d\d-\d\dT[\d:.]+Z[ \t]+)?"    # debut de chaque ligne d'un log GitHub
_SAME_COMMAND = r"(?:\\\r?\n|[^\n])"                    # `\` en fin de ligne : la commande continue
_VALUE = r"(?P<secret>\"[^\"\n]+\"|'[^'\n]+'|[^\s\"']\S*)"
_OPEN_QUOTE = r"(?P<quote>\\*[\"'])"
_QUOTED_TEXT = r"(?:(?!(?P=quote))(?:\\.|[^\\\n]))+"
_QUOTED = rf"(?P<secret>{_QUOTED_TEXT})"
# Entre une option et sa valeur : des espaces, une suite de ligne, une liste JSON d'arguments,
# ou un retour a la ligne si la valeur est seule sur la sienne.
_OPTION_SEP = (
    rf"(?:[ \t]+|[ \t]*\\\r?\n{_TIMESTAMP}[ \t]*|\\*[\"']\s*,\s*{_TIMESTAMP}\s*(?=\\*[\"'](?!-))|"
    rf"[ \t]*\r?\n{_TIMESTAMP}[ \t]*(?!\d{{4}}-\d\d-\d\dT|\S*:[ \t]*(?:\r?\n|\Z))"
    r"(?=[^\w\s]*\w)(?=\S+[ \t]*(?:\r?\n|\Z)))")

# (nom, mots, regex) -> remplace par [REDACTED:nom], ou seulement le groupe `secret` s'il existe.
# `mots` : la regex est ignoree si le texte n'en contient aucun (gain de temps seulement).
# Le log est une entree non fiable : chaque regex doit rester lineaire. On evite donc les
# parties libres qui se recouvrent (`x*mot x*`) et les recherches jusqu'a la fin du texte.
SECRET_PATTERNS = [
    # Prefixes reconnaissables : cherches n'importe ou, meme colles au texte qui precede
    # (`\n` ecrit en toutes lettres, `%20`).
    ("github_token", (), re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("aws_access_key", (), re.compile(r"AKIA[0-9A-Z]{16}(?![0-9A-Z])")),
    ("slack_token", (), re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("bearer", ("bearer",), re.compile(r"(?i)bearer(?:\s|%20)+[A-Za-z0-9._~+/=-]{16,}")),
    ("github_token", (), re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("gitlab_token", (), re.compile(r"glpat-[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)*")),
    ("npm_token", (), re.compile(r"npm_[A-Za-z0-9]{30,}")),
    # Prefixes courts, presents dans des mots ordinaires (`task_test_...`) : debut de mot exige.
    ("stripe_key", (), re.compile(rf"(?:{_at_start('[sr]k_')}(?:live|test)|{_at_start('whsec')})_[A-Za-z0-9]{{16,}}")),
    ("api_key", (), re.compile(rf"{_at_start('sk-')}(?:(?:ant|proj|svcacct|admin|or)-[A-Za-z0-9_-]{{20,}}|[A-Za-z0-9]{{32,}})")),
    ("google_key", (), re.compile(rf"{_at_start('AIza')}[A-Za-z0-9_-]{{30,}}")),
    ("jwt", (), re.compile(rf"{_at_start('eyJ')}[A-Za-z0-9_-]{{8,}}\.eyJ[A-Za-z0-9_-]{{8,}}\.[A-Za-z0-9_-]*")),
    ("slack_webhook", (), re.compile(
        rf"(?i)hooks\.slack\.com{_SLASH}(?:services|workflows|triggers){_SLASH}"
        rf"(?P<secret>[a-z0-9_-]+(?:{_SLASH}[a-z0-9_-]+)*)")),
    ("basic_auth", ("authorization",), re.compile(
        r"(?i)authorization(?:\\*[\"'])?\s*[=:]\s*(?:\\*[\"'])?basic(?:\s|%20)+"
        r"(?!(?:auth|authentication|authorization|credentials?|realm|header|scheme|required|missing)\b)"
        r"(?P<secret>[A-Za-z0-9+/_-]{4,}=*)")),
    ("url_credentials", (), re.compile(r"(?<=://)[^/\s:@]*:[^/\s@]*(?=@)")),
    # Jeton seul devant `@`. Un nom court (`git@`, une organisation Azure) n'est pas un secret.
    ("url_credentials", (), re.compile(r"(?<=://)[^/\s:@?#\[\]\"'<>]{20,}(?=@)")),
    # cle=valeur avec un nom evocateur : password=..., api_key: ..., secret=...
    # Le debut du nom est inutile (il est conserve) ; la fin s'arrete au mot-cle suivant.
    ("secret", _WORDS, re.compile(
        rf"{_KEYWORD}{_NAME_END}"
        r"\s*[=:]\s*(?P<secret>\"[^\"]+\"|'[^']+'|\S+)")),
    # JSON ou dict : "password": "...", y compris echappe (\"password\": \"...\").
    ("secret", _WORDS, re.compile(
        rf"(?i){_KEYWORD}{_NAME_END}\\*[\"']\s*[=:]\s*(?P<quote>\\*[\"'])"
        rf"(?!\[REDACTED:|{_VERSION}(?: \|\| {_VERSION})*(?P=quote))"
        r"(?P<secret>(?:(?!(?P=quote))(?:\\.|[^\\\n]))+)")),
    # Option de ligne de commande : --password ..., --api-key ...
    ("secret", (*_WORDS, *_SHORT_WORDS), re.compile(
        rf"(?i){_at_start('-')}-?(?!-|no-)[a-z0-9_.-]{{0,64}}(?:{_KEYWORD}|(?<=[-_]){_SHORT}){_OPTION_SEP}"
        rf"(?!-|\[REDACTED:|\\\r?\n|{_PROSE}){_VALUE}")),
    # Noms courts : DB_PASS=..., --db-pass=..., pass=..., "pass": "..."
    ("secret", _SHORT_WORDS, re.compile(
        rf"(?i)(?:(?<=_){_SHORT}[ \t]*[=:]|(?<=-){_SHORT}=|(?<![\w.$-]){_SHORT}=(?![/$]|[a-z]:\\|\d+(?!\S)))[ \t]*"
        rf"(?!{_FLAG}|{_PLACEHOLDER}){_VALUE}")),
    ("secret", _SHORT_WORDS, re.compile(
        rf"(?i)(?<=[_.\"'-]){_SHORT}\\*[\"']\s*:\s*{_OPEN_QUOTE}(?!\[REDACTED:|/|{_FLAG}){_QUOTED}")),
    # Balise : <password>...</password>. `${...}` renvoie a une variable, ce n'est pas la valeur.
    ("secret", ("</",), re.compile(
        rf"(?i)(?:{_KEYWORD}{_NAME_END}|(?<=[<_.-]){_SHORT})(?:\s(?:(?!{_KEYWORD}|{_SHORT})[^<>\n])*)?>"
        r"(?:<!\[CDATA\[)?(?!\[REDACTED:|\s|\$\{[^{}<>\n]*\}<)(?P<secret>[^<>\n]+)(?=(?:\]\]>)?</)")),
    # Couple JSON ou YAML : "name": "DB_PASSWORD", "value": "...", dans les deux ordres.
    ("secret", ("value",), re.compile(
        rf"(?i)(?:{_KEYWORD}{_NAME_END}|(?<=[_.-]){_SHORT})(?:\\*[\"'])?"
        rf"(?:\s*,\s*{_TIMESTAMP}\s*|[ \t]*\r?\n{_TIMESTAMP}[ \t]*)(?:\\*[\"'])?value(?:\\*[\"'])?\s*:\s*"
        rf"{_OPEN_QUOTE}?(?!\[REDACTED:)(?P<secret>(?(quote){_QUOTED_TEXT}|[^\s\"'\\{{\[|>]\S*))")),
    ("secret", ("value",), re.compile(
        rf"(?i)value\\*[\"']\s*:\s*{_OPEN_QUOTE}(?!\[REDACTED:){_QUOTED}(?P=quote)\s*,\s*{_TIMESTAMP}\s*"
        rf"\\*[\"'](?:name|key)\\*[\"']\s*:\s*\\*[\"'](?:(?!{_KEYWORD}|[_.-]{_SHORT})[^\"'\\\n])*"
        rf"(?:{_KEYWORD}|[_.-]{_SHORT})")),
    # Clients en ligne de commande. On avance jusqu'a l'option sans repasser par un second nom
    # de commande : la recherche reprendra a celui-ci.
    ("secret", ("mysql", "mariadb"), re.compile(
        r"(?<![=.-])(?:mysql|mariadb)(?:-?(?:dump|admin|import|check|show|slap|pump))?(?:\.exe)?[ \t]"
        rf"(?:(?!mysql|mariadb){_SAME_COMMAND})*?(?<=[\s\"'])-p(?!l\s|\d+:\d){_VALUE}")),
    ("secret", ("login", "sshpass"), re.compile(
        rf"(?:(?:docker|podman|registry)[ \t]+login[ \t](?:(?!login){_SAME_COMMAND})*?(?<=\s)|sshpass[ \t]+)"
        rf"-p[ \t]*{_VALUE}")),
    ("secret", ("curl",), re.compile(
        rf"(?i:curl)(?:\.exe)?[ \t](?:(?!(?i:curl)){_SAME_COMMAND})*?(?<=[\s\"'])"
        r"(?:-[a-zA-Z#]{0,8}[uU]|--(?:proxy-)?user)(?:[ \t]+|=)?(?!\d+:\d+(?!\S))(?P<quote>[\"'])?"
        r"[^\s:\"']*:(?!//)(?P<secret>(?(quote)[^\"'\n]+|[^\s\"']+))")),
]

_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _private_keys(text: str) -> list[tuple[int, int]]:
    """Positions des blocs de cle privee. Sans fin de bloc, on s'arrete au premier debut :
    relancer la recherche depuis chaque debut serait quadratique."""
    spans, pos = [], 0
    while (begin := _KEY_BEGIN.search(text, pos)) and (end := _KEY_END.search(text, begin.end())):
        spans.append((begin.start(), end.end()))
        pos = end.end()
    return spans


def _useful_patterns(text: str) -> list[tuple[str, re.Pattern]]:
    lowered = text.lower()
    return [(name, pattern) for name, words, pattern in SECRET_PATTERNS
            if not words or any(word in lowered for word in words)]


def find_secrets(text: str) -> list[str]:
    """Les valeurs que `redact` masquerait, chaque motif etant applique au texte d'origine."""
    found = [text[start:end] for start, end in _private_keys(text)]
    for _, pattern in _useful_patterns(text):
        group = "secret" if "secret" in pattern.groupindex else 0
        found.extend(m.group(group) for m in pattern.finditer(text))
    return found


def redact(text: str) -> tuple[str, int]:
    """Retourne (texte nettoye, nombre de remplacements)."""
    spans = _private_keys(text)
    parts, pos = [], 0
    for start, end in spans:
        parts += [text[pos:start], "[REDACTED:private_key]"]
        pos = end
    text = "".join(parts) + text[pos:]
    count = len(spans)
    for name, pattern in _useful_patterns(text):
        label = f"[REDACTED:{name}]"
        if "secret" in pattern.groupindex:
            text, n = pattern.subn(
                lambda m: m.group(0)[:m.start("secret") - m.start()] + label
                + m.group(0)[m.end("secret") - m.start():], text)
        else:
            text, n = pattern.subn(label, text)
        count += n
    return text, count


def truncate(text: str, max_chars: int = 12000, head: int = 2000) -> str:
    """Garde le debut et surtout la fin du log (la ou l'erreur se trouve)."""
    if len(text) <= max_chars:
        return text
    tail = max_chars - head
    return f"{text[:head]}\n\n[... {len(text) - max_chars} caracteres omis ...]\n\n{text[-tail:]}"


def sanitize(raw: str, max_chars: int = 12000) -> tuple[str, int]:
    cleaned = ANSI.sub("", raw)
    cleaned, n = redact(cleaned)
    return truncate(cleaned, max_chars), n
