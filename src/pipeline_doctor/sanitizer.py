"""Nettoyage des logs avant envoi a un modele (surtout cloud).

Deux objectifs : masquer les secrets, et tronquer les logs trop longs
en gardant les parties utiles (debut + fin, ou la fin est la ou ca casse).
"""
import re

_KEYWORD = r"(?:password|passwd|secret|token|api[_-]?key)"

# (nom, regex) -> remplace par [REDACTED:nom], ou seulement le groupe `secret` s'il existe.
# Le log est une entree non fiable : chaque regex doit rester lineaire. On evite donc les
# parties libres qui se recouvrent (`x*mot x*`) et les recherches jusqu'a la fin du texte.
SECRET_PATTERNS = [
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("url_credentials", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")),
    # cle=valeur avec un nom evocateur : password=..., api_key: ..., secret=...
    # Le debut du nom est inutile (il est conserve) ; la fin s'arrete au mot-cle suivant.
    ("secret", re.compile(
        rf"(?i){_KEYWORD}(?:(?!{_KEYWORD})[A-Za-z0-9_.-])*"
        r"\s*[=:]\s*(?P<secret>\"[^\"]+\"|'[^']+'|\S+)")),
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
