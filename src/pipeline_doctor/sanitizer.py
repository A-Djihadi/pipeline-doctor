"""Nettoyage des logs avant envoi a un modele (surtout cloud).

Deux objectifs : masquer les secrets, et tronquer les logs trop longs
en gardant les parties utiles (debut + fin, ou la fin est la ou ca casse).
"""
import re

# ---------------------------------------------------------------- jetons
# Formats de jetons reconnaissables a leur seul prefixe.
#
# Table adaptee des regles de gitleaks 8.30.1 (licence MIT, Copyright (c) 2019 Zachary Rice) :
# https://github.com/gitleaks/gitleaks/blob/v8.30.1/config/gitleaks.toml
# https://github.com/gitleaks/gitleaks/blob/v8.30.1/LICENSE
#
# Differences voulues : ni entropie ni delimiteur final exige, et les longueurs exactes deviennent des
# minimums quand le prefixe suffit (un jeton colle a du texte est masque en entier). Les formats que
# gitleaks ne reconnait qu'a cote d'un nom de service n'y sont pas. Des services absents de gitleaks sont
# ajoutes a la fin.
_AN = "[A-Za-z0-9]"
_ID = "[A-Za-z0-9_-]"
_HEX = "[A-Fa-f0-9]"
_B64 = "[A-Za-z0-9+/]"
_END = r"(?![A-Za-z0-9_])"    # prefixe peu parlant : longueur exacte exigee

# Ce qui peut preceder le prefixe.
ANYWHERE, WORD, STRICT = "anywhere", "word", "strict"

