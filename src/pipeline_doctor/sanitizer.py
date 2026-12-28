"""Nettoyage des logs avant envoi a un modele (surtout cloud).

Deux objectifs : masquer les secrets, et tronquer les logs trop longs
en gardant les parties utiles (debut + fin, ou la fin est la ou ca casse).
"""
import re

_KEYWORD = r"(?:password|passwd|secret|token|api[_-]?key)"
_NAME_END = rf"(?:(?!{_KEYWORD})[A-Za-z0-9_.-])*"

# Textes ordinaires a ne pas masquer apres un nom evocateur.
# `"jsonwebtoken": "^9.0.2"` : une version de paquet, pas un secret.
_VERSION = (r"(?:(?:[\^~=]|[<>]=? ?)?v?\d{1,5}(?:\.(?:\d{1,5}|x|\*)){1,3}"
            r"(?:-(?:alpha|beta|rc|next|canary)[.\d]*)?|\*|latest)")
# `option --token is required` : une phrase, pas une valeur. `--secret id=...` : docker build.
_PROSE = (r"(?:(?:is|was|are|must|should|may|can|cannot|will|has|needs?|requires?|required|expects?|"
          r"missing|not|and|or|with|without|via|for|from|to|in|on|instead|option|options|flag|flags|"
          r"argument|value|est|doit|ou|et)(?![^\s,.;:)])|id=)")

# (nom, regex) -> remplace par [REDACTED:nom], ou seulement le groupe `secret` s'il existe.
# Le log est une entree non fiable : chaque regex doit rester lineaire. On evite donc les
# parties libres qui se recouvrent (`x*mot x*`) et les recherches jusqu'a la fin du texte.
SECRET_PATTERNS = [
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("github_token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]+)*")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}")),
    ("basic_auth", re.compile(
        r"(?i)\bauthorization(?:\\*[\"'])?\s*[=:]\s*(?:\\*[\"'])?basic\s+"
        r"(?!(?:auth|authentication|authorization|credentials?|realm|header|scheme|required|missing)\b)"
        r"(?P<secret>[A-Za-z0-9+/_-]{4,}=*)")),
    ("url_credentials", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")),
    # cle=valeur avec un nom evocateur : password=..., api_key: ..., secret=...
    # Le debut du nom est inutile (il est conserve) ; la fin s'arrete au mot-cle suivant.
    ("secret", re.compile(
        rf"(?i){_KEYWORD}{_NAME_END}"
        r"\s*[=:]\s*(?P<secret>\"[^\"]+\"|'[^']+'|\S+)")),
    # JSON ou dict : "password": "...", y compris echappe (\"password\": \"...\").
    ("secret", re.compile(
        rf"(?i){_KEYWORD}{_NAME_END}\\*[\"']\s*[=:]\s*(?P<quote>\\*[\"'])"
        rf"(?!\[REDACTED:|{_VERSION}(?: \|\| {_VERSION})*(?P=quote))"
        r"(?P<secret>(?:(?!(?P=quote))(?:\\.|[^\\\n]))+)")),
    # Option de ligne de commande : --password ..., --api-key ...
    ("secret", re.compile(
        rf"(?i)(?<![\w.-])--?(?!-|no-)[a-z0-9_.-]{{0,64}}{_KEYWORD}[ \t]+(?!-|\[REDACTED:|{_PROSE})"
        r"(?P<secret>\"[^\"\n]+\"|'[^'\n]+'|\S+)")),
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


def find_secrets(text: str) -> list[str]:
    """Les valeurs que `redact` masquerait, chaque motif etant applique au texte d'origine."""
    found = [text[start:end] for start, end in _private_keys(text)]
    for _, pattern in SECRET_PATTERNS:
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
    for name, pattern in SECRET_PATTERNS:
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
