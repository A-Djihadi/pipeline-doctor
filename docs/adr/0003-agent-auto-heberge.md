# ADR-0003 : Agent auto-heberge (poll GitHub -> Ollama -> Slack)

- Statut : accepte
- Date : 2026-10-30

## Contexte
La session 2 notifie un echec CI mais ne le diagnostique pas. Le but de la session 3 est le
diagnostic automatique par modele local (Ollama), « industrialise » : un service qui tourne en
continu sur l'infra de Djihadi, sans dependre du cloud ni d'une intervention manuelle.

Contrainte : GitHub Actions tourne dans le cloud et ne peut pas joindre l'Ollama local. Un
tunnel ou un runner qui embarque Ollama sont possibles mais fragiles / non « on-prem ».

## Decision
1. **Agent auto-heberge** (`agent.py`) qui **poll** l'API GitHub (pull), pas de webhook entrant :
   il fonctionne derriere NAT, sans exposition reseau, sur le serveur Ollama ou un futur VPS.
2. **Boucle** : lister les runs en echec du workflow CI -> recuperer le log des jobs en echec -> sanitizer -> diagnostic Ollama -> notification Slack.
   Chaque passage lit **tous les echecs des dernieres 24 heures**, et non les N derniers builds : un
   arret de l'agent ou une panne de l'API ne fait donc perdre aucune alerte s'il dure moins de 24 heures.
   - GitHub : filtres `status=failure` et `created`, 100 runs par page
     ([documentation](https://docs.github.com/en/rest/actions/workflow-runs?apiVersion=2022-11-28#list-workflow-runs-for-a-workflow)).
     Limites : 1000 resultats, et la date est celle de la creation du run. Un run relance ou termine
     plus de 24 heures apres sa creation n'est pas vu.
   - Jenkins : l'API ne liste que les **100 derniers builds** d'un job
     ([`Job.getNewBuilds`](https://github.com/jenkinsci/jenkins/blob/master/core/src/main/java/hudson/model/Job.java)).
     Un job qui lance plus de 100 builds pendant un arret perd les plus anciens.
   - Premier passage d'un workflow ou d'un job : seulement les echecs des 10 derniers builds. La table
     `watched_builds` retient jusqu'ou ignorer les plus anciens, qui ne sont jamais annonces.
   - Par temps calme, un passage fait une requete de liste (deux au premier).
3. **Journal SQLite** (idempotence) : un run est traite une seule fois ; l'historique est la base
   de la session 4 (journal des diagnostics).
4. **Resilience** : echec du LLM -> on notifie quand meme « diagnostic indisponible » et on
   journalise `llm_error` ; sans `SLACK_WEBHOOK_URL`, on n'echoue pas.
   Une alerte qui n'est pas partie attend dans la base (table `pending_alerts`), independamment de
   la liste lue par l'agent :
   - *Slack en panne* : le message deja nettoye est garde (`notify_error`). Chaque passage commence
     par renvoyer les messages en attente de sa source, sans relire GitHub ni redemander un
     diagnostic, et s'arrete au premier echec. Les messages les moins essayes passent d'abord.
     Abandon apres 24 heures (`notify_failed`). Un message parti ou abandonne est efface de la table.
   - *Log illisible* : le run est relu depuis la base (`log_error`) a 0, 5, 20, 55 et 120 minutes
     avec un passage toutes les 5 minutes. Au bout de 2 heures, l'alerte part sans diagnostic, avec
     le lien du build (`log_failed`). L'agent passe entre-temps aux runs suivants.
   - *Annonce d'un correctif* (modes `propose` et `pr`) : meme file d'attente. La ligne de
     `fix_proposals` garde son statut et l'adresse de la PR, meme si l'annonce est abandonnee.
   Limite : si Slack a recu le message mais que sa reponse se perd, l'alerte peut partir deux fois.
5. **Declencheurs** : `--once` (cron) ou `--interval` (service systemd). Un verrou (`flock` sur
   `<PD_DB>.lock`) empeche deux passages simultanes sur la meme base, qui enverraient chaque alerte
   deux fois. Le second sort aussitot, code 0. Le systeme rend le verrou si l'agent est tue. Le workflow GitHub
   `diagnose.yml` (session 2) reste un fallback sans LLM, non utilise par defaut en production.

## Consequences
- Un token lecture seule (PAT `Actions: read`) doit etre present sur le serveur, stocke hors du
  depot (fichier d'environnement, chmod 600, proprietaire : le compte dedie de l'agent).
- Latence = frequence de poll : compromis entre fraicheur de l'alerte et volume d'appels API.
- Le diagnostic ne depend d'aucun modele cloud ; l'escalade DeepSeek / Claude (confiance basse)
  reste une etape ulterieure, conforme a ADR-0001 (« Ollama d'abord »).
