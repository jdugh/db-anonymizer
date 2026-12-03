# Installation et exploitation

## Prérequis

| Élément | Version / remarque |
|---|---|
| Docker | Docker Engine avec Compose v2 (Linux) ou Docker Desktop (Windows) |
| Mémoire | La base de travail est un `tmpfs` : prévoir la RAM correspondant à la taille de la source (données + index), plus les `tmpfs` de l'anonymizer |
| Réseau | Accès sortant HTTPS vers `adresse.data.gouv.fr` pour `update-ban` uniquement ; accès MySQL vers la source et la destination |
| Python (hôte) | 3.12 et `uv`, uniquement pour exécuter les tests (voir [testing.md](testing.md)) |

L'image embarque Python 3.12, les clients Oracle `mysql`/`mysqldump` 8.4, `age` et `tini`.
Aucun client MySQL n'est nécessaire sur l'hôte.

## Windows (Docker Desktop)

```powershell
git clone <url-du-depot> db-anonymizer
cd db-anonymizer
Copy-Item .env.example .env
Copy-Item config\example.yml config\config.yml
.\scripts\init-secrets.ps1
docker compose build
docker compose run --rm anonymizer --help
```

Remarques :

- Les répertoires `workspace/`, `exports/`, `backups/`, `reports/`, `datasets/` sont montés
  dans le conteneur ; Docker Desktop gère les droits, aucune action n'est nécessaire.
- Écrivez les fichiers de `secrets/` sans retour à la ligne ni BOM. `init-secrets.ps1`
  utilise `WriteAllText` (UTF-8 sans BOM). Évitez `Set-Content`/`Out-File` de Windows
  PowerShell 5.1, qui peuvent changer l'encodage.
- Sous Git Bash, préfixez les commandes contenant des chemins `/data/...` par
  `MSYS_NO_PATHCONV=1`.

### Accéder à un MySQL installé sur l'hôte Windows

Depuis un conteneur, l'hôte Windows est joignable sous le nom `host.docker.internal`. Cela vaut
pour un MySQL installé directement sous Windows comme pour un conteneur MySQL publiant son port
sur l'hôte (par exemple `-p 3306:3306`).

```yaml
source:
  type: mysql
  host: host.docker.internal
  port: 3306
```

Conditions côté serveur MySQL :

- il doit écouter sur une interface joignable depuis Docker (`bind-address` différent de
  `127.0.0.1` pour un MySQL Windows natif ; pare-feu Windows autorisant le port) ;
- le compte doit être autorisé depuis l'adresse vue par MySQL (passerelle Docker) : créez-le
  avec l'hôte `'%'` ou la plage de la passerelle.

