# Premier test sur la base de développement locale

Procédure du premier traitement de la base CRM de développement locale (conteneur
`mysql-liciel`, MySQL 8.4 publié sur le port 3306 de la machine Windows). À suivre dans
l'ordre, après avoir fait fonctionner la [démonstration](../README.md#4-lancer-la-démonstration).

| Élément | Valeur |
|---|---|
| Source | Base CRM de développement locale (`mysql-liciel`), compte lecture seule `anon_reader` |
| Destination | **Nouvelle** base locale vide `crm_anonymized_test`, compte `anon_writer` limité à cette base |
| Base de travail | Conteneur `workspace-db` (tmpfs, réseau interne) |
| Planification | Désactivée (`sync.schedule_enabled: false`) |
| Production | Aucune connexion |
| Publication | Uniquement manuelle, après accord explicite |

**Les noms des tables et colonnes Union Diag ne sont pas connus à ce stade** : ils ne doivent
pas être inventés. Ils sont découverts par `inspect` et `generate-strategy`, et chaque décision
est prise par une personne.

## 1. Comptes et base de destination

SQL à exécuter **par vous**, avec le compte administrateur de `mysql-liciel` (par exemple
`docker exec -it mysql-liciel mysql -uroot -p`). Remplacez `<base_crm_dev>` par le nom réel de
la base CRM et choisissez deux mots de passe forts et distincts.

```sql
-- Source : lecture seule sur la base CRM de développement
CREATE USER 'anon_reader'@'%' IDENTIFIED BY '<mot_de_passe_lecture>';
GRANT SELECT, SHOW VIEW ON `<base_crm_dev>`.* TO 'anon_reader'@'%';

-- Destination : nouvelle base vide, dédiée aux tests d'anonymisation
CREATE DATABASE crm_anonymized_test CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE USER 'anon_writer'@'%' IDENTIFIED BY '<mot_de_passe_ecriture>';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, ALTER, INDEX, REFERENCES, CREATE VIEW,
      SHOW VIEW, LOCK TABLES ON crm_anonymized_test.* TO 'anon_writer'@'%';
FLUSH PRIVILEGES;
```

`'%'` est nécessaire car la connexion arrive de la passerelle Docker ; le serveur n'est
joignable que localement. `anon_writer` n'a aucun droit sur la base de développement.

## 2. Configuration

```powershell
Copy-Item config\local-dev.example.yml config\local-dev.yml
.\scripts\init-secrets.ps1
[System.IO.File]::WriteAllText("$PWD\secrets\source_db_password.txt", "<mot_de_passe_lecture>")
[System.IO.File]::WriteAllText("$PWD\secrets\destination_db_password.txt", "<mot_de_passe_ecriture>")
```

Dans `.env` :

```dotenv
DBA_CONFIG_FILE=local-dev.yml
LOCAL_SOURCE_DB=<base_crm_dev>
LOCAL_DEST_DB=crm_anonymized_test
LOCAL_SERVER_UUID=
```

`LOCAL_SERVER_UUID` reste vide jusqu'à l'étape 9. `config/local-dev.yml` utilise
`host.docker.internal`, `strict_mode: true`, `verify_source_unchanged: true` et
`schedule_enabled: false` : ne modifiez pas ces valeurs. Comme `verify_source_unchanged` compare
les sommes de contrôle de la source avant et après, **arrêtez l'application CRM de
développement** (ou toute écriture) pendant chaque exécution.

Construisez l'image : `docker compose build`.

## 3. Analyse du schéma

```powershell
docker compose run --rm anonymizer inspect
```

Lit uniquement les métadonnées. Relevez : nombre de tables, vues, triggers, routines,
vues référençant d'autres bases (bloquantes), colonnes sensibles candidates et décisions
requises. Rapport complet : `reports\schema-union-diag-local.json`.

## 4. Brouillon de stratégie

```powershell
docker compose run --rm anonymizer generate-strategy --output /data/reports/union-diag.generated.yml
Copy-Item reports\union-diag.generated.yml strategies\union-diag.yml
```

(Sous Git Bash : préfixer par `MSYS_NO_PATHCONV=1`.) `config/local-dev.yml` référence
`../strategies/union-diag.yml`.

## 5. Revue humaine (obligatoire)

Chaque entrée `todo` doit être remplacée par une décision explicite, et chaque `keep` proposé
doit être confirmé. Décisions attendues :

- **Adresses** : identifier les tables portant des adresses (biens, contacts, sociétés…),
  déclarer un `address_set` par ensemble cohérent de colonnes (numéro, voie, complément, code
  postal, commune, INSEE, coordonnées, géométrie, adresse complète), retirer ces colonnes de
  `columns`, choisir l'anneau et la politique `on_failure` ([geographic-masking.md](geographic-masking.md)).
