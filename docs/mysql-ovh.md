# MySQL sur OVH Web Cloud Databases

Ce document rassemble les contraintes connues d'OVH Web Cloud Databases et la manière dont
l'outil s'y adapte. Les points marqués « à vérifier » n'ont pas été qualifiés sur une instance
réelle : la [procédure de qualification](#procédure-de-qualification-obligatoire) est
obligatoire avant toute synchronisation réelle.

## Contraintes connues

| Sujet | Constat | Conséquence pour l'outil |
|---|---|---|
| Version | MySQL 8.4 (la production Union Diag annonce `8.4.11-11`, vraisemblablement Percona Server 8.4) | Base de travail et clients en MySQL 8.4 ; `check` avertit si la version n'est pas 8.4 |
| Bases et utilisateurs | Création par l'espace client ou l'API OVH, pas par SQL | Pas de `CREATE DATABASE` : publication **directe** dans une base existante |
| Droits | Niveaux par base et par utilisateur : administrateur, lecture/écriture, lecture seule | Comptes dédiés par rôle (voir ci-dessous) |
| `SUPER` | Non accordé | Les `DEFINER` sont retirés des vues importées (`SQL SECURITY INVOKER`) et des sauvegardes restaurées |
| Triggers | Leur création dépend de `log_bin_trust_function_creators` | Les triggers de la source ne sont jamais copiés ; la restauration d'une destination contenant ses propres triggers ou routines est à vérifier |
| TLS | Non documenté pour MySQL 8.4 : **à vérifier avec OVH** | Un hôte distant exige `tls.enabled: true` et `tls.verify: true` ; sans TLS vérifiable, l'outil refuse la connexion (code 3), sauf `safety.allow_insecure_remote: true` (décision explicite, signalée dans le rapport) |
| Accès réseau | Liste d'adresses IP autorisées obligatoire | L'adresse publique de la machine qui exécute l'outil (VPS) doit être autorisée |

Si OVH ne propose pas de TLS vérifiable, l'exigence ne peut être levée que par
`safety.allow_insecure_remote: true`, à décider explicitement après analyse du risque (données en
clair sur le réseau entre le VPS et OVH). Le mode strict n'a pas d'effet sur le TLS.

## Comptes recommandés

| Rôle | Base | Niveau OVH | Utilisation |
|---|---|---|---|
| Source | Production | **Lecture seule** | `inspect`, `generate-strategy`, `plan`, `dry-run`, `export`, `sync` |
| Destination | Préproduction uniquement | **Administrateur sur cette seule base** | `mark-destination`, `sync`, `validate`, `restore` |

- Le compte destination ne doit avoir aucun droit sur la base de production.
- `check --destination` affiche les droits manquants pour la publication (`SELECT`, `INSERT`,
  `DELETE`, `DROP`, `CREATE`, `ALTER`, `INDEX`, `REFERENCES`). L'import d'un dump requiert en
  pratique aussi `CREATE VIEW` (si des vues sont copiées) et `LOCK TABLES`.
- Déclarez le `server_uuid` du serveur de production dans `safety.forbidden_server_uuids` : il
  ne pourra jamais être une destination. Il s'obtient via `check` (ligne
  `source_connection`).
- Si la production et la préproduction partagent le même serveur OVH, ce blocage n'est pas
  possible (même `server_uuid`) ; la protection repose alors sur la liste blanche (base),
  les motifs interdits, la table sentinelle et le jeton de confirmation.

