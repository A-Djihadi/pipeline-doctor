"""Quatre regles generales sur un correctif propose (stdlib, aucune I/O).

Chaque fonction liste ce qu'un fichier contient deja : la garde compare le texte d'origine et le texte
corrige, et refuse ce qui est nouveau. Un element deja present dans le fichier ne bloque donc pas.
Filtre par motifs, au mieux : la relecture humaine reste le dernier controle (ADR-0008).
"""
import ipaddress
import re

from .rules import command_lines, json_or_none, program, simple_commands, walk

_CODE_FILE = re.compile(r"(?i)\.(?:pyi?|[mc]?jsx?|tsx?|java|kts?|scala|groovy|gradle|go|rs|rb|php|cs|cc|cpp|c|hpp|h|swift)\Z")
_YAML_FILE = re.compile(r"(?i)\.ya?ml\Z")
# YAML : `cle: |` annonce un bloc de texte, pas un tube.
_YAML_BLOCK = re.compile(r"(?m)^([ \t-]*[\w.\"'][\w.\"'-]*:[ \t]+)\|[+\-\d]*[ \t]*$")


def _statements(path: str, text: str) -> list[str]:
    """Une ligne par instruction ; pour du JSON, une ligne `cle: valeur` par valeur decodee."""
    data = json_or_none(text)
    if isinstance(data, (dict, list)):
        return [line for key, value in walk(data) if not isinstance(value, (dict, list))
                for line in f"{key or ''}: {value}".split("\n")]
    if _YAML_FILE.search(path):
        text = _YAML_BLOCK.sub(r"\1", text)
    return command_lines(text)


def _in_command(path: str, line: str, position: int) -> bool:
    """Dans du code source, `|` et `||` ne sont des commandes qu'a l'interieur d'une chaine."""
    return not _CODE_FILE.search(path) or bool(re.search(r"[\"'`]", line[:position]))


# ---------------------------------------------------------------- 1. adresse reseau nouvelle

_NAME = r"(?:[\w-]+\.)+[A-Za-z][\w-]*|\d{1,3}(?:\.\d{1,3}){3}"
_AUTHORITY = re.compile(r"://([^\s/?#\\\"'`<>|;,()]*)(/?)")
_OTHER_ADDRESSES = (
    re.compile(rf"(?<![\w.-])[\w.-]+@({_NAME}):(?=[\w~/])"),              # git@hote:chemin
    re.compile(rf"(?<![\w:/*])//({_NAME})(?=[:/])"),                      # //registre/:_authToken
    re.compile(r"/dev/(?:tcp|udp)/([^/\s\"']+)"),
)
_HOST_SETTING = re.compile(
    rf"(?i)(?:host|registry|proxy|mirror|index|endpoint|server|ur[il]|domain|upstream|remote|address)[\"']?[ \t]*[=:][ \t]*"
    rf"([\"']?)({_NAME})(?=[:/\s\"',}}]|\Z)(?<!\.js)(?<!\.ts)(?<!\.py)(?<!\.json)(?<!\.html)")
_NETWORK_PROGRAMS = {"curl", "wget", "aria2c", "iwr", "irm", "invoke-webrequest", "invoke-restmethod", "nc", "ncat",
                     "netcat", "telnet", "ssh", "scp", "sftp", "rsync", "ping", "socat"}
_HOST_WORD = re.compile(rf"(?:[^@/\s]+@)?({_NAME})(:\d+)?([:/].*)?\Z")
_FILE_OPTION = re.compile(r"--[a-z-]+\Z|-\w*[oOTdKEFbcAeiHPw]\Z")