- **Données dérivées des adresses** : tables de cache géographique, d'isochrones, de réponses de
  géocodage, de distances précalculées, données réglementaires liées à l'adresse → en général
  `truncate`, ou un hook qui les invalide.
- **Données techniques** : sessions, jetons, réinitialisations de mot de passe, journaux,
  files de tâches, notifications → `truncate` ou `exclude`.
- **Comptes** : mots de passe (`fixed` avec une valeur inutilisable), jetons (`"null"`), comptes
  de test à conserver ou recréer (hook `post_anonymize` dans un plugin
  `db_anonymizer_plugins.union_diag`).
- **Communications sortantes** : paramètres SMTP, SMS, webhooks, clés d'API stockés en base →
  `fixed` avec `where`, `"null"`, ou hook.
- **Personnes et sociétés** : e-mails et téléphones en groupes déterministes partagés entre
  tables, noms, dates de naissance, SIRET/SIREN, IBAN, identifiants personnels.
- **Textes libres, fichiers, JSON** : commentaires (`empty` ou décision au cas par cas), noms
  de fichiers, champs JSON (`json` avec chemins et `others`).
- **Identifiants externes et clés étrangères** : `keep` ou même groupe des deux côtés.
- **Tables de référence** non personnelles : `keep`, après vérification.

Vérifiez la couverture jusqu'à obtenir `"ok": true` :

```powershell
docker compose run --rm anonymizer plan
docker compose run --rm anonymizer check
```

`check` (sans `--destination`) doit être entièrement `ok`, sauf `ban_index` tant que l'étape 6
n'est pas faite. La destination n'est pas contactée.

## 6. Référentiel BAN

Téléchargez les départements couverts par les adresses du CRM et leurs voisins (l'anneau peut
déborder d'un département), puis construisez l'index :

```powershell
docker compose run --rm anonymizer update-ban --departments <codes, ex. 69,01,38>
docker compose run --rm anonymizer build-ban-index
```

## 7. Dry-run (obligatoire en premier)

```powershell
docker compose run --rm anonymizer dry-run
docker compose run --rm anonymizer reports
```

Contrôlez dans le rapport : statut `success`, validations toutes `pass` (examinez chaque
`warn`), lignes traitées, transformations par stratégie, statistiques géographiques (aucun
`no_candidate`, distances dans l'anneau), avertissements (triggers et routines non copiés). Le
dump est supprimé, la destination n'est pas contactée.

## 8. Export et inspection du dump

```powershell
docker compose run --rm anonymizer export
```

Le dump est écrit dans `exports\union-diag-local\<run_id>-anonymized.sql.gz`. Inspectez-le
(Git Bash ou WSL) en recherchant des valeurs réelles que vous connaissez dans la base de
développement (votre e-mail, un nom de client, une adresse, un numéro de téléphone) :

```bash
zcat exports/union-diag-local/<run_id>-anonymized.sql.gz | grep -c -i '<valeur réelle connue>'
zcat exports/union-diag-local/<run_id>-anonymized.sql.gz | grep -o '[A-Za-z0-9._%+-]*@[A-Za-z0-9.-]*' | sort | uniq -c | sort -rn | head
```

Vérifiez aussi l'absence de `CREATE TRIGGER` et de `DEFINER=`. Le dump anonymisé reste une
donnée pseudonymisée : conservez-le localement et supprimez-le après usage.

## 9. Synchronisation (uniquement après accord explicite)

Ne passez à cette étape qu'après validation explicite des résultats des étapes 7 et 8.

```powershell
docker compose run --rm anonymizer check --destination
```

Relevez le `server_uuid` (ligne `destination_connection`) et le jeton (ligne
`sync_confirmation_token`, de la forme `crm_anonymized_test@xxxxxxxx`). Les lignes
`destination_allowlist` et `destination_sentinel` sont en échec à ce stade. La source et la
destination étant sur le même serveur, leur `server_uuid` est identique : c'est attendu (les
bases sont différentes). Renseignez `LOCAL_SERVER_UUID` dans `.env`, puis :

```powershell
docker compose run --rm anonymizer mark-destination --confirm crm_anonymized_test@xxxxxxxx
docker compose run --rm anonymizer check --destination
docker compose run --rm anonymizer sync --confirm crm_anonymized_test@xxxxxxxx
docker compose run --rm anonymizer validate
docker compose run --rm anonymizer reports
```

En cas de problème : `restore --list`, puis `restore --backup <id> --confirm …`.

## Ce qui reste interdit pendant ce test

- toute configuration pointant vers la production ou une base OVH ;
- l'activation de la planification (`schedule_enabled`, service `scheduler`) ;
- l'utilisation de la base de développement elle-même comme destination ;
- `strict_mode: false`.