# (etiquette, position, prefixes, suite)
FORMATS = (
    ("github_token", ANYWHERE, ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"), _AN + "{20,}"),
    ("github_token", ANYWHERE, ("github_pat_",), "[A-Za-z0-9_]{20,}"),
    ("gitlab_token", ANYWHERE,
     ("glpat-", "glcbt-", "gldt-", "glffct-", "glft-", "glimt-", "glagent-", "gloas-", "glptt-", "glrt-", "glsoat-"),
     _ID + r"{20,}(?:\." + _ID + "+)*"),
    ("gitlab_token", ANYWHERE, ("GR1348941",), _ID + "{20,}"),
    ("gitlab_session", ANYWHERE, ("_gitlab_session=",), _AN + "{32,}"),
    ("npm_token", ANYWHERE, ("npm_",), _AN + "{30,}"),
    ("slack_token", ANYWHERE, ("xoxa-", "xoxb-", "xoxe-", "xoxo-", "xoxp-", "xoxr-", "xoxs-"), "[A-Za-z0-9-]{10,}"),
    ("slack_token", ANYWHERE, ("xapp-",), "[0-9]-[A-Za-z0-9-]{5,}"),
    ("aws_access_key", ANYWHERE, ("AKIA", "ASIA", "ABIA", "ACCA"), "[0-9A-Z]{16}(?![0-9A-Z])"),
    ("aws_access_key", WORD, ("A3T",), "[0-9A-Z]{17}(?![0-9A-Z])"),
    ("aws_bedrock_key", WORD, ("ABSK",), _B64 + "{109,}={0,2}"),
    ("aws_bedrock_key", ANYWHERE, ("bedrock-api-key-",), _B64 + "{20,}={0,2}"),
    ("stripe_key", WORD, ("sk_live_", "sk_test_", "sk_prod_", "rk_live_", "rk_test_", "rk_prod_"), _AN + "{10,}"),
    ("stripe_key", WORD, ("whsec_",), _AN + "{16,}"),
    ("api_key", WORD, ("sk-",), f"(?:(?:ant|proj|svcacct|admin|or|lf)-{_ID}{{20,}}|{_AN}{{32,}})"),
    ("google_key", WORD, ("AIza",), _ID + "{30,}"),
    # Jeton chiffre (JWE, cinq parties, la deuxieme parfois vide : RFC 7516, section 7.1), puis jeton signe.
    ("jwt", STRICT, ("eyJ",), rf"{_ID}{{8,}}\.(?:{_ID}*\.{_ID}{{12,}}\.{_ID}+\.{_ID}{{16,}}|eyJ{_ID}{{8,}}\.{_ID}*)"),
    ("grafana_token", WORD, ("eyJrIjoi",), _AN + "{70,}={0,3}"),
    ("grafana_token", WORD, ("glc_",), _B64 + "{32,}={0,3}"),
    ("grafana_token", WORD, ("glsa_",), f"{_AN}{{32}}_{_HEX}{{8}}"),
    ("1password_key", WORD, ("A3-",), "[A-Z0-9]{6}(?:-[A-Z0-9]{5,11}){4,5}"),
    ("1password_key", ANYWHERE, ("ops_eyJ",), _B64 + "{100,}={0,3}"),
    ("adobe_key", WORD, ("p8e-",), _AN + "{32,}"),
    ("age_key", ANYWHERE, ("AGE-SECRET-KEY-1",), "[A-Z0-9]{58,}"),
    ("alibaba_key", WORD, ("LTAI",), _AN + "{20}" + _END),
    ("artifactory_token", WORD, ("AKCp",), _AN + "{69}" + _END),
    ("artifactory_token", WORD, ("cmVmd",), _AN + "{59}" + _END),
    ("atlassian_token", WORD, ("ATATT3",), "[A-Za-z0-9_=-]{100,}"),
    ("authress_key", WORD, ("sc_", "ext_", "scauth_", "authress_"),
     rf"{_AN}{{5,30}}\.{_AN}{{4,6}}\.acc[_-][A-Za-z0-9-]{{10,32}}\.[A-Za-z0-9+/_=-]{{30,}}"),
    # Le debut de ces trois formats n'a pas de prefixe : il reste visible, le secret suit.
    ("azure_secret", ANYWHERE, ("Q~",), r"(?<=[A-Za-z0-9_~.]{3}[0-9]Q~)[A-Za-z0-9_~.-]{31,}"),
    ("terraform_token", ANYWHERE, (".atlasv1.",), rf"(?<={_AN}{{14}}\.atlasv1\.)[A-Za-z0-9_=-]{{60,}}"),
    ("maxmind_key", ANYWHERE, ("_",), rf"(?<={_AN}{{6}}_){_AN}{{29}}_mmk"),
    ("clickhouse_key", WORD, ("4b1d",), _AN + "{38}" + _END),
    ("clojars_token", ANYWHERE, ("CLOJARS_",), _AN + "{60,}"),
    ("cloudflare_key", WORD, ("v1.0-",), "[a-f0-9]{24}-[a-f0-9]{146,}"),
    ("databricks_token", WORD, ("dapi",), "[a-f0-9]{32}(?:-[0-9])?" + _END),
    ("digitalocean_token", WORD, ("doo_v1_", "dop_v1_", "dor_v1_"), _AN + "{64,}"),
    # https://docs.doppler.com/reference/auth-token-formats
    ("doppler_token", ANYWHERE, ("dp.pt.", "dp.ct.", "dp.sa.", "dp.said.", "dp.scim.", "dp.audit."), _AN + "{40,}"),
    ("doppler_token", ANYWHERE, ("dp.st.",), rf"(?:[a-z0-9_-]{{2,35}}\.)?{_AN}{{40,}}"),
    ("duffel_token", ANYWHERE, ("duffel_test_", "duffel_live_"), "[A-Za-z0-9_=-]{43,}"),
    ("dynatrace_token", ANYWHERE, ("dt0c01.",), rf"{_AN}{{24}}\.{_AN}{{64,}}"),
    ("easypost_token", WORD, ("EZAK", "EZTK"), _AN + "{54}" + _END),
    ("facebook_token", WORD, ("EAAM", "EAAC"), _AN + "{100,}"),
    ("flutterwave_key", ANYWHERE, ("FLWSECK_TEST-", "FLWPUBK_TEST-"), _AN + "{12,}(?:-X)?"),
    ("flyio_token", WORD, ("fo1_",), _ID + "{43,}"),
    ("flyio_token", WORD, ("fm1a_", "fm1r_", "fm2_"), _B64 + "{100,}={0,3}"),
    ("frameio_token", ANYWHERE, ("fio-u-",), "[A-Za-z0-9_=-]{64,}"),
    ("harness_key", ANYWHERE, ("pat.", "sat."), rf"{_ID}{{22}}\.{_AN}{{24}}\.{_AN}{{20,}}"),
    ("heroku_key", WORD, ("HRKU-AA",), _ID + "{58,}"),
    ("huggingface_token", WORD, ("hf_", "api_org_"), _AN + "{34,}"),
    ("infracost_token", WORD, ("ico-",), _AN + "{32}" + _END),
    ("intra42_secret", WORD, ("s-s4t2ud-", "s-s4t2af-"), _HEX + "{64,}"),
    ("linear_key", ANYWHERE, ("lin_api_",), _AN + "{40,}"),
    ("notion_token", WORD, ("ntn_",), _AN + "{46,}"),
    ("octopus_key", WORD, ("API-",), "[A-Z0-9]{26}" + _END),
    ("openshift_token", WORD, ("sha256~",), _ID + "{43,}"),
    ("perplexity_key", WORD, ("pplx-",), _AN + "{48,}"),
    ("planetscale_token", WORD, ("pscale_tkn_", "pscale_oauth_", "pscale_pw_"), "[A-Za-z0-9_=.-]{32,}"),
    ("postman_token", WORD, ("PMAK-",), f"{_HEX}{{24}}-{_HEX}{{34,}}"),
    ("prefect_token", WORD, ("pnu_",), _AN + "{36,}"),
    ("pulumi_token", WORD, ("pul-",), "[a-f0-9]{40,}"),
    ("pypi_token", ANYWHERE, ("pypi-AgE",), _ID + "{50,}"),
    ("readme_token", WORD, ("rdme_",), _AN + "{70,}"),
    ("rubygems_token", WORD, ("rubygems_",), _HEX + "{48,}"),
    ("scalingo_token", WORD, ("tk-us-",), _ID + "{48,}"),
    ("sendgrid_token", WORD, ("SG.",), "[A-Za-z0-9_=.-]{66,}"),
    ("sendinblue_token", WORD, ("xkeysib-",), "[a-f0-9]{64}-[A-Za-z0-9]{16,}"),
    ("sentry_token", WORD, ("sntrys_eyJ",), "[A-Za-z0-9+/=_]{60,}"),
    ("sentry_token", WORD, ("sntryu_",), _HEX + "{64,}"),
    ("settlemint_token", WORD, ("sm_aat_", "sm_pat_", "sm_sat_"), _AN + "{16,}"),
    ("shippo_token", WORD, ("shippo_live_", "shippo_test_"), _HEX + "{40,}"),
    ("shopify_token", ANYWHERE, ("shpat_", "shpca_", "shppa_", "shpss_"), _HEX + "{32,}"),
    ("sourcegraph_token", WORD, ("sgp_",), f"(?:(?:{_HEX}{{16}}|local)_)?{_HEX}{{40,}}"),
    ("square_token", WORD, ("EAAA", "sq0atp-"), _ID + "{22,}"),
    ("twilio_key", ANYWHERE, ("SK",), _HEX + "{32,}"),
    ("vault_token", WORD, ("hvb.", "hvs."), _ID + "{90,}"),
    # Au moins un chiffre : `s.` suivi d'un long nom est courant dans du JavaScript compile.
    ("vault_token", WORD, ("s.",), rf"(?=[A-Za-z]{{0,23}}[0-9]){_AN}{{24}}(?![A-Za-z0-9_.(-])"),
    # Services absents de gitleaks 8.30.1. Un lien indique ce que le service documente. Sans lien, nous n'avons
    # pas trouve de format publie : la longueur est un minimum, a revoir si le service la change.
    ("docker_token", ANYWHERE, ("dckr_pat_", "dckr_oat_"), _ID + "{20,}"),
    ("sonarqube_token", WORD, ("squ_", "sqp_", "sqa_"), _HEX + "{40,}"),
    ("google_token", WORD, ("ya29.",), _ID + "{30,}"),
    ("google_secret", ANYWHERE, ("GOCSPX-",), _ID + "{20,}"),
    # `lsv2_tr_` : https://docs.langchain.com/langsmith/create-account-api-key
    ("langsmith_key", ANYWHERE, ("lsv2_pt_", "lsv2_sk_", "lsv2_tr_"), f"{_HEX}{{32}}_{_HEX}{{10,}}"),
    ("groq_key", WORD, ("gsk_",), _AN + "{40,}"),
    ("xai_key", WORD, ("xai-",), _AN + "{60,}"),
    ("nvidia_key", WORD, ("nvapi-",), _ID + "{40,}"),
    # 40 caracteres en tout : https://replicate.com/docs/topics/security/api-tokens
    ("replicate_token", WORD, ("r8_",), _AN + "{37,}"),
    ("supabase_token", WORD, ("sbp_",), _HEX + "{40,}"),
    # Prefixe : https://supabase.com/docs/guides/getting-started/api-keys
    ("supabase_key", WORD, ("sb_secret_",), rf"(?={_ID}{{0,40}}[0-9]){_ID}{{20,}}"),
    # Prefixes : https://tailscale.com/docs/reference/key-prefixes
    ("tailscale_key", ANYWHERE, ("tskey-",), rf"(?:api|auth|client|scim|webhook)-{_AN}+-{_AN}{{16,}}"),
    ("bitbucket_token", WORD, ("ATBB",), _AN + "{32,}"),
    ("figma_token", WORD, ("figd_",), _ID + "{36,}"),
    ("hubspot_token", WORD, ("pat-",), rf"[a-z]{{2,4}}[0-9]-{_HEX}{{8}}(?:-{_HEX}{{4}}){{3}}-{_HEX}{{12}}"),
    ("posthog_key", WORD, ("phx_",), _AN + "{40,}"),
    ("nuget_key", WORD, ("oy2",), "[a-z0-9]{43}" + _END),
)


def _position(kind: str, prefix: str) -> str:
    """Controle de ce qui precede `prefix`, place apres lui : la recherche saute ainsi directement d'un
    prefixe au suivant. Un echappement ecrit en toutes lettres (`\\\\n`, `%20`) vaut un debut de mot."""
    if kind == ANYWHERE:
        return ""
    before = r"\w" if kind == WORD else r"\w.-"
    p = re.escape(prefix)
    return (rf"(?:(?<![{before}]{p})|(?<=\\[nrt]{p})|(?<=%[0-9A-Fa-f]{{2}}{p})"
            rf"|(?<=\\u[0-9A-Fa-f]{{4}}{p}))")


def _compile() -> tuple[re.Pattern, tuple[str, ...]]:
    """Une seule regex, en arbre de prefixes : essayer chaque format a chaque caractere serait lent.

    Chaque branche finit par un groupe vide, dont le numero (`lastindex`) donne l'etiquette.
    """
    tree: dict = {}
    for name, kind, prefixes, body in FORMATS:
        for prefix in prefixes:
            node = tree
            for char in prefix:
                node = node.setdefault(char, {})
            node.setdefault("", []).append((name, _position(kind, prefix) + body))
    names = [""]

    def render(node: dict) -> str:
        branches = [re.escape(char) + render(child) for char, child in node.items() if char]
        for name, body in node.get("", ()):    # apres les prefixes plus longs
            names.append(name)
            branches.append(body + "()")
        return branches[0] if len(branches) == 1 else f"(?:{'|'.join(branches)})"

    return re.compile(render(tree)), tuple(names)


TOKEN, _NAMES = _compile()


def token_name(match: re.Match) -> str:
    return _NAMES[match.lastindex]


# ---------------------------------------------------------------- noms evocateurs
# password, passwd, passphrase, secret, token, api_key. La premiere lettre est a part : la
# recherche saute les caracteres qui ne peuvent rien commencer.
# `tokenizer=...` et `max_tokens: 4096` ne designent pas un jeton.
_NOT_A_TOKEN = r"(?!iz|s[A-Za-z0-9_-]{0,20}\\*[\"']?\s*[=:]\s*\d{1,7}(?![^\s,;)}\]]))"
_KEYWORD = (r"[pPsStTaA](?i:(?<=p)ass(?:word|wd|phrase)|(?<=s)ecret"
            rf"|(?<=t)oken{_NOT_A_TOKEN}|(?<=a)pi[_-]?key)")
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


_SCHEME = r"(?:[a-z][\w-]{0,20}(?:[ \t]|%20)++)"       # `Authorization: <schema> <valeur>`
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

_LIST_NAME = rf"(?:{_KEYWORD}{_NAME_END}|(?<=[_.\"'-]){_SHORT})(?:\\*[\"'])?"
_LIST_ITEMS = {
    "json_items": re.compile(
        r"(?P<quote>\\*[\"'])(?P<secret>(?:(?!(?P=quote))(?:\\.|[^\\\n]))+)(?P=quote)"
        rf"|{_TIMESTAMP}(?<![^\s,])(?!(?:\d{{1,7}}|true|false|null)(?![^\s,]))(?P<bare>[^\s,\"'\\]+)"),
    "yaml_items": re.compile(rf"(?m)^{_TIMESTAMP}[ \t]*-[ \t]+(?P<secret>[^\r\n]+)"),
}
_ORDINARY_KEYS = "".join(rf"(?<!{name}_KEY)" for name in (
    "CACHE", "RESTORE", "PRIMARY", "FOREIGN", "UNIQUE", "PUBLIC", "SORT", "PARTITION"))
# Une variable, un chemin ou une expression (`process.env.X`), pas la valeur elle-meme.
_REFERENCE = (r"(?:\$|\.[a-z][\w-]*/|\[REDACTED:|https?://|(?:~|\.{1,2})?/[a-z][\w.-]*/|<|"
              r"(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*(?![\w+/=.-]))")

# (nom, mots, regex) -> remplace par [REDACTED:nom], ou seulement le groupe `secret` s'il existe.
# `mots` : la regex est ignoree si le texte n'en contient aucun (gain de temps seulement).
# Le log est une entree non fiable : chaque regex doit rester lineaire. On evite donc les
# parties libres qui se recouvrent (`x*mot x*`) et les recherches jusqu'a la fin du texte.
SECRET_PATTERNS = [
    ("bearer", ("bearer",), re.compile(r"(?i)bearer(?:\s|%20)+[A-Za-z0-9._~+/=-]{16,}")),
    ("slack_webhook", (), re.compile(
        rf"(?i)hooks\.slack\.com{_SLASH}(?:services|workflows|triggers){_SLASH}"
        rf"(?P<secret>[a-z0-9_-]+(?:{_SLASH}[a-z0-9_-]+)*)")),
    ("basic_auth", ("authorization",), re.compile(
        r"(?i)authorization(?:\\*[\"'])?\s*[=:]\s*(?:\\*[\"'])?basic(?:\s|%20)+"
        r"(?!(?:auth|authentication|authorization|credentials?|realm|header|scheme|required|missing)\b)"
        r"(?P<secret>[A-Za-z0-9+/_-]{4,}=*)")),
    # Autre schema : toute la valeur de l'en-tete, si elle contient un chiffre ou un mot de 16 lettres.
    ("authorization", ("authorization",), re.compile(
        rf"(?i)authorization(?:\\*[\"'])?[ \t]*[=:](?![ \t]*+(?:\\*[\"'])?{_SCHEME}?(?:\[REDACTED:|\$))"
        rf"[ \t]*+(?:\\*[\"'])?{_SCHEME}?"
        r"(?=[^\"'\r\n]{0,100}?(?:\d|=\\*\"|[^\s\"'`$(){}<>,]{16}))"
        r"(?P<secret>(?:=\\*\"[^\"\\\n]*\\*\"|[^\"'\\\r\n`])+)")),
    ("url_credentials", (), re.compile(r"(?<=://)[^/\s:@]*:[^/\s@]*(?=@)")),
    # Jeton seul devant `@`. Un nom court (`git@`, une organisation Azure) n'est pas un secret.
    ("url_credentials", (), re.compile(r"(?<=://)[^/\s:@?#\[\]\"'<>]{20,}(?=@)")),
    # Azure : AccountKey=...;  npm : _auth=...  Docker : "auth": "<base64>"
    ("secret", ("accountkey", "sharedaccesskey"), re.compile(
        r"(?i)(?:account|sharedaccess)key\s*=\s*(?!\[REDACTED:)(?P<secret>[^\s;\"'&]+)")),
    ("secret", ("_auth",), re.compile(
        rf"(?<![A-Za-z0-9])_auth[ \t]*=[ \t]*(?!{_FLAG}|{_PLACEHOLDER}|\[REDACTED:){_VALUE}")),
    ("secret", ("auth",), re.compile(
        r"[\"']auth\\*[\"']\s*:\s*\\*[\"'](?P<secret>[A-Za-z0-9+/]{12,}={0,2})(?=\\*[\"'])")),
    # NOM_KEY=... en majuscules, sauf les cles qui ne sont pas des secrets.
    ("secret", ("_key",), re.compile(
        rf"_KEY(?<=[A-Z0-9]_KEY){_ORDINARY_KEYS}(?:\\*[\"'])?[ \t]*[=:][ \t]*(?!\\*[\"']?{_REFERENCE})"
        rf"(?=\\*[\"']?[^\s\"'\\]{{8}}){_VALUE}")),
    # Listes : "password": ["..."], ou une ligne `- ...` par valeur.
    ("secret", (*_WORDS, *_SHORT_WORDS), re.compile(
        rf"(?i){_LIST_NAME}\s*:(?:\s*\[(?P<json_items>[^\[\]{{}}]{{1,2000}})\]"
        rf"|[ \t]*(?P<yaml_items>(?:\r?\n{_TIMESTAMP}[ \t]*-[ \t]+(?![\w.-]+:\s)[^\r\n]+)+))")),
    # cle=valeur avec un nom evocateur : password=..., api_key: ..., secret=...
    # Le debut du nom est inutile (il est conserve) ; la fin s'arrete au mot-cle suivant.
    ("secret", _WORDS, re.compile(
        rf"{_KEYWORD}{_NAME_END}"
        r"\s*[=:]\s*(?!-\s)(?P<secret>\"[^\"]+\"|'[^']+'|\S+)")),
    # JSON ou dict : "password": "...", y compris echappe (\"password\": \"...\").
    ("secret", _WORDS, re.compile(
        rf"(?i){_KEYWORD}{_NAME_END}\\*[\"']\s*[=:]\s*(?P<quote>\\*[\"'])"
        rf"(?!\[REDACTED:|{_VERSION}(?: \|\| {_VERSION})*(?P=quote))"
        r"(?P<secret>(?:(?!(?P=quote))(?:\\.|[^\\\n]))+)")),
    # Option de ligne de commande : --password ..., --api-key ...
    ("secret", (*_WORDS, *_SHORT_WORDS), re.compile(
        rf"(?i)-{_position(STRICT, '-')}-?(?!-|no-)[a-z0-9_.-]{{0,64}}(?:{_KEYWORD}|(?<=[-_]){_SHORT}){_OPTION_SEP}"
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

_KEY_LINE = re.compile(r"-----(?:(BEGIN)|END) [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
# Lignes d'une cle dont la fin manque : base64 seul sur sa ligne, ou en-tete `Proc-Type: ...`.
_KEY_BODY = re.compile(
    rf"(?:(?:(?:\r?\n|\\+[rn]){_TIMESTAMP}[ \t]*)+(?:[A-Za-z0-9+/]+={{0,2}}(?=[ \t]*(?:[\r\n\\\"']|\Z))|[A-Z][A-Za-z-]+: [^\r\n\\]*)"
    r"|[ \t]+[A-Za-z0-9+/]{16,}={0,2})+")

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _private_keys(text: str) -> list[tuple[int, int]]:
    """Positions des cles privees. Sans ligne de fin, la cle s'arrete avec ses lignes de base64."""
    spans, begin = [], None

    def close_unfinished():
        body = _KEY_BODY.match(text, begin.end()) if begin else None
        if body:
            spans.append((begin.start(), body.end()))

    for line in _KEY_LINE.finditer(text):
        if line.group(1):
            close_unfinished()
            begin = line
        elif begin:
            spans.append((begin.start(), line.end()))
            begin = None
    close_unfinished()
    return spans


def _useful_patterns(text: str) -> list[tuple[str, re.Pattern]]:
    lowered = text.lower()
    return [(name, pattern) for name, words, pattern in SECRET_PATTERNS
            if not words or any(word in lowered for word in words)]


def _secret_spans(pattern: re.Pattern, match: re.Match) -> list[tuple[int, int]]:
    """Positions a masquer : le groupe `secret`, chaque valeur d'une liste, ou tout le texte trouve."""
    if "secret" in pattern.groupindex:
        return [match.span("secret")]
    for group, item in _LIST_ITEMS.items():
        if group in pattern.groupindex and match.group(group):
            start = match.start(group)
            return [(start + m.start(name), start + m.end(name)) for m in item.finditer(match.group(group))
                    for name in ("secret", "bare") if name in item.groupindex and m.group(name)
                    and not m.group(name).startswith("[REDACTED:")]
    return [match.span()]


def _mask(text: str, spans: list[tuple[int, int]], label: str) -> str:
    parts, pos = [], 0
    for start, end in spans:
        parts += [text[pos:start], label]
        pos = end
    return "".join(parts) + text[pos:]


def find_secrets(text: str) -> list[str]:
    """Les valeurs que `redact` masquerait, chaque motif etant applique au texte d'origine."""
    found = [text[start:end] for start, end in _private_keys(text)]
    found.extend(m.group() for m in TOKEN.finditer(text))
    for _, pattern in _useful_patterns(text):
        found.extend(text[start:end] for m in pattern.finditer(text) for start, end in _secret_spans(pattern, m))
    return found


def redact(text: str) -> tuple[str, int]:
    """Retourne (texte nettoye, nombre de remplacements)."""
    spans = _private_keys(text)
    count = len(spans)
    text = _mask(text, spans, "[REDACTED:private_key]")
    text, n = TOKEN.subn(lambda m: f"[REDACTED:{token_name(m)}]", text)
    count += n
    for name, pattern in _useful_patterns(text):
        spans = [span for m in pattern.finditer(text) for span in _secret_spans(pattern, m)]
        if spans:
            text = _mask(text, spans, f"[REDACTED:{name}]")
            count += len(spans)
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