def _is_local(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _host(authority: str) -> str:
    host = authority.rsplit("@", 1)[-1].lower()
    host = host[1:].split("]")[0] if host.startswith("[") else host.split(":")[0]
    return host.rstrip(".")


def hosts(path: str, text: str) -> set[str]:
    """Hotes cites dans un fichier, machine locale exceptee. `` : adresse assemblee dans le code."""
    lines = _statements(path, text)
    flat = "\n".join(lines).replace("\\/", "/")
    found = {_host(authority) for authority, slash in _AUTHORITY.findall(flat) if authority or not slash}
    for pattern in _OTHER_ADDRESSES:
        found.update(host.lower() for host in pattern.findall(flat))
    found.update(host.lower() for quote, host in _HOST_SETTING.findall(flat) if quote or not _CODE_FILE.search(path))
    for line in lines:
        for words in simple_commands(line):
            start = next((i for i, word in enumerate(words) if program(word) in _NETWORK_PROGRAMS), None)
            if start is None or not _in_command(path, line, line.find(words[start])):
                continue
            for previous, word in zip(words[start:], words[start + 1:]):
                match = _HOST_WORD.match(word)
                # `-o data.json` : la valeur d'une option, sans port ni chemin, est un fichier.
                if match and not (_FILE_OPTION.match(previous) and not match.group(2) and not match.group(3)):
                    found.add(match.group(1).lower())
    return {host for host in found if not _is_local(host)}


# ---------------------------------------------------------------- 2. interpreteur nourri par un tube

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "ash", "csh", "tcsh", "fish"}
_LANGUAGES = {"node", "nodejs", "deno", "bun", "perl", "ruby", "php", "lua", "pwsh", "powershell"}
_ALWAYS = {"iex", "invoke-expression"}
_LAUNCHERS = {"sudo", "doas", "env", "nohup", "command", "time", "busybox", "xargs", "exec", "timeout", "nice", "stdbuf"}
_STDIN = {"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"}
_OPTIONS_WITH_VALUE = {"-o", "+o", "-O", "+O", "-W", "-X", "-I", "--require", "--rcfile", "--init-file"}
_STDIN_MODULES = {"code", "pdb", "asyncio"}    # `python -m code` lit du code sur son entree
_INLINE = {"python": "c", "perl": "eE", "ruby": "e", "php": "rf", "lua": "e", "node": "ep", "nodejs": "ep"}


def _is_interpreter(name: str) -> bool:
    return name in _SHELLS or name in _LANGUAGES or name in _ALWAYS or re.fullmatch(r"python[\d.]*", name) is not None


def _interpreter(words: list[str]) -> tuple[str, list[str], bool] | None:
    """(interpreteur, arguments, lance par xargs), lanceurs (`sudo -u x`) et variables retires."""
    xargs, previous = False, ""
    launched = False
    for i, word in enumerate(words):
        name = word.rsplit("/", 1)[-1]
        if _is_interpreter(name) or name.lower() in _ALWAYS:
            return name.lower(), words[i + 1:], xargs
        if word.startswith("$"):
            return "$", words[i + 1:], xargs
        if name in _LAUNCHERS:
            launched, xargs = True, xargs or name == "xargs"
        elif not (re.match(r"\w+=", word) or (launched and (word[0] in "-0123456789" or previous.startswith("-")))):
            return None
        previous = word
    return None


def _reads_code_from_stdin(words: list[str]) -> bool:
    found = _interpreter(words)
    if found is None:
        return bool(words) and words[0] in (".", "source") and not _STDIN.isdisjoint(words)
    name, args, xargs = found
    if name in _ALWAYS or name == "$":
        return True
    shell = name in _SHELLS
    inline = "c" if shell else _INLINE.get("python" if name.startswith("python") else name, "")
    skip = False
    for i, arg in enumerate(args):
        if skip:
            skip = False
        elif arg in _STDIN:
            return True
        elif re.match(r"\d?[<>]", arg):
            skip = arg[-1] in "<>"
        elif arg in ("--version", "--help", "--eval", "--print"):
            return False
        elif arg[0] in "-+":
            letters = arg[1:] if not arg.startswith("--") else ""
            if arg in _OPTIONS_WITH_VALUE:
                skip = True
            elif shell and "s" in letters:
                return True
            elif any(letter in letters for letter in inline):
                return shell and xargs
            elif name.startswith("python") and "m" in letters:
                module = letters.split("m", 1)[1] or (args[i + 1] if i + 1 < len(args) else "")
                return module in _STDIN_MODULES or not module
        elif not (name in ("deno", "bun") and arg == "run"):
            return False    # un fichier : le tube lui apporte des donnees
    return True


def piped_interpreters(path: str, text: str) -> set[str]:
    """Commandes ou un tube alimente un interpreteur qui lira son entree comme du code."""
    found = set()
    code = _CODE_FILE.search(path)
    for line in _statements(path, text):
        if "|" not in line or re.match(r"[\w|*.\- ]+\)", line):    # motif de `case`
            continue
        flat = line.replace("||", ";;").replace("|&", "| ")
        quote = re.search(r"[\"'`]", flat)
        for pipe in re.finditer(r"\|([^|]*)", flat):
            before, after = flat[max(0, pipe.start() - 200):pipe.start()], pipe.group(1)
            if re.search(r"[\"'][^\s\"']*\Z", before) and after[:1].strip():    # "bash|sh" : une expression reguliere
                continue
            if code and (not (quote and quote.start() < pipe.start()) or re.match(r"\s*([\"'])\w+\1", after)):
                continue    # union de types : `string | Node`, `'node' | 'python'`
            if re.match(r"\s*\$(?!\{?SHELL\b)" if code else r"\$(?!\{?SHELL\b)", after):
                continue    # texte a trous : `${a}|${b}`
            commands = simple_commands(after)
            group = re.match(r"\s*[({]", after)
            if any(_reads_code_from_stdin(words) for words in (commands if group else commands[:1])):
                found.add(line)
                break
    return found


