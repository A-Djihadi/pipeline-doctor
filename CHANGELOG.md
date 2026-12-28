# Changelog

Format : [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/) - versionnage [SemVer](https://semver.org/lang/fr/).

## [Unreleased]
### Changed
- Re-essai sur doute et plus seulement sur confiance basse : preuve citee absente du log ou categorie du modele differente de celle des regles (`doubts`, `retry_reasons`, score `category_agreement`). Le prompt demande la categorie de la cause racine et interdit les contournements (`--force`, tests desactives...).
- Evaluation durcie : `category_match` juge la categorie du modele (plus celle des regles), `cause_keyword` refuse les mots interdits et ignore les accents, nouvel evaluateur `safe_fix`, 3 logs pieges (disque plein, variable d'environnement manquante dans les tests, timeout d'API dans les tests). Regle `disk`.
- `python -m pipeline_doctor.tracing` synchronise le prompt dans Langfuse sans creer de version en double.
- Schema d'architecture regenere (sans l'escalade cloud retiree par l'ADR-0004, avec les cas d'utilisation) ; schema du graphe mis a jour.

### Added
- v2 : source Jenkins (lecture seule, ADR-0007) et correctifs proposes — mode `propose` (diff garde poste sur Slack, aucune ecriture) et mode `pr` (PR *draft* depuis un fork bot, jamais mergee par l'agent, ADR-0008) ; retro-compatibilite totale par defaut (ADR-0009).
- Mode graphe LangGraph (`graph.py`) : sanitize -> classify -> diagnose, re-essai a contexte resserre si confiance basse, repli par regles si Ollama est indisponible, validation humaine (`--review`, interrupt + checkpointer), schema Mermaid (ADR-0005).
- Observabilite Langfuse auto-hebergee (`tracing.py`, `deploy/langfuse/`) : span par noeud, generation par appel Ollama (tokens, modele, prompt versionne), scores `confidence` / `evidence_grounded` / `source`, sanitizer branche en `mask`.
- Evaluation (`evals.py`, `examples/expected.json`, 5 nouveaux logs) : evaluateurs deterministes, rapport local ou experience Langfuse ; gate CI sur les fuites de secrets.
- Classification par regles (`rules.py`) et agent `PD_ENGINE=graph`.
- CLI : log -> sanitizer -> Ollama -> diagnostic (cause, preuves, correctif, confiance).
- Webhook GitHub Actions + notification Slack : workflow `workflow_run` sur echec de la CI, collecte du log des jobs en echec, nettoyage et notification via Incoming Webhook (ADR-0002).
- Agent auto-heberge : poll GitHub -> Ollama -> Slack, journal SQLite (idempotence), deploiement systemd/cron (ADR-0003).
- Sanitizer : masquage des secrets courants, retrait des codes ANSI, troncature (debut + fin).
- Gouvernance et securite : LICENSE, SECURITY.md, CONTRIBUTING.md, CODEOWNERS, Dependabot, CodeQL, gitleaks, pre-commit.
- Documentation : schema d'architecture, ADR-0001.

### Security
- Sanitizer : temps de nettoyage lineaire quel que soit le contenu du log. Un log particulier pouvait occuper l'agent tres longtemps et l'empecher de traiter les autres builds.
- Sanitizer : six formes de secrets supplementaires masquees (jetons GitHub *fine-grained*, GitLab et npm, valeurs JSON, options de ligne de commande, en-tete `Authorization: Basic`).
- Slack : les textes venus du log, du modele ou des noms de branche, de job et de depot sont echappes et bornes ; seuls les liens construits par l'agent sont cliquables.
- Agent : une alerte que Slack n'a pas acceptee (`notify_error`) attend dans la base et repart au passage suivant, meme si le build a quitte la liste lue par l'agent. Le log n'est pas relu et le modele n'est pas rappele. Abandon apres 24 heures (`notify_failed`). Nouvelle table `pending_alerts` ; une base existante s'ouvre sans migration.
- Agent : aucun build manque. Chaque passage lit tous les echecs des dernieres 24 heures, au lieu des 10 derniers builds, pour GitHub et Jenkins. Au premier passage, rien ne change : les echecs des 10 derniers builds. Nouvelle table `watched_builds`, sans migration. `PD_JENKINS_PER_JOB` ne sert plus qu'au premier passage.
- Agent : un seul passage a la fois (verrou a cote de la base). Deux passages qui se chevauchaient envoyaient chaque alerte deux fois.
- Agent : l'annonce d'un correctif (modes `propose` et `pr`) attend dans la base si Slack la refuse, comme une alerte. Le journal garde l'adresse de la PR ouverte.
- Agent : un log illisible n'arrete plus le passage. Le build est relu pendant 2 heures (`log_error`), puis l'alerte part sans diagnostic, avec le lien du build (`log_failed`) ; meme regle pour Jenkins.
- Diagnostic : la reponse du modele est ramenee aux types attendus avant usage (texte, liste de preuves, confiance entre 0 et 1). Une confiance infinie, une cause qui n'est pas du texte ou une reponse qui n'est pas un objet n'interrompent plus le passage. Une confiance hors de [0, 1] s'affiche « confiance inconnue » et n'autorise aucun correctif.
- Sanitizer : nouvelles formes masquees. Jetons connus colles a un echappement ecrit en toutes lettres (`\n`, `%20`) ; `DB_PASS=`, `pass=`, `_pwd` ; options `-p` de mysql, docker login et sshpass, `-u` de curl ; balises `<password>` ; couples `name`/`value` en JSON et YAML ; valeur d'option a la ligne suivante ; adresse d'envoi Slack ; jeton seul dans une adresse ; cles Stripe, Anthropic, OpenAI et Google ; JWT. Le temps reste lineaire.
- Sanitizer : les formats de jetons viennent d'une table adaptee des regles de gitleaks 8.30.1 (licence MIT). Tous ceux que gitleaks reconnait sans le nom du service a cote sont masques, en une seule recherche lineaire et sans dependance. S'y ajoutent les noms en majuscules finissant par `_KEY`, les cles de connexion Azure, `_auth` de npm, `"auth"` d'une configuration Docker, les mots de passe dans une liste JSON ou YAML, la valeur d'un en-tete `Authorization` quel que soit le schema et une cle privee dont la fin manque. `tokenizer=...`, `max_tokens: 4096` et les cles de cache restent lisibles.
- Sanitizer : jetons de services que gitleaks 8.30.1 ne reconnait pas seuls : Docker Hub, SonarQube, Google OAuth, Langfuse, LangSmith, Groq, xAI, NVIDIA, Replicate, Supabase, Tailscale, Bitbucket, Figma, HubSpot, PostHog, NuGet et Doppler. Un jeton chiffre (JWE, cinq parties) est masque en entier.
- Correctifs proposes : la garde liste ce qui est permis, au lieu de ce qui est interdit. Un correctif change du code source (hors tests, reglages d'outils, fichiers de build et scripts) ou la version d'un paquet ou d'une image deja declares. Tout le reste revient a un humain. Nouvelles raisons de refus : `denied_path`, `not_a_version`, `new_address`, `network_call`, `command`, `executed_text`, `silenced_check`, `test_changed`. Un test cite par le log est montre au modele en lecture seule.
- Correctifs proposes : la recherche des fichiers cites dans un log est lineaire. Un log construit de 12 000 caracteres l'occupait plusieurs secondes.
- Deploiement : compte dedie a la place de root, fichier de secrets lisible par ce compte seul, variables bien transmises a l'agent dans les commandes documentees (`set -a`), journal dans `/var/lib/pipeline-doctor`.
- Service systemd isole (`ProtectSystem=strict`, `ProtectHome`, `NoNewPrivileges`, appels systeme filtres) ; exposition `systemd-analyze security` de 9.0 a 1.2. Le journal passe par `StateDirectory=`.
- Le log brut ne transite plus par l'etat du graphe (contexte d'execution LangGraph) : il n'apparait plus en entree des spans Langfuse, meme sans le `mask`.
- `evals --langfuse` pousse dans le dataset un log nettoye par le sanitizer (le `mask` ne couvre pas les datasets) ; le log brut reste local pour l'execution et l'evaluateur `no_secret_leak`.

### Removed
- Escalade cloud (DeepSeek / Claude) retiree : decision « Ollama only », aucune cle API cloud (ADR-0004, revert PR #5).
