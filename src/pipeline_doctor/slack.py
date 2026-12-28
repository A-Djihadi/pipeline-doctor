"""Notification Slack : construction du payload (Block Kit) et envoi via webhook.

stdlib uniquement. On n'envoie que du texte deja nettoye par le sanitizer.

Log, diagnostic, noms de branche, de job et de depot sont des textes non fiables : ils passent
par `escape`, et seuls les liens construits par `_link` sont interpretes par Slack.
"""
import json
import urllib.request

# Slack plafonne chaque champ texte de block a 3000 caracteres. On garde de la
# marge pour les fences ``` et le texte d'en-tete.
MAX_BLOCK_CHARS = 2800
MAX_FIELD_CHARS = 1500      # limite Slack : 2000 par champ de section
MAX_HEADER_CHARS = 100      # limite Slack : 150 pour un en-tete
MAX_EVIDENCE_CHARS = 500    # 5 preuves au plus dans un bloc

# Caracteres de controle de Slack, plus l'accent grave (il fermerait un bloc de code).
# Un seul passage caractere par caractere : pas de double remplacement possible.
# https://docs.slack.dev/messaging/formatting-message-text/#escaping-text
_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "`": "\u02cb"}


def escape(text, limit: int = MAX_BLOCK_CHARS, tail: bool = False) -> str:
    """Texte non fiable -> texte inerte, `limit` caracteres au plus une fois echappe.

    Garde le debut, ou la fin si `tail`. Ne coupe jamais une entite en deux.
    """
    text = str(text)
    kept, size = [], 0
    for char in (reversed(text) if tail else text):
        char = _ESCAPES.get(char, char)
        size += len(char)
        if size > limit:
            break
        kept.append(char)
    return "".join(reversed(kept) if tail else kept)


def _mrkdwn(text: str) -> dict:
    # verbatim : Slack ne transforme pas lui-meme le texte brut en liens ou en mentions.
    return {"type": "mrkdwn", "text": text, "verbatim": True}


def _header(title: str, repo) -> dict:
    return {"type": "header",
            "text": {"type": "plain_text", "text": f"{title} : {escape(repo, MAX_HEADER_CHARS)}"}}


def _link(url, label) -> str:
    return f"<{escape(url).replace('|', '%7C')}|{escape(label)}>"


def build_payload(repo, run_name, branch, run_id, run_url, n_redacted, sanitized):
    """Construit le payload Block Kit pour un Incoming Webhook.

    `sanitized` est le log deja nettoye ; on ne garde que la fin, la ou se
    trouve l'erreur, pour tenir dans un seul bloc Slack.
    """
    excerpt = escape(sanitized, tail=True)
    return {
        "blocks": [
            _header("\U0001F534 CI en echec", repo),
            {
                "type": "section",
                "fields": [
                    _mrkdwn(f"*Workflow*\n{escape(run_name, MAX_FIELD_CHARS)}"),
                    _mrkdwn(f"*Branche*\n{escape(branch, MAX_FIELD_CHARS)}"),
                    _mrkdwn(f"*Secrets masques*\n{n_redacted}"),
                    _mrkdwn(f"*Run*\n{_link(run_url, f'#{run_id}')}"),
                ],
            },
            {
                "type": "section",
                "text": _mrkdwn("*Extrait du log (nettoye, fin du log)*"),
            },
            {
                "type": "section",
                "text": _mrkdwn(f"```{excerpt}```"),
            },
        ]
    }


def _confidence_pct(diagnosis: dict) -> str:
    try:
        return f"{int(round(float(diagnosis.get('confidence')) * 100))}%"
    except (TypeError, ValueError, OverflowError):  # absente, NaN ou infinie
        return "confiance inconnue"