Exemple de configuration (hôtes et noms fournis par l'espace client OVH) :

```yaml
source:
  type: mysql
  host: ${SOURCE_DB_HOST}
  port: 3306
  database: ${SOURCE_DB_NAME}
  username: ${SOURCE_DB_USER}
  password_file: /run/secrets/source_db_password
  tls: {enabled: true, verify: true, ca_file: /app/config/ovh-ca.pem}
destination:
  type: mysql
  host: ${DEST_DB_HOST}
  port: 3306
  database: ${DEST_DB_NAME}
  username: ${DEST_DB_USER}
  password_file: /run/secrets/destination_db_password
  tls: {enabled: true, verify: true, ca_file: /app/config/ovh-ca.pem}
safety:
  allowed_destinations:
    - {host: "${DEST_DB_HOST}", port: 3306, database: "${DEST_DB_NAME}",
       server_uuid: "${DEST_DB_SERVER_UUID:-}"}
  forbidden_server_uuids: ["${PROD_SERVER_UUID}"]
```

Le fichier `ca_file` n'est nécessaire que si le certificat présenté n'est pas signé par une
autorité reconnue par l'image.

## Pourquoi une publication directe

Sans `CREATE DATABASE` en SQL, l'outil ne peut pas importer dans une base neuve puis basculer.
La V1 publie donc dans la base existante : sauvegarde, suppression des objets (sauf sentinelle
et tables préservées), import, contrôles, restauration automatique en cas d'échec. Conséquences :
destination incohérente pendant l'import, fenêtre de maintenance obligatoire, espace disque
local suffisant pour la sauvegarde (`backup.min_free_space_factor`).

**Évolution prévue** : une base « ombre » créée à l'avance dans l'espace client OVH, importée
puis permutée avec la base de préproduction par `RENAME TABLE` (bascule atomique). Elle dépend
des droits `RENAME`/`DROP` entre deux bases, à qualifier sur OVH ; `sync.publish_mode` n'accepte
aujourd'hui que `direct`.

## Procédure de qualification obligatoire

À exécuter sur une base OVH **jetable**, avec des données **fictives**, avant toute
synchronisation réelle. Ne jamais utiliser la production ni la préproduction pour cette étape.

1. Dans l'espace client OVH : créer une base `<prefixe>_qualif` et un utilisateur
   administrateur limité à cette base ; autoriser l'IP de la machine d'exécution.
2. Préparer une source fictive : un dump de la base de démonstration placé sous
   `datasets/dumps/` (Bash ; sous Windows PowerShell 5.1, la redirection `>` modifie
   l'encodage : utilisez Git Bash ou WSL) :
   ```bash
   docker compose -f docker-compose.demo.yml up -d --wait demo-source
   mkdir -p datasets/dumps
   docker compose -f docker-compose.demo.yml exec -T demo-source sh -c \
     'MYSQL_PWD="$(cat /run/secrets/demo_root_password)" mysqldump -uroot --single-transaction \
      --skip-triggers --skip-routines --skip-events --set-gtid-purged=OFF --no-tablespaces crm' \
     > datasets/dumps/demo-crm.sql
   mkdir -p datasets/ban-fixture/raw && cp tests/fixtures/ban/*.csv.gz datasets/ban-fixture/raw/
   ```
3. Créer `config/qualif-ovh.yml` à partir de `config/demo.yml` : `project: qualif-ovh`,
   `source: {type: dump, path: /data/datasets/dumps/demo-crm.sql}`, destination OVH avec TLS,
   `anonymization.geographic.ban_dir: /data/datasets/ban-fixture`, stratégie
   `../strategies/demo.yml`, `validation.verify_source_unchanged: false`. Puis
   `DBA_CONFIG_FILE=qualif-ovh.yml` dans `.env` et le mot de passe dans
   `secrets/destination_db_password.txt`.
4. Exécuter et noter chaque résultat :
   ```bash
   docker compose run --rm anonymizer build-ban-index
   docker compose run --rm anonymizer check --destination
   ```
   À relever : version du serveur, `server_uuid`, état TLS (connexion établie avec
   `verify: true` ou erreur), droits manquants, jeton de confirmation.
5. Épingler le `server_uuid`, puis :
   ```bash
   docker compose run --rm anonymizer mark-destination --confirm <base>@<uuid8>
   docker compose run --rm anonymizer dry-run
   docker compose run --rm anonymizer sync --confirm <base>@<uuid8>
   docker compose run --rm anonymizer validate
   docker compose run --rm anonymizer sync --confirm <base>@<uuid8>   # 2e passage : sauvegarde non vide
   docker compose run --rm anonymizer restore --list
   docker compose run --rm anonymizer restore --backup <backup_id> --confirm <base>@<uuid8>
   ```
6. Vérifier : vues importées (droit `CREATE VIEW`), sonde de capacités, durée de sauvegarde et
   d'import, absence de triggers, restauration complète, état `restored` du journal.
7. Facultatif : créer manuellement un trigger dans la base de qualification, puis lancer un
   `sync` pour vérifier que la sauvegarde et la restauration le prennent en charge (dépend de
   `log_bin_trust_function_creators`).
8. Consigner les résultats (versions, TLS, droits, durées, écarts), puis supprimer la base de
   qualification et les fichiers de `datasets/dumps/`.

Toute anomalie (TLS non vérifiable, droit manquant, restauration incomplète) bloque le passage
à une synchronisation réelle jusqu'à décision explicite.

## Changement d'instance de la préproduction

Déplacer la préproduction vers une autre instance (OVH ou autre) ne demande qu'un changement de
configuration : `destination.host`/`port`, entrée de `safety.allowed_destinations` et nouveau
`server_uuid` (lu avec `check --destination`), puis `mark-destination` sur la nouvelle base.
L'ancien `server_uuid` ne correspond plus : aucune publication n'est possible vers la nouvelle
instance tant que ces étapes n'ont pas été faites.
