# DB Anonymizer

Outil en ligne de commande (Python 3.12, Docker) qui copie une base MySQL **source** vers une
base MySQL **destination** en passant obligatoirement par une base de **travail** isolée, dans
laquelle les données sont anonymisées puis validées avant toute publication.

- Stratégies standards (`null`, `empty`, `fixed`, `faker`, `truncate`, `delete`) appliquées par
  Pynonymizer ; correspondances déterministes HMAC cohérentes entre tables, champs JSON et
  transformations personnalisées appliqués en Python.
- Géomasquage « donut » des adresses à partir d'un référentiel BAN local (aucun géocodage externe).
- Modes `dry-run` (rien n'est conservé ni publié), `export` (dump anonymisé) et `sync`
  (sauvegarde de la destination, publication, restauration automatique en cas d'échec).
- Contrôles de sécurité de la cible, validation bloquante, rapports sans valeurs de données.

Architecture et décisions : [docs/architecture.md](docs/architecture.md).

## Sommaire

1. [Cloner le dépôt](#1-cloner-le-dépôt)
2. [Variables d'environnement et secrets](#2-variables-denvironnement-et-secrets)
3. [Construire les images](#3-construire-les-images)
4. [Lancer la démonstration](#4-lancer-la-démonstration)
5. [Analyser une base](#5-analyser-une-base)
6. [Générer un fichier de stratégies](#6-générer-un-fichier-de-stratégies)
7. [Télécharger les données BAN](#7-télécharger-les-données-ban)
8. [Dry-run](#8-dry-run)
9. [Export anonymisé](#9-export-anonymisé)
10. [Synchroniser une destination](#10-synchroniser-une-destination)
11. [Consulter les rapports](#11-consulter-les-rapports)
12. [Restaurer une sauvegarde](#12-restaurer-une-sauvegarde)
13. [Stratégie ou hook personnalisé](#13-stratégie-ou-hook-personnalisé)
14. [Exécution planifiée](#14-exécution-planifiée)

Toutes les commandes s'exécutent depuis la racine du dépôt. Les exemples sont donnés pour
**Windows PowerShell** et **Linux Bash**. Le conteneur lit les chemins `/data/...` et
`/app/...` : sous **Git Bash** (Windows), préfixez les commandes qui contiennent de tels chemins
par `MSYS_NO_PATHCONV=1` (sinon Git Bash les convertit en chemins Windows).

## 1. Cloner le dépôt

```bash
git clone <url-du-depot> db-anonymizer
cd db-anonymizer
```

Prérequis : Docker (Docker Desktop sous Windows) avec Compose v2. Python n'est nécessaire sur
l'hôte que pour exécuter les tests (voir [docs/installation.md](docs/installation.md)).

## 2. Variables d'environnement et secrets

Les valeurs non secrètes (hôtes, noms de base, `server_uuid` épinglé, fichier de configuration
utilisé, tailles des `tmpfs`) sont lues dans `.env`, créé à partir de `.env.example` :

```powershell
Copy-Item .env.example .env
Copy-Item config\example.yml config\config.yml
.\scripts\init-secrets.ps1
```

```bash
cp .env.example .env
cp config/example.yml config/config.yml
./scripts/init-secrets.sh
```

`init-secrets` crée dans `secrets/` (jamais versionné, voir [secrets/README.md](secrets/README.md))
des mots de passe aléatoires pour la base de travail et deux fichiers **vides** à compléter :
`source_db_password.txt` (compte lecture seule de la source) et `destination_db_password.txt`
(compte limité à la base destination). Un fichier par secret, sans retour à la ligne final.

Les mots de passe ne figurent jamais dans le YAML : la configuration référence
`password_file` (secret Docker) ou `password_env` (nom d'une variable). Les placeholders
`${VAR}` et `${VAR:-défaut}` de la configuration sont remplacés par les variables de `.env`.
Variables utilisées par `docker-compose.yml` : `DBA_CONFIG_FILE` (nom du fichier dans
`config/`, `config.yml` par défaut), `DBA_VERSION`, `DBA_TMP_SIZE`, `WORKSPACE_TMPFS_SIZE`,
`WORKSPACE_TMPDIR_SIZE`, `WORKSPACE_BUFFER_POOL`, `WORKSPACE_MYSQL_IMAGE`, `DBA_SCHEDULE`.
Détail de chaque clé : [docs/configuration.md](docs/configuration.md).

**MySQL installé sur la machine hôte** (Windows ou conteneur publiant le port 3306) : depuis un
conteneur, utilisez l'hôte `host.docker.internal` (intégré à Docker Desktop ; déclaré via
`host-gateway` dans `docker-compose.yml` pour Linux).

## 3. Construire les images

```bash
docker build --target runtime -t db-anonymizer:0.1.0 .
# ou, équivalent via Compose :
docker compose build
```

L'image `scheduler` (facultative) se construit avec
`docker compose --profile scheduler build scheduler`.

## 4. Lancer la démonstration

La démonstration utilise uniquement des données fictives (`docker-compose.demo.yml` : source,
destination « préproduction » et base de travail jetables, BAN synthétique).

```powershell
.\scripts\demo.ps1
```

```bash
./scripts/demo.sh
```

Étapes exécutées par le script, reproductibles une par une :

```bash
export MSYS_NO_PATHCONV=1   # Git Bash uniquement
docker compose -f docker-compose.demo.yml up -d --wait demo-source demo-destination workspace-db
# server_uuid de la destination de démonstration (épinglé via DEMO_DEST_SERVER_UUID)
export DEMO_DEST_SERVER_UUID="$(docker compose -f docker-compose.demo.yml exec -T demo-destination \
  sh -c 'MYSQL_PWD="$(cat /run/secrets/demo_root_password)" mysql -uroot -N -e "SELECT @@server_uuid"' | tr -d '\r')"
TOKEN="crm_preprod@${DEMO_DEST_SERVER_UUID:0:8}"
D="docker compose -f docker-compose.demo.yml run --rm -T anonymizer"
$D build-ban-index --source-dir /data/demo-ban
$D inspect
$D dry-run
$D export
$D mark-destination --confirm "$TOKEN"
$D check --destination
$D sync --confirm "$TOKEN"
$D validate
$D reports
docker compose -f docker-compose.demo.yml down -v    # arrêt et suppression
```

## 5. Analyser une base

Toutes les commandes suivantes utilisent la pile de base (`docker-compose.yml`) et la
configuration `config/${DBA_CONFIG_FILE}`.

```bash
docker compose run --rm anonymizer inspect
```

`inspect` lit uniquement les métadonnées (`INFORMATION_SCHEMA`), jamais les lignes. Il affiche
le nombre de tables, vues, colonnes, triggers, l'empreinte du schéma, les colonnes sensibles
candidates et les décisions requises, et écrit `reports/schema-<project>.json`.

## 6. Générer un fichier de stratégies

```bash
MSYS_NO_PATHCONV=1 docker compose run --rm anonymizer generate-strategy --output /data/reports/my-app.generated.yml
```

Le brouillon est écrit dans `reports/` (par défaut `reports/strategy-<project>.generated.yml` ;
les montages `config/` et `strategies/` sont en lecture seule dans le conteneur). Copiez-le
dans `strategies/`, relisez **chaque** entrée et remplacez chaque `todo` par une décision
explicite, puis référencez-le dans `anonymization.strategy_file`. En mode strict, un seul `todo`
bloque toute exécution. Vérification sans export : `docker compose run --rm anonymizer plan`.
Guide complet : [docs/strategies.md](docs/strategies.md).

## 7. Télécharger les données BAN

Nécessaire uniquement si la stratégie déclare des `address_sets`.

```bash
docker compose run --rm anonymizer update-ban --departments 69,01,38
docker compose run --rm anonymizer build-ban-index
```

Les fichiers sont stockés dans `datasets/ban/raw/` (manifeste avec ETag, Last-Modified,
SHA-256) et l'index dans `datasets/ban/ban-index.sqlite`. Voir
[docs/geographic-masking.md](docs/geographic-masking.md).

## 8. Dry-run

```bash
docker compose run --rm anonymizer dry-run
```

Workflow complet (export de la source, anonymisation, validation, dump anonymisé) : le dump est
produit dans un `tmpfs` puis supprimé. La destination n'est jamais contactée et son secret
n'est jamais lu. `--keep-workspace` conserve la base de travail pour le débogage.

## 9. Export anonymisé

```bash
docker compose run --rm anonymizer export
```

Produit `exports/<project>/<run_id>-anonymized.sql.gz` (les `export.keep_count` plus récents
sont conservés). La destination n'est pas contactée.

## 10. Synchroniser une destination

Préparation, **une seule fois** par destination :

1. Déclarez la destination dans `safety.allowed_destinations` (hôte, port, base).
2. Lisez son identité : `docker compose run --rm anonymizer check --destination`. La ligne
   `destination_connection` affiche le `server_uuid`, la ligne `sync_confirmation_token` le
   jeton `<base>@<8 premiers caractères du server_uuid>`. À ce stade, `destination_allowlist`
   et `destination_sentinel` sont en échec : c'est attendu.
3. Épinglez le `server_uuid` dans la configuration (par exemple `DEST_DB_SERVER_UUID` dans
   `.env` pour `config/example.yml`).
4. Marquez la destination (création de la table sentinelle `_dba_target`) :

```bash
docker compose run --rm anonymizer mark-destination --confirm preprod_db@1a2b3c4d
docker compose run --rm anonymizer check --destination     # toutes les lignes doivent être ok
```

Synchronisation (dans une fenêtre de maintenance : application de destination arrêtée) :

```bash
docker compose run --rm anonymizer sync --confirm preprod_db@1a2b3c4d
docker compose run --rm anonymizer validate
```

`sync` sauvegarde la destination, la vide (sauf la sentinelle et
`sync.preserve_destination_tables`), importe le dump anonymisé, contrôle le résultat et
restaure automatiquement la sauvegarde en cas d'échec. Voir [docs/security.md](docs/security.md).

## 11. Consulter les rapports

```bash
docker compose run --rm anonymizer reports                       # liste
docker compose run --rm anonymizer reports 20261203T101500Z-a1b2c3
docker compose run --rm anonymizer reports 20261203T101500Z-a1b2c3 --json
```

Chaque exécution `dry-run` / `export` / `sync` écrit `reports/<run_id>.json` : durées par
étape, tables et lignes traitées, transformations par stratégie, statistiques géographiques,
résultats de validation, avertissements, erreurs, versions des composants et du référentiel
BAN. Les rapports ne contiennent aucune valeur de données.

## 12. Restaurer une sauvegarde

```bash
docker compose run --rm anonymizer restore --list
docker compose run --rm anonymizer restore --backup <backup_id> --confirm preprod_db@1a2b3c4d
```

Les sauvegardes chiffrées avec `age` doivent être déchiffrées et restaurées manuellement :
[docs/installation.md#restauration](docs/installation.md#restauration).

## 13. Stratégie ou hook personnalisé

Le code personnalisé est du code de confiance, livré dans l'image : un module du paquet
`plugins/db_anonymizer_plugins/` (exemple : `demo.py`).

```python
# plugins/db_anonymizer_plugins/my_app.py
from db_anonymizer.anonymizers.custom import HookContext, register_hook, register_transformer

@register_transformer("my_app.reference")
def reference(value, ctx, *, prefix="REF"):
    if value is None:
        return None
    return f"{prefix}-{ctx.registry.get('reference').map(str(value))[:10]}"  # groupe déclaré

@register_hook("my_app.disable_webhooks")
def disable_webhooks(ctx: HookContext) -> None:
    ctx.db.execute("UPDATE webhooks SET enabled = 0, url = NULL")
    ctx.note("webhooks disabled")
```

```yaml
# configuration
anonymization:
  plugins: [db_anonymizer_plugins.my_app]
hooks:
  post_anonymize: [my_app.disable_webhooks]
# fichier de stratégies
groups:
  reference: {kind: hex, length: 12}
tables:
  orders:
    columns:
      ref: {strategy: custom, function: my_app.reference, args: {prefix: CMD}}
```

Reconstruisez ensuite l'image (`docker compose build`). Détails :
[docs/strategies.md](docs/strategies.md#transformations-personnalisées-et-hooks).

## 14. Exécution planifiée

Désactivée par défaut. Trois conditions cumulatives :

1. `sync.schedule_enabled: true` dans la configuration (sinon `sync --scheduled` est refusé) ;
2. `DBA_SCHEDULE` (expression CRON, par exemple `0 3 * * 0`) dans `.env` ;
3. démarrage du service `scheduler` :

```bash
docker compose --profile scheduler build scheduler
docker compose --profile scheduler up -d scheduler
```

Le service exécute `db-anonymizer --log-format json sync --scheduled` avec Supercronic, sans
socket Docker. Une exécution planifiée n'a pas besoin de `--confirm`, mais tous les autres
contrôles (liste blanche, `server_uuid`, sentinelle, journal de publication) s'appliquent.
Alternative par timer systemd : [docs/installation.md](docs/installation.md).

## Commandes

Options globales (avant la commande) : `--log-level DEBUG|INFO|WARNING`, `--log-format text|json`.
Chaque commande accepte `--config/-c` (par défaut `$DBA_CONFIG`, fixé par Compose à
`/app/config/${DBA_CONFIG_FILE}`).

| Commande | Options | Rôle |
|---|---|---|
| `check` | `--destination` | Vérifie configuration, connexions, droits, sécurité (non destructif). Lit le secret destination seulement avec `--destination`. |
| `inspect` | `--output` | Analyse les métadonnées du schéma source. |
| `generate-strategy` | `--output`, `--force` | Brouillon de stratégies (relecture humaine obligatoire). |
| `plan` | | Couverture, empreinte et estimations, sans export. |
| `update-ban` | `--departments 69,01` | Télécharge les CSV BAN départementaux. |
| `build-ban-index` | `--source-dir` | Construit l'index SQLite R*Tree. |
| `dry-run` | `--keep-workspace` | Workflow complet sans destination ; dump supprimé. |
| `export` | | Dump anonymisé dans `exports/`. |
| `sync` | `--confirm`, `--scheduled` | Sauvegarde, publication, contrôles, restauration auto. |
| `validate` | | Contrôles en lecture de la destination. |
| `mark-destination` | `--confirm` | Crée la table sentinelle `_dba_target`. |
| `restore` | `--list`, `--backup`, `--confirm` | Restauration protégée d'une sauvegarde. |
| `reports` | `[RUN_ID]`, `--json` | Liste ou affiche les rapports. |
| `cleanup` | `--acknowledge-publication` | Supprime les fichiers temporaires et bases de travail orphelines ; acquitte un journal de publication. |

## Codes de retour

| Code | Signification |
|---|---|
| 0 | Succès |
| 1 | Erreur inattendue (détails avec `--log-level DEBUG`) |
| 2 | Configuration invalide ou mauvais usage |
| 3 | Contrôle de sécurité bloquant (couverture, identité de la destination, jeton, TLS, compte source…) |
| 4 | Validation des données échouée : rien n'a été publié |
| 5 | Une autre exécution est en cours (verrou) |
| 6 | Échec de publication, destination restaurée depuis sa sauvegarde |
| 7 | Échec de publication **et** de la restauration : intervention manuelle requise |
| 130 | Interruption (SIGINT/SIGTERM) |

## Limites et avertissements

- L'outil **ne garantit pas la conformité RGPD**. Les données produites doivent être considérées
  comme **pseudonymisées** tant qu'une analyse de risque de réidentification n'a pas été menée.
- Le géomasquage (500 m – 5 km par défaut) réduit le risque de réidentification mais ne
  garantit pas l'irréversibilité, en particulier en zone peu dense.
- La détection heuristique des données sensibles est un complément, jamais une garantie : la
  relecture humaine du fichier de stratégies est obligatoire.
- Modifier les données ne suffit pas à empêcher les envois externes : l'application de
  destination doit bloquer e-mails, SMS et webhooks (voir [docs/security.md](docs/security.md)).
- Aucun effacement physique sécurisé n'est garanti (SSD, couches Docker, swap).
- La publication est directe : la destination est incohérente pendant l'import.

## Documentation

| Document | Contenu |
|---|---|
| [docs/installation.md](docs/installation.md) | Prérequis, Windows, VPS Linux, restauration, mises à jour |
| [docs/configuration.md](docs/configuration.md) | Référence de la configuration d'exécution |
| [docs/strategies.md](docs/strategies.md) | Fichier de stratégies, cohérence, validation |
| [docs/geographic-masking.md](docs/geographic-masking.md) | BAN, index, Donut Masking |
| [docs/security.md](docs/security.md) | Modèle de menace, protections, limites |
| [docs/mysql-ovh.md](docs/mysql-ovh.md) | OVH Web Cloud Databases |
| [docs/testing.md](docs/testing.md) | Tests et CI |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Erreurs fréquentes |
| [docs/premier-test-base-locale.md](docs/premier-test-base-locale.md) | Premier test sur la base de développement locale |
| [docs/architecture.md](docs/architecture.md) | Architecture et décisions |
| [CHANGELOG.md](CHANGELOG.md) | Historique des versions |
