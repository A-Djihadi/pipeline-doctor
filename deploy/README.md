# Deployer l'agent auto-heberge

L'agent `pipeline_doctor.agent` tourne sur ton serveur (celui qui heberge Ollama, ou un futur
VPS). Il poll l'API GitHub pour les runs CI en echec, diagnostique via Ollama et notifie Slack.

## 1. Preparer le serveur

L'agent tourne sous un compte dedie, sans shell. Il lit le checkout (qui reste a root) et n'ecrit
que dans `/var/lib/pipeline-doctor`.

```bash
sudo git clone https://github.com/A-Djihadi/pipeline-doctor.git /opt/pipeline-doctor
sudo useradd --system --user-group --no-create-home --home-dir /var/lib/pipeline-doctor \
  --shell /usr/sbin/nologin pipeline-doctor
sudo install -d -m 700 -o pipeline-doctor -g pipeline-doctor /var/lib/pipeline-doctor
cd /opt/pipeline-doctor
# verifier que Ollama repond
curl -s http://localhost:11434/api/tags | head
```

## 2. Token GitHub (lecture seule)

Cree un *fine-grained personal access token* :
- Settings > Developer settings > Personal access tokens > Fine-grained tokens.
- Repository : `A-Djihadi/pipeline-doctor`.
- Permissions : **Actions : Read-only**, **Contents : Read-only** (ou Metadata : Read-only).
  `Contents : Read-only` est requis en plus pour le mode `propose` des correctifs (l'agent lit
  l'arbre et les fichiers du commit en echec).

Ne le committe jamais.

## 3. Fichier d'environnement (secrets)

Le fichier appartient au compte de l'agent, seul a pouvoir le lire (avec root). Il est cree avec
ses droits definitifs avant de recevoir les secrets.

```bash
sudo install -m 600 -o pipeline-doctor -g pipeline-doctor /dev/null /etc/pipeline-doctor.env
sudo tee /etc/pipeline-doctor.env > /dev/null <<'EOF'
PD_REPO=A-Djihadi/pipeline-doctor
PD_WORKFLOW=ci.yml
GITHUB_TOKEN=github_pat_XXXX
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...
OLLAMA_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5-coder:3b
PD_DB=/var/lib/pipeline-doctor/diagnostics.db
EOF
```

Une valeur qui contient un espace, `$`, `&`, `;` ou `#` s'ecrit entre apostrophes : le fichier est lu
par systemd (4a) et par le shell (4b et 5).

`SLACK_WEBHOOK_URL` est optionnel : sans lui, l'agent journalise mais ne notifie pas.

## 4a. Service systemd (boucle continue)

```bash
# si le checkout n'est pas dans /opt/pipeline-doctor, ajuster les chemins du fichier .service
sudo cp deploy/pipeline-doctor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pipeline-doctor
sudo journalctl -u pipeline-doctor -f
```

Le service est isole du serveur : systeme de fichiers en lecture seule sauf `/var/lib/pipeline-doctor`
(`StateDirectory=`), `/home` invisible, aucun privilege. Le reseau reste ouvert vers GitHub, Jenkins,
Slack et Ollama en local. Consequences :

- `PD_DB` doit rester dans `/var/lib/pipeline-doctor`. Ailleurs, l'agent ne peut pas ecrire son journal.
- Le checkout et un eventuel environnement Python (mode graphe) ne doivent pas etre sous `/home`.
- `systemd-analyze security pipeline-doctor` mesure l'exposition : 1.2 sur 10 (9.0 sans isolation), avec systemd 255.

## 4b. Alternative : cron (un passage toutes les 5 minutes)

```bash
sudo tee /etc/cron.d/pipeline-doctor > /dev/null <<'EOF'
*/5 * * * * pipeline-doctor cd /opt/pipeline-doctor && set -a && . /etc/pipeline-doctor.env && set +a && PYTHONPATH=src /usr/bin/python3 -m pipeline_doctor.agent --once >> /var/lib/pipeline-doctor/agent.log 2>&1
EOF
```

- La commande tient sur une seule ligne : cron n'accepte pas de suite de ligne avec `\`.
- `set -a` exporte les variables du fichier. Sans lui, Python ne les voit pas.
- Un seul passage a la fois : un verrou (`diagnostics.db.lock`, a cote de la base) fait sortir aussitot un passage
  lance pendant qu'un autre travaille, avec le code 0 et une ligne dans le log. Un passage tue ne bloque pas le
  suivant.
- Choisir 4a **ou** 4b : le verrou ne protege que deux agents qui partagent la meme base sur le meme serveur.

## 5. Verifier

```bash
# un passage sans rien envoyer, sous le compte de l'agent
sudo -u pipeline-doctor sh -c 'cd /opt/pipeline-doctor && set -a && . /etc/pipeline-doctor.env && set +a &&
  PYTHONPATH=src python3 -m pipeline_doctor.agent --once --dry-run'
```

Le journal des diagnostics est dans la base `PD_DB`. Pour le lire :

```bash
cd /opt/pipeline-doctor
sudo -u pipeline-doctor env PYTHONPATH=src python3 -m pipeline_doctor journal \
  --db /var/lib/pipeline-doctor/diagnostics.db
```

### Installation existante

Creer le compte et le dossier (section 1), arreter l'agent, puis deplacer la base **avant** de le
relancer. Avec une base vide, il renverrait une alerte pour chaque echec des 10 derniers builds.

```bash
sudo install -m 600 -o pipeline-doctor -g pipeline-doctor \
  /opt/pipeline-doctor/diagnostics.db /var/lib/pipeline-doctor/diagnostics.db
sudo chown pipeline-doctor:pipeline-doctor /etc/pipeline-doctor.env   # reste en 600
echo 'PD_DB=/var/lib/pipeline-doctor/diagnostics.db' | sudo tee -a /etc/pipeline-doctor.env
```

## 6. Source Jenkins (lecture seule, ADR-0007)

Cree un utilisateur Jenkins dedie avec uniquement `Overall/Read` + `Job/Read` sur les jobs
surveilles, puis genere un token API pour cet utilisateur. Stocke-les dans
`/etc/pipeline-doctor.env` (section 3) :

```bash
PD_JENKINS_URL=https://jenkins.example.com
PD_JENKINS_JOBS=team/app/main
PD_JENKINS_USER=pd-readonly
PD_JENKINS_TOKEN=<api-token>
```

Jenkins ne liste que les 100 derniers builds d'un job. Si un job en lance plus de 100 pendant un arret de
l'agent, les echecs les plus anciens ne sont pas annonces.

L'agent ne fait que des `GET` (liste des builds, `consoleText`) ; il ne declenche, n'annule ni ne
configure jamais rien.

## 7. Correctifs proposes : mode `pr` (ADR-0008, actions owner)

Le mode `propose` ne demande que `Contents : Read-only` (section 2). Le mode `pr` demande en plus,
dans cet ordre :

3. Creer un *machine user* (ex. `pd-bot`), avec 2FA, possede par le mainteneur.
4. Forker le depot surveille dans le compte du machine user. **Ne pas** ajouter le machine user
   comme collaborateur de l'upstream.
5. Creer un *classic PAT* pour le machine user, scope `public_repo` uniquement, expiration 90 jours ;
   le stocker comme `PD_FIX_TOKEN` dans `/etc/pipeline-doctor.env`. Regler `PD_FIX_FORK=pd-bot/<repo>`.
6. Upstream > Settings > Actions > General > Fork pull request workflows :
   **Require approval for all external contributors**.
7. Ruleset upstream sur la branche par defaut : PR requise, >= 1 approbation, approbations obsoletes
   rejetees, checks requis (`test`, `test-agent-extra`, `secrets-scan`), pas de force-push ni de
   suppression, liste de bypass vide sauf le proprietaire (baseline DevSecOps).
8. Verifier une fois avec `PD_FIX_MODE=pr python -m pipeline_doctor.agent --once --dry-run`, puis un
   vrai passage sur une branche volontairement cassee.