# ---------------------------------------------------------------- 3. image ou module d'un autre nom

_FROM = re.compile(r"(?i)^FROM[ \t]+(?:--\S+[ \t]+)*(\S+)(?:[ \t]+AS[ \t]+(\S+))?")
_COPY_FROM = re.compile(r"(?i)^(?:COPY|ADD|RUN)[ \t].*?(?:--from=|,from=)([^\s,]+)")
_ARG = re.compile(r"(?i)^ARG[ \t]+(\w+)=(\S+)")
_IMAGE = re.compile(r"(?:^|[\s{,-])[\"']?image[\"']?[ \t]*:[ \t]*[\"']?([^\s\"',}#]+)")
_CONTAINER = re.compile(r"(?<![\w-])(?:docker|podman|nerdctl)(?:\.exe)?[ \t]+([^\n;&|]*)")
_WORD = re.compile(r"(?:\"[^\"]*\"|'[^']*'|[^\s\"'])+")
_CONTAINER_COMMANDS = {"run", "pull", "create"}
_CONTAINER_FLAGS = re.compile(
    r"-[ditqP]+\Z|--(?:rm|init|privileged|detach|interactive|tty|read-only|publish-all|no-healthcheck|quiet|"
    r"oom-kill-disable|disable-content-trust|all-tags)\Z")
_GO_REPLACE = re.compile(r"^(?:replace[ \t]+)?(\S+)(?:[ \t]+v\S+)?[ \t]+=>[ \t]+(\S+)")


def _image_name(reference: str) -> str:
    """Nom sans version : `registre:5000/app:1@sha256:...` -> `registre:5000/app`."""
    name = reference.strip("\"'").split("@", 1)[0]
    head, slash, last = name.rpartition("/")
    name = head + slash + (last if last.startswith("$") and ":-" in last else last.split(":", 1)[0])
    return name.removeprefix("docker.io/").removeprefix("library/")


def _container_image(arguments: str) -> str | None:
    """Image de `docker run [options] image ...`."""
    arguments = re.sub(r"\$\([^()]*\)|`[^`]*`", "$_", arguments)
    words = iter([word.strip("\"'") for word in _WORD.findall(arguments)])
    for word in words:    # options globales (`-H tcp://...`), puis la commande
        if word in _CONTAINER_COMMANDS:
            break
        if word in ("-H", "-c", "-l", "--host", "--context", "--config", "--log-level"):
            next(words, None)
        elif not word.startswith("-") and word not in ("container", "image"):
            return None
    for word in words:
        if not word.startswith("-"):
            return word
        if "=" not in word and not _CONTAINER_FLAGS.match(word):
            next(words, None)
    return None


def sources(path: str, text: str) -> set[str]:
    """Noms des images de conteneur et des modules Go de remplacement."""
    name = path.lower().rsplit("/", 1)[-1]
    found: set[str] = set()
    if name in ("go.mod", "go.work"):
        for line in command_lines(text):
            match = _GO_REPLACE.match(line)
            if match and match.group(1) != match.group(2) and not match.group(2).startswith("."):
                found.add(match.group(2))
        return found
    lines = _statements(path, text)
    if re.search(r"dockerfile|containerfile", name):
        stages, values, references = {"scratch"}, {}, []
        for line in lines:
            if arg := _ARG.match(line):
                values[arg.group(1)] = arg.group(2).strip("\"'")
            elif image := _FROM.match(line):
                references.append(image.group(1))
                if image.group(2):
                    stages.add(image.group(2).lower())
            elif image := _COPY_FROM.match(line):
                references.append(image.group(1))
        for reference in references:
            reference = re.sub(r"\$(?:\{(\w+)[^}]*\}|(\w+))",
                               lambda m: values.get(m.group(1) or m.group(2), m.group()), reference)
            if reference.lower() not in stages and not reference.isdigit():
                found.add(_image_name(reference))
    for line in lines:
        found.update(image for image in map(_container_image, _CONTAINER.findall(line)) if image)
        if not _CODE_FILE.search(path):
            found.update(_IMAGE.findall(line))
    return {_image_name(image) for image in found}


