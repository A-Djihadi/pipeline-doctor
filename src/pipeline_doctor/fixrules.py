"""Ce qu'un correctif propose a le droit de faire (stdlib, aucune I/O). Le reste revient a un humain (ADR-0008).

1. Changer du code source, hors tests, reglages d'outils, fichiers de build et scripts, sans y ajouter
   d'adresse, d'appel reseau, de commande, de texte execute ni de commentaire qui fait taire un controle.
2. Changer le numero de version d'un paquet ou d'une image deja declares.

La garde compare le texte d'origine et le texte corrige : ce que le fichier contient deja ne bloque pas.
Les ajouts interdits dans du code sont reconnus par motifs, au mieux : la relecture humaine reste le
dernier controle.
"""
import json
import re
import tomllib
from collections import Counter

# ---------------------------------------------------------------- 1. fichiers permis

_SOURCE = re.compile(r"(?i)\.(?:pyi?|[mc]?[jt]sx?|java|kt|scala|go|rs|rb|php|cs|cc|cpp|c|hpp|h|swift)\Z")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_TEST_WORDS = {"test", "tests", "testing", "testdata", "unittest", "unittests", "conftest", "spec", "specs", "fixture", "fixtures",
               "mock", "mocks", "snapshots", "cypress", "playwright"}
_TEST_NAME = re.compile(r"(?:\A|[/._-])e2e(?:[/._-]|\Z)|[a-z]IT\.\w+\Z")
_TOOL_FILE = re.compile(
    r"(?i)(?:\A|/)(?:(?:setup|extconf|conf|build|conanfile|rakefile|noxfile|fabfile|dangerfile|magefile|gulpfile|gruntfile)\.\w+|Package\.swift"
    r"|(?:jest|vitest|karma|webpack|rollup|babel|eslint)[.-][\w.-]+|[\w.-]+\.conf(?:ig)?\.\w+)\Z")
_SCRIPT_DIRECTORY = re.compile(r"(?i)\A(?:tools|build|ci|hack)/|(?:\A|/)(?:bin|scripts?|buildSrc)/")
_PRIVATE = re.compile(r"(?i)\A/|(?:\A|/)\.|secret|credential")    # `..`, fichiers caches, identifiants


def is_test(path: str) -> bool:
    return bool(_TEST_NAME.search(path)) or any(word.lower() in _TEST_WORDS for word in _WORD.findall(path))


def is_readable(path: str) -> bool:
    """Code source ou test que le modele peut lire."""
    return bool(_SOURCE.search(path)) and not _PRIVATE.search(path)


def is_editable(path: str) -> bool:
    if _manifest(path):
        return not _PRIVATE.search(path) and not is_test(path.rpartition("/")[0])
    return is_readable(path) and not (is_test(path) or _TOOL_FILE.search(path) or _SCRIPT_DIRECTORY.search(path))


# ---------------------------------------------------------------- 2. changement de version
# Les numeros de version sont remplaces par `#` dans les deux textes, qui doivent devenir identiques.
# Un numero ne compte que la ou le format declare un paquet ou une image.

_V = (r"(?!\d{1,3}(?:\.\d{1,3}){3}(?![\w.]))"    # une adresse IP n'est pas une version
      r"\d{1,9}(?:\.\d{1,9}){0,4}(?:[-.]?(?:alpha|beta|rc|a|b|dev|post|pre|preview|next|canary)[-.]?\d{0,9}){0,2}(?!\w)")
_ANY_VERSION = re.compile(rf"(?<![\w.])(v?){_V}")
_REQUIREMENT = re.compile(
    rf"(?m)^[ \t]*+[\w.-]++(?:\[[\w ,.-]*\])?[ \t]*+(?:,?[ \t]*+[<>=!~]{{1,3}}[ \t]*+{_V}(?:\.\*)?[ \t]*+)+")