`host.docker.internal` est traité comme un hôte local : TLS n'est pas exigé pour ce nom
(voir [configuration.md](configuration.md#tls)). Sous Linux, `docker-compose.yml` déclare
`host.docker.internal:host-gateway` pour obtenir le même comportement.

## Linux (VPS)

### Déploiement

```bash
sudo mkdir -p /opt/db-anonymizer && sudo chown "$USER" /opt/db-anonymizer
git clone <url-du-depot> /opt/db-anonymizer
cd /opt/db-anonymizer
cp .env.example .env && chmod 0600 .env
cp config/example.yml config/config.yml
./scripts/init-secrets.sh
docker compose build
```

### Propriété des répertoires

Les conteneurs `anonymizer` et `scheduler` tournent avec l'UID/GID `10001` et un système de
fichiers racine en lecture seule. Les répertoires montés en écriture doivent lui appartenir :

```bash
sudo chown -R 10001:10001 workspace exports backups reports datasets
sudo chmod 0700 workspace exports backups
```

`config/` et `strategies/` sont montés en lecture seule : ils doivent seulement être lisibles.

### Droits des fichiers secrets

Les secrets Compose (hors Swarm) sont des montages des fichiers de `secrets/` : les droits du
fichier sur l'hôte s'appliquent dans le conteneur. `workspace_db_password.txt` est lu à la fois
par l'UID 10001 et par l'utilisateur `mysql` (UID 999) de `workspace-db` ;
`workspace_root_password.txt` par l'UID 999.

`init-secrets.sh` applique `0644` aux fichiers sous Linux. Pour restreindre l'accès aux autres
utilisateurs de l'hôte, protégez le répertoire (le conteneur n'a pas besoin de le traverser) :

```bash
chmod 0700 secrets
```

Variante plus stricte, avec ACL :

```bash
sudo chown root:root secrets/*.txt && sudo chmod 0400 secrets/*.txt
sudo setfacl -m u:10001:r secrets/source_db_password.txt secrets/destination_db_password.txt \
  secrets/workspace_db_password.txt
sudo setfacl -m u:999:r secrets/workspace_db_password.txt secrets/workspace_root_password.txt
```

Un secret est lu tel quel, après suppression des retours à la ligne finaux ; il ne doit
contenir ni retour à la ligne interne ni caractère NUL.

### Tailles des `tmpfs`

| Variable (`.env`) | Défaut | Usage |
|---|---|---|
| `WORKSPACE_TMPFS_SIZE` | `4g` | `datadir` de `workspace-db` : doit contenir toute la base de travail (données + index) |
| `WORKSPACE_TMPDIR_SIZE` | `2g` | `tmpdir` MySQL (tris, tables temporaires) |
| `WORKSPACE_BUFFER_POOL` | `512M` | `innodb_buffer_pool_size` de la base de travail |
| `DBA_TMP_SIZE` | `2g` | `/data/workspace/tmp` de l'anonymizer : fichiers d'options MySQL, dump du `dry-run`, copie en clair d'une sauvegarde chiffrée pendant `sync` |

Un `tmpfs` consomme de la RAM (et du swap le cas échéant). Une base de travail trop petite
provoque une erreur d'import MySQL (table pleine) : augmentez `WORKSPACE_TMPFS_SIZE`.

### Timer systemd (alternative au service `scheduler`)

La planification reste soumise à `sync.schedule_enabled: true`.

```ini
# /etc/systemd/system/db-anonymizer-sync.service
[Unit]
Description=db-anonymizer scheduled sync
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
WorkingDirectory=/opt/db-anonymizer
ExecStart=/usr/bin/docker compose run --rm -T anonymizer --log-format json sync --scheduled
```

```ini
# /etc/systemd/system/db-anonymizer-sync.timer
[Unit]
Description=Weekly db-anonymizer sync

[Timer]
OnCalendar=Sun *-*-* 03:00:00
Persistent=false

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now db-anonymizer-sync.timer
journalctl -u db-anonymizer-sync.service      # sorties ; code de retour dans le statut du service
```

N'utilisez pas en même temps le timer et le service `scheduler` : le verrou empêcherait la
seconde exécution (code 5), mais l'exploitation deviendrait confuse.

## Restauration

### Sauvegarde non chiffrée (`backup.encryption: none`)

```bash
docker compose run --rm anonymizer restore --list
docker compose run --rm anonymizer check --destination        # jeton dans sync_confirmation_token
docker compose run --rm anonymizer restore --backup <backup_id> --confirm <base>@<uuid8>
```

`restore` vérifie que la sauvegarde appartient à la destination configurée, que la destination
est dans la liste blanche avec son `server_uuid`, le jeton de confirmation, l'empreinte SHA-256
et la lisibilité complète du fichier. Il supprime ensuite les objets de la base destination et
réimporte la sauvegarde (clauses `DEFINER` retirées). Le journal de publication passe à l'état
`restored`, ce qui débloque les `sync` suivants.

### Sauvegarde chiffrée (`backup.encryption: age`)

Les sauvegardes sont chiffrées pour les destinataires de `backup.age_recipients_file` ; la clé
privée n'est pas sur le serveur. `restore` refuse ces sauvegardes : la restauration est
manuelle, depuis un poste disposant de l'identité `age` :

1. Vérifiez l'empreinte : la valeur `sha256` de `backups/<project>/<backup_id>.json` doit être
   égale à `sha256sum backups/<project>/<backup_id>.sql.gz.age`.
2. Déchiffrez dans un répertoire privé :
   ```bash
   umask 077
   age -d -i /chemin/vers/identite.txt -o /tmp/restore.sql.gz backups/<project>/<backup_id>.sql.gz.age
   gzip -t /tmp/restore.sql.gz
   ```
3. Arrêtez l'application de destination, puis importez avec un client MySQL 8.4 et le compte
   destination (fichier d'options `0600`, jamais `-p<mot de passe>`). Le dump contient des
   `DROP TABLE IF EXISTS` pour chaque table sauvegardée ; supprimez au préalable les tables
   apparues depuis la sauvegarde. Si le compte n'a pas le droit de définir un `DEFINER`
   (cas d'OVH), retirez ces clauses au passage :
   ```bash
   gunzip -c /tmp/restore.sql.gz \
     | sed -E 's/DEFINER=`[^`]+`@`[^`]+`//g' \
     | mysql --defaults-extra-file=/chemin/prive/dest.cnf <base_destination>
   ```
4. Supprimez le fichier déchiffré (`shred -u` n'est pas fiable sur SSD : préférez un `tmpfs`).
5. Si le journal de publication indiquait un état incertain, acquittez-le :
   `docker compose run --rm anonymizer cleanup --acknowledge-publication`.

## Mises à jour

1. Vérifiez qu'aucune publication n'est en état incertain (`check` : ligne
   `publication_journal`) et qu'aucune exécution n'est en cours.
2. Lisez `CHANGELOG.md`, mettez à jour le dépôt, puis reconstruisez :
   `docker compose build` (et `--profile scheduler build scheduler` si utilisé).
3. Relancez `check`, `plan` puis un `dry-run` avant tout `sync`.

Points d'attention :

- **Faker est épinglé** : une nouvelle version peut produire des valeurs différentes pour la
  même entrée. Sans effet avec `mapping.scope: run` ; avec une clé persistante, les pseudonymes
  peuvent changer après une mise à jour.
- Une configuration contenant une clé inconnue est refusée : relisez les exemples de
  `config/` après une mise à jour.
- Reconstruisez l'index BAN (`build-ban-index`) si le format de l'index change ou après un
  `update-ban`.
- Les images de base (`python`, `mysql`, Supercronic) sont épinglées dans le `Dockerfile` ;
  la CI analyse l'image avec Trivy.