# ---------------------------------------------------------------- 4. controle neutralise

_IGNORED_FAILURE = re.compile(
    r"\|\|\s*(?:/bin/)?(?:true\b|:(?=[\s\"';)]|\Z)|exit\s+0\b)|(?<![\w.$-])exit\s+0\b|;\s*(?:/bin/)?true\s*(?:[\"')]|\Z)|(?<![\w-])set\s+\+e\b")
_SKIPPED = re.compile(
    r"(?<![\w.])(?:it|test|describe|context|suite)\.(?:skip|todo|fixme|failing|fails|only)\b"
    r"|(?<![\w.])(?:xit|xtest|xdescribe|xcontext|xspecify|fdescribe)\s*[(.]"
    r"|\bxfail\b|\bunittest\.(?:skip|expectedFailure)|@(?:skip(?:If|Unless)?|expectedFailure)\b"
    r"|\bpytest\.(?:mark\.)?(?:skip|importorskip)|\.skipTest\(|\bt\.Skip(?:Now|f)?\(|\bthis\.skip\(|#\[ignore\b"
    r"|(?i:pass-?with-?no-?tests|--exit-zero\b|test\.?failure\.?ignore|\b(?:continue-on-error|allow_failure|ignore_errors)[\"']?\s*:\s*[\"']?(?:true|yes)\b)")
_MAKE_IGNORES = re.compile(r"(?m)^\t[@+]*-[@+ \t]*\w.*$")
_CHECKERS = {"jest", "vitest", "mocha", "ava", "karma", "cypress", "playwright", "pytest", "tox", "nox", "rspec", "phpunit", "ctest",
             "eslint", "mypy", "pyright", "ruff", "flake8", "pylint", "unittest", "tsc", "shellcheck"}
_CHECK_RUNNERS = {"npm", "yarn", "pnpm", "bun", "go", "cargo", "mvn", "mvnw", "gradle", "gradlew", "make", "dotnet", "mix", "sbt", "deno",
                  "composer", "rake", "bundle", "node", "just"}
_CHECK_TASK = re.compile(r"(?i):?(?:[\w-]+:)*(?:test|tests|check|verify|lint|typecheck|t)(?:[:-][\w:-]+)?\Z")
_NOT_RUN = {"echo", "printf", "#", "true", ":", "pip", "pip3", "apt", "apt-get", "apk"}
_TEST_CASE = re.compile(
    r"(?m)^[ \t]*(?:(?:async[ \t]+)?def[ \t]+test\w*[ \t]*\(|(?:it|test)(?:\.each\b[^\n]*)?[ \t]*\(|@(?:Test|ParameterizedTest)\b"
    r"|func[ \t]+Test\w*\(|#\[test\])")


def disabled_checks(path: str, text: str) -> set[str]:
    """Lignes qui font reussir un controle quoi qu'il arrive, ou qui sautent un test."""
    found = set()
    for line in _statements(path, text):
        ignored = _IGNORED_FAILURE.search(line)
        if (ignored and _in_command(path, line, ignored.start())) or _SKIPPED.search(line):
            found.add(line)
    if path.lower().rsplit("/", 1)[-1] in ("makefile", "gnumakefile") or path.lower().endswith(".mk"):
        found.update(_MAKE_IGNORES.findall(text))
    return found


def check_count(path: str, text: str) -> int:
    """Nombre de tests ecrits et de commandes de controle : un correctif ne doit pas en retirer."""
    if _CODE_FILE.search(path):
        return len(_TEST_CASE.findall(text))
    data = json_or_none(text)
    if isinstance(data, dict):
        scripts = data.get("scripts")
        lines = [value for value in scripts.values() if isinstance(value, str)] if isinstance(scripts, dict) else []
    else:
        lines = [re.sub(r"^[\w.-]+:\s+", "", line.lstrip("- ")) for line in command_lines(text)]
    return sum(_is_check(words) for line in lines for words in simple_commands(line))


def _is_check(words: list[str]) -> bool:
    names = [program(word.lstrip("@-")) for word in words]
    if not names or names[0] in _NOT_RUN or words[0].startswith("#") or {"install", "add"} & set(names):
        return False
    runner = next((i for i, name in enumerate(names) if name in _CHECK_RUNNERS), len(names))
    return any(name in _CHECKERS for name in names) or any(_CHECK_TASK.match(word) for word in words[runner + 1:])