def build_diagnosis_payload(repo, run_name, branch, run_id, run_url,
                            n_redacted, diagnosis, sanitized):
    """Payload Block Kit avec le diagnostic (cause, confiance, correctif, preuves).

    `diagnosis` peut etre None (LLM indisponible) : on l'indique sans echouer.
    """
    blocks = [
        _header("\U0001F534 CI en echec", repo),
        {
            "type": "section",
            "fields": [
                _mrkdwn(f"*Workflow*\n{escape(run_name, MAX_FIELD_CHARS)}"),
                _mrkdwn(f"*Branche*\n{escape(branch, MAX_FIELD_CHARS)}"),
                _mrkdwn(f"*Secrets masques*\n{n_redacted}"),
                _mrkdwn(f"*Run*\n{_link(run_url, f'#{run_id}')}"),
            ],
        },
    ]

    if diagnosis:
        blocks.append({
            "type": "section",
            "text": _mrkdwn(f"*Diagnostic ({_confidence_pct(diagnosis)})*\n"
                            f"{escape(diagnosis.get('cause', '-'))}"),
        })
        fix = diagnosis.get("fix")
        if fix:
            blocks.append({
                "type": "section",
                "text": _mrkdwn(f"*Correctif suggere*\n{escape(fix)}"),
            })
        evidence = diagnosis.get("evidence") or []
        if evidence:
            lines = "\n".join(f"> {escape(e, MAX_EVIDENCE_CHARS)}" for e in evidence[:5])
            blocks.append({
                "type": "section",
                "text": _mrkdwn(f"*Preuves*\n{lines}"),
            })
    else:
        blocks.append({
            "type": "section",
            "text": _mrkdwn("*Diagnostic indisponible* (Ollama injoignable ou reponse invalide)"),
        })

    excerpt = escape(sanitized, tail=True)
    blocks.append({
        "type": "section",
        "text": _mrkdwn("*Extrait du log (nettoye, fin du log)*"),
    })
    blocks.append({
        "type": "section",
        "text": _mrkdwn(f"```{excerpt}```"),
    })
    return {"blocks": blocks}


def build_unreadable_payload(repo, run_name, branch, run_id, run_url):
    """Alerte sans diagnostic : le log du build n'a pas pu etre lu."""
    return {"blocks": [
        _header("\U0001F534 CI en echec", repo),
        {
            "type": "section",
            "fields": [
                _mrkdwn(f"*Workflow*\n{escape(run_name, MAX_FIELD_CHARS)}"),
                _mrkdwn(f"*Branche*\n{escape(branch, MAX_FIELD_CHARS)}"),
                _mrkdwn(f"*Run*\n{_link(run_url, f'#{run_id}')}"),
            ],
        },
        {
            "type": "section",
            "text": _mrkdwn("*Journal illisible* : aucun diagnostic, ouvrir le build pour voir l'erreur."),
        },
    ]}


def build_fix_payload(repo, run_id, run_url, status, reason, summary, diff, pr_url=None):
    """Payload Block Kit pour un correctif propose (diff deja garde).

    Poste seulement pour `proposed` et `pr_opened` ; les autres issues sont
    journalisees sans notification.
    """
    blocks = [
        _header("\U0001F6E0\uFE0F Correctif propose", repo),
        {
            "type": "section",
            "fields": [
                _mrkdwn(f"*Run*\n{_link(run_url, f'#{run_id}')}"),
                _mrkdwn(f"*Statut*\n{status}"),
            ],
        },
    ]
    if summary:
        blocks.append({
            "type": "section",
            "text": _mrkdwn(f"*Resume*\n{escape(summary)}"),
        })
    if diff:
        blocks.append({
            "type": "section",
            "text": _mrkdwn(f"```{escape(diff)}```"),
        })
    if pr_url:
        blocks.append({
            "type": "section",
            "text": _mrkdwn(f"*Pull request*\n{_link(pr_url, pr_url)}"),
        })
    return {"blocks": blocks}


def send(webhook_url: str, payload: dict, timeout: int = 30) -> int:
    """POST le payload vers l'Incoming Webhook, retourne le code HTTP."""
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status