_COMPARED = re.compile(rf"([<>=!~][ \t]*){_V}")
_NOT_A_RANGE = re.compile(r"[^\s^~<>=!|,#.*xv-]")
_JSON_SECTION = re.compile(r"(?i)dependencies\Z|\A(?:overrides|resolutions|require|require-dev)\Z")
_TOML_SECTION = re.compile(r"(?i)dependencies\Z|\A(?:dependency-groups|requires)\Z")
_PLATFORMS = ("python", "php")    # contrainte sur le langage, pas un paquet


def _requirements(text: str) -> str:
    return _REQUIREMENT.sub(lambda m: _COMPARED.sub(r"\1#", m.group()), text)


def _mask_section(value):
    if isinstance(value, dict):
        return {k: v if k in _PLATFORMS else _mask_section(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_section(v) for v in value]
    if not isinstance(value, str):
        return value
    masked = _ANY_VERSION.sub(r"\1#", value)
    return masked if "#" in masked and not _NOT_A_RANGE.search(masked) else _requirements(value)


def _mask_tables(table, section, nested):
    if not isinstance(table, dict):
        return table
    return {k: _mask_section(v) if section.search(k) else _mask_tables(v, section, nested) if nested(k) else v
            for k, v in table.items()}


def _json(text: str):
    return _mask_tables(json.loads(text), _JSON_SECTION, lambda key: key == "pnpm")


def _toml(text: str):
    return _mask_tables(tomllib.loads(text), _TOML_SECTION, lambda key: True)


def _after(*patterns: str):
    """Masque le numero qui suit le premier groupe de chaque motif."""
    compiled = [re.compile(pattern) for pattern in patterns]

    def mask(text: str) -> str:
        for pattern in compiled:
            text = pattern.sub(r"\1#", text)
        return text
    return mask


_GEM = re.compile(rf"""(?m)^[ \t]*gem[ \t]+(['"])[\w.-]+\1(?:,[ \t]*(['"])[~<>=! ]*{_V}\2)+""")
_GEM_VERSION = re.compile(rf"""(['"][~<>=! ]*){_V}(?=['"])""")
_IMAGE = r"[\w./-]+(?::\d+/[\w./-]+)?:"
_MANIFESTS = tuple((re.compile(rf"(?i)(?:\A|/)(?:{name})\Z"), mask) for name, mask in (
    (r"package\.json|composer\.json", _json),
    (r"pyproject\.toml|Cargo\.toml", _toml),
    (r"[\w.-]*(?:requirements|constraints)[\w.-]*\.(?:txt|in)|requirements/[\w.-]+\.(?:txt|in)", _requirements),
    (r"go\.mod", _after(rf"(?m)^([ \t]*(?:require[ \t]+)?[\w-]+\.[\w./~-]+[ \t]+v){_V}(?=(?:\+incompatible)?[ \t]*(?://.*)?$)")),
    (r"Gemfile", lambda text: _GEM.sub(lambda m: _GEM_VERSION.sub(r"\1#", m.group()), text)),
    (r"pom\.xml", _after(
        r"(<(?:dependency|plugin|parent|extension)>\s*+(?:<groupId>[^<>]*</groupId>\s*+)?<artifactId>[^<>]*</artifactId>\s*+<version>)"
        rf"{_V}(?=[\w.-]*</version>)",
        rf"(<(?!java|jdk)(?:[\w.-]+[.-]version|version[.-][\w.-]+)>){_V}(?=[\w.-]*</)")),
    (r"build\.gradle(?:\.kts)?", _after(
        rf"""(['"][\w.-]+:[\w.-]+:){_V}(?=[\w.-]*['"])""",
        rf"""(\b(?:id|kotlin)[ (]+['"][\w.-]+['"]\)?[ \t]+version[ \t]+['"]){_V}(?=[\w.-]*['"])""")),
    (r"(?:Dockerfile|Containerfile)(?:\.[\w-]+)?|[\w-]+\.Dockerfile", _after(
        rf"(?mi)^(FROM[ \t]+(?:--platform=\S+[ \t]+)?{_IMAGE}){_V}(?=[\w.-]*(?:[ \t]+AS[ \t]+[\w.-]+)?[ \t]*$)")),
    (r"(?:docker-)?compose[\w.-]*\.ya?ml", _after(
        rf"""(?m)^([ \t]*(?:-[ \t]+)?image:[ \t]*['"]?{_IMAGE}){_V}(?=[\w.-]*['"]?[ \t]*(?:#.*)?$)""")),
))


def _manifest(path: str):
    return next((mask for name, mask in _MANIFESTS if name.search(path)), None)


def _only_versions_change(mask, before: str, after: str) -> bool:
    if _ANY_VERSION.sub(r"\1#", before) != _ANY_VERSION.sub(r"\1#", after):
        return False
    try:
        return mask(before) == mask(after)
    except (ValueError, RecursionError):    # JSON ou TOML illisible
        return False


# ---------------------------------------------------------------- 3. ajouts interdits dans du code

_ADDRESS = re.compile(
    r"""(?i)://[^\s/?#"'`<>|;,()]*"""
    r"""|["'`]//[\w.-]+"""
    r"|(?<![\w.-])[\w.-]+@[\w-]+\.[\w.-]+:"
    r"|(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])"
    r"""|(?:host|hostname|proxy|endpoint|server|ur[il]|domain|registry|address)["']?[ \t]*[=:][ \t]*["'`](?:[\w-]+\.)+[a-z]{2,}(?=[:/"'`])"""
    r"(?<!\.js)(?<!\.ts)(?<!\.py)(?<!\.json)(?<!\.html)")

# Une ligne qui importe un module, ou une ligne d'un bloc `import (...)` de Go.
_IMPORT = re.compile(
    r"""^\s*(?:import|from|use|using|extern|require(?:_once|_relative)?|#\s*include)\b|\b(?:require|import)\s*\("""
    r"""|^\s*(?:[\w.]+\s+)?"[\w./-]+"\s*$""")
_PLAIN_IMPORT = re.compile(r"""\s*(?:import\s+)?["']?([\w./]+)["']?;?\s*\Z""")
_NETWORK_MODULE = re.compile(
    r"(?:\b(?:import|from)\s+|,\s*)(?:urllib3?(?!\.parse)|requests|httpx|http\.client|aiohttp|socket|socketserver|ftplib|smtplib|telnetlib|"
    r"paramiko|websockets?|pycurl|xmlrpc)\b"
    r"""|["'](?:node:)?(?:https?|http2|net|tls|dgram|ws|got|axios|undici|superagent|request|node-fetch|open-uri|faraday|httparty|rest-client|"""
    r"""socket|net/(?!url["'])[\w/.-]+|crypto/tls|golang\.org/x/net[\w/.-]*)["']"""
    r"|\b(?:java\.net\.(?!URI\b|URLEncoder|URLDecoder)|javax\.net\b|java\.nio\.channels|okhttp3|retrofit2|org\.apache\.http|io\.ktor\.client|"
    r"std::net|tokio::net|reqwest|hyper|ureq|System\.Net\b|GuzzleHttp)|<(?:curl/|sys/socket|netdb|winsock)")
_NETWORK_CALL = re.compile(
    r"\b(?:requests|httpx|axios|got|superagent|undici|reqwest|ureq|Faraday|HTTParty|RestClient|https?|net|tls|dgram|urllib3|aiohttp|smtplib|"
    r"ftplib|socket)\s*(?:\.|::)\s*(?:get|post|put|patch|delete|head|request|options|Get|Post|PostForm|Head|Dial\w*|Listen\w*|NewRequest\w*|"
    r"connect|createConnection|createSocket|create_connection|socket|Socket|Session|Client\w*|AsyncClient|PoolManager|SMTP\w*|FTP\w*|stream|blocking)\b"
    r"|\b(?:urlopen|urlretrieve|HTTPS?Connection|XMLHttpRequest|WebSocket|EventSource|sendBeacon|openConnection|openStream|HttpClient|"
    r"HttpURLConnection|RestTemplate|WebClient|WebRequest|OkHttpClient|TcpClient|TcpStream|UdpSocket|TCPSocket|UDPSocket|ServerSocket|"
    r"DatagramSocket|URLSession|SoapClient|p?fsockopen|stream_socket_client|curl_\w+|getaddrinfo|gethostbyname|Net::HTTP|URI\.open|new\s+Socket)\b"
    r"|(?:(?<![\w.])|\b(?:window|globalThis|self)\.)fetch\s*\(|\b(?:axios|got)\s*\(")

_COMMAND_MODULE = re.compile(
    r"(?:\b(?:import|from)\s+|,\s*)(?:subprocess|pty|pexpect|popen2)\b|\bfrom\s+os\s+import\b.*\b(?:system|popen|exec\w+|spawn\w+)"
    r"""|["'](?:node:)?(?:child_process|shelljs|execa|cross-spawn|zx|node-pty|os/exec|open3|pty)["']"""
    r"|\b(?:std::process|tokio::process|sys\.process)\b")
_COMMAND = re.compile(
    r"\bos\.(?:system|popen|exec\w+|spawn\w+|posix_spawn\w*|startfile|StartProcess)\b"
    r"|\bsubprocess\.(?!CalledProcessError|SubprocessError|TimeoutExpired|PIPE|DEVNULL|STDOUT)\w+|\bPopen\b|\bcreate_subprocess_\w+|\bpty\.spawn\b"
    r"|\bchild_process\b|\b(?:exec|spawn|execFile)Sync\b|\bexecFile\b|\bexeca\b|(?<![\w.:>$])spawn\s*\(|\b(?:Deno|Bun)\.(?:run|Command|spawn\w*|\$)"
    r"|\bgetRuntime\b|\bProcessBuilder\b|\bexec\.Command\w*|\bsyscall\.(?:Exec|ForkExec|StartProcess)\b|\bCommand::new\b"
    r"|(?<![\w$])(?<!platform\.)(?:system|popen|shell_exec|passthru|proc_open|pcntl_exec|posix_spawnp?|exec[lv]p?e?|WinExec|ShellExecute\w*)\s*\("
    r"|\b(?:Kernel|IO|Open3|PTY)\.(?:system|popen\w*|spawn|exec|capture\w*|pipeline\w*)|%x[({\[]|\bProcess\.(?:Start|spawn)\b|\bProcessStartInfo\b")
_METHOD_EXEC = re.compile(r"\.exec\s*\(")    # `regex.exec(...)` est courant : voir `_commands`
_BACKTICKS = re.compile(r"(?m)^(?![ \t]*(?:#|//|\*))[^`\n]*(`[^`\n]*`)")
_EXECUTED_TEXT = re.compile(
    r"(?<![\w.$>:])(?:eval\b|exec\s*\()|\b(?:window|globalThis|builtins|Kernel)\.(?:eval|exec)\b|[\"']eval[\"']"
    r"|(?<![\w.])(?:compile|Function)\s*\(|\bnew\s+Function\b|\.constructor\s*\(|\brequire\s*\(\s*+(?![\"'`])"
    r"|\b(?:__import__|__builtins__|import_module|create_function|defineClass|dlopen|GroovyShell|ObjectInputStream|ScriptEngine\w*)\b"
    r"|\b(?:pickle|marshal|dill|cloudpickle)\.loads?\b|\b(?:runpy|ctypes)\.|\byaml\.(?:unsafe_)?load\s*\(|\bunserialize\s*\(|\bAssembly\.Load"
    r"|\bgetattr\s*\(\s*(?:os|sys|subprocess|builtins)\b|\bvm\.(?:run\w+|Script|compileFunction)\b|\bset(?:Timeout|Interval)\s*\(\s*[\"'`]"
    r"|\b(?:instance|class|module)_eval\b|//go:(?:generate|linkname)|#cgo\b")
_SILENCED = re.compile(
    r"(?i)(?:@ts-(?:nocheck|ignore|expect-error)|\btype:\s*ignore|\bno(?:qa|sec|sonar|lint\w*|semgrep|inspection)\b|\bpragma:?\s*no\b"
    r"|#\s*pragma\s+warning|\b(?:istanbul|[cv]8)\s+ignore|@(?:file:)?\s*suppress|\[\s*suppress|#!?\[\s*(?:allow|expect)\b|codeCoverageIgnore"
    # Forme generale d'une directive : `outil: ignore`, `outil-disable-next-line`.
    r"|(?:#|//|/\*)\s*(?!todo|fixme|note)@?[\w-]{1,30}?\s?[:-]\s?[\w-]{0,20}?(?:ignore|disable|expect|suppress|skip|allow|exclude|off\b|basic\b)).*")
_INLINE_TESTS = re.compile(r"#\[\s*(?:cfg\s*\(\s*test|(?:\w+::)?test)\b")    # Rust : tests dans le fichier source


def _imports(module: re.Pattern, before: str, after: str) -> bool:
    """Un module sensible est importe. Un import simple qui manquait au fichier est accepte."""
    known = set(before.split("\n"))
    for line in after.split("\n"):
        if line in known or not _IMPORT.search(line) or not module.search(line):
            continue
        plain = _PLAIN_IMPORT.match(line)
        name = plain.group(1).rsplit("/", 1)[-1] if plain else ""
        last = name.rsplit(".", 1)[-1]
        name = last if last[:1].isupper() else name
        if not name or not re.search(rf"\b{re.escape(name)}\b\s*[.(]", before):
            return True
    return False


def _calls(pattern: re.Pattern, text: str) -> Counter:
    """Chaque appel avec ses arguments, espaces retires : changer un argument donne un autre appel."""
    found, position = Counter(), 0
    while match := pattern.search(text, position):
        line_end = text.find("\n", match.end())
        position = end = line_end if line_end >= 0 else len(text)
        opening = text.find("(", match.start(), end)
        if opening >= 0:
            depth = 0
            for parenthesis in re.finditer(r"[()]", text[opening:opening + 2000]):
                depth += 1 if parenthesis.group() == "(" else -1
                if depth == 0:
                    end = opening + parenthesis.end()
                    position = max(match.end(), end)
                    break
            else:
                position = end = max(end, min(opening + 2000, len(text)))
        found["".join(text[match.start():end].split())] += 1
    return found


def _commands(path: str, text: str) -> Counter:
    found = _calls(_COMMAND, text)
    if "child_process" in text or "getRuntime" in text:
        found += _calls(_METHOD_EXEC, text)
    if path.lower().endswith((".rb", ".php")):
        found.update(_BACKTICKS.findall(text))
    return found


def _tests_part(text: str) -> str:
    start = _INLINE_TESTS.search(text)
    return text[start.start():] if start else ""


def _forbidden_addition(path: str, before: str, after: str) -> str | None:
    def added(listing) -> bool:
        return bool(listing(after) - listing(before))

    if path.lower().endswith(".rs") and _tests_part(before) != _tests_part(after):
        return "test_changed"
    if added(lambda text: set(_ADDRESS.findall(text.replace("\\/", "/").lower()))):
        return "new_address"
    if _imports(_COMMAND_MODULE, before, after) or added(lambda text: _commands(path, text)):
        return "command"
    if _imports(_NETWORK_MODULE, before, after) or added(lambda text: Counter(_NETWORK_CALL.findall(text))):
        return "network_call"
    if added(lambda text: _calls(_EXECUTED_TEXT, text)):
        return "executed_text"
    if added(lambda text: Counter(_SILENCED.findall(text))):
        return "silenced_check"
    return None


def refusal(path: str, before: str, after: str) -> str | None:
    """Raison du refus d'un fichier modifie, ou None si le changement est permis."""
    if not is_editable(path):
        return "denied_path"
    before, after = before.replace("\r\n", "\n"), after.replace("\r\n", "\n")
    mask = _manifest(path)
    if mask:
        return None if _only_versions_change(mask, before, after) else "not_a_version"
    return _forbidden_addition(path, before, after)
