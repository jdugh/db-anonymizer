# Configuration d'exécution

La configuration d'exécution (connexions, sécurité, paramètres) est un fichier YAML distinct du
fichier de stratégies ([strategies.md](strategies.md)). Exemples : `config/example.yml`,
`config/demo.yml`, `config/local-dev.example.yml`.

Le fichier utilisé est donné par `--config/-c` ou la variable `DBA_CONFIG` ; avec Compose,
`DBA_CONFIG=/app/config/${DBA_CONFIG_FILE:-config.yml}`.

## Règles générales

- **Les clés inconnues sont refusées** à tous les niveaux (une faute de frappe est une erreur,
  code 2). Le message indique le chemin de la clé fautive.
- Les chemins relatifs (`strategy_file`, `mapping.key_file`, `ban_dir`, chemin d'un dump
  source, fichier de destinataires `age`) sont résolus par rapport au **répertoire du fichier de
  configuration** (`/app/config` dans le conteneur). La clé `base_dir` est réservée.
- Les comptes MySQL de la source, de la destination et de la base de travail doivent être
  **distincts** (`username` différents).

### Placeholders

`${VAR}` et `${VAR:-défaut}` sont remplacés par les variables d'environnement dans toutes les
chaînes. Une variable absente ou vide sans valeur par défaut est une erreur. Avec Compose, les
variables proviennent de `.env` (chargé par `env_file`). N'utilisez jamais de placeholder pour
un mot de passe : utilisez `password_file` ou `password_env`.

### Secrets

| Clé | Usage |
|---|---|
| `password_file` | Chemin d'un fichier secret, en pratique un secret Docker monté dans `/run/secrets/` (recommandé) |
| `password_env` | Nom d'une variable d'environnement contenant le mot de passe |

Une seule des deux par connexion. Attention : `workspace.password_env` vaut
`WORKSPACE_DB_PASSWORD` par défaut ; pour utiliser `password_file`, écrivez explicitement
`password_env: null` (comme dans les exemples). Les secrets sont enregistrés auprès du
masqueur de logs et transmis aux clients MySQL uniquement via un fichier d'options `0600`.

## Racine

| Clé | Type | Défaut | Signification |
|---|---|---|---|
| `version` | `1` | requis | Version du format |
| `project` | chaîne `[a-z0-9][a-z0-9-_]{0,62}` | requis | Nom du projet : sous-répertoires de `exports/` et `backups/`, identifiant de la sentinelle |
| `source` | objet | requis | Connexion MySQL (`type: mysql`) ou dump (`type: dump`) |
| `destination` | objet | aucune | Connexion MySQL ; requise pour `sync`, `validate`, `restore`, `mark-destination` |
| `workspace`, `paths`, `anonymization`, `objects`, `validation`, `safety`, `backup`, `export`, `sync`, `hooks`, `logging` | objets | voir ci-dessous | |

## `source` et `destination` (connexion MySQL)

| Clé | Type | Défaut | Signification |
|---|---|---|---|
| `type` | `mysql` | `mysql` | |
| `host` | chaîne | requis | Hôte (nom DNS, IP, nom de service Docker, `host.docker.internal`) |
| `port` | entier 1–65535 | `3306` | |
| `database` | identifiant `[A-Za-z0-9_$-]{1,64}` | requis | Base |
| `username` | identifiant | requis | Compte (source : lecture seule ; destination : limité à la base) |
| `password_env` / `password_file` | chaîne / chemin | aucun | Voir [Secrets](#secrets) |
| `tls` | objet | désactivé | Voir [TLS](#tls) |
| `connect_timeout_s` | entier 1–300 | `10` | Délai de connexion |
| `read_timeout_s` | entier ≥ 1 | `600` | Délai de lecture/écriture des requêtes |
| `connect_retries` | entier 0–10 | `3` | Nouvelles tentatives sur erreurs de connexion transitoires (attente exponentielle, 15 s max) |

### Source de type dump

```yaml
source:
  type: dump
  path: /data/datasets/dumps/app.sql.gz   # doit se trouver sous paths.datasets_dir
```

Le fichier est restauré dans la base de
travail à travers le filtre SQL ; les tables `exclude` sont supprimées juste après. Le fichier
est sous la responsabilité de l'opérateur (voir [security.md](security.md)).

### TLS

| Clé | Type | Défaut | Signification |
|---|---|---|---|
| `tls.enabled` | booléen | `false` | Active TLS |
| `tls.verify` | booléen | `true` | Vérifie le certificat et le nom d'hôte (`VERIFY_IDENTITY`) |
| `tls.ca_file` | chemin | aucun | Autorité de certification (par exemple `/app/config/ca.pem`) |
| `tls.cert_file`, `tls.key_file` | chemins | aucun | Certificat client ; à définir ensemble |

En mode strict (`anonymization.strict_mode: true`), un hôte **distant** sans `tls.enabled` ou
avec `tls.verify: false` est refusé (code 3). Sont considérés comme locaux : `localhost`,
`host.docker.internal`, les adresses de bouclage et les noms sans point (services Docker).

## `workspace`

| Clé | Défaut | Signification |
|---|---|---|
| `host` / `port` | `workspace-db` / `3306` | Serveur de travail (dédié, jamais la source ni la destination) |
| `username` | `anonymizer` | Compte créé par `docker/workspace-init` (droits sur les bases `anon_%` uniquement) |
| `password_env` / `password_file` | `WORKSPACE_DB_PASSWORD` / aucun | Voir [Secrets](#secrets) |
| `database_prefix` | `anon_` | Préfixe des bases de travail (`[a-z][a-z0-9_]{1,20}`) ; doit correspondre aux droits du compte |
| `cleanup` | `true` | Supprime la base de travail en fin d'exécution |
| `connect_timeout_s` / `read_timeout_s` / `connect_retries` | `10` / `3600` / `10` | |

## `paths`

Chemins dans le conteneur : `workspace_dir` (`/data/workspace` : verrou, journal de
publication, registre des bases de travail, `tmp/` en `tmpfs`), `exports_dir`
(`/data/exports`), `backups_dir` (`/data/backups`), `reports_dir` (`/data/reports`),
`datasets_dir` (`/data/datasets`). Ils correspondent aux montages de `docker-compose.yml`.

## `anonymization`

| Clé | Défaut | Signification |
|---|---|---|
| `strict_mode` | `true` | Toute table/colonne non catégorisée (`todo`) ou une empreinte de schéma différente bloquent l'exécution (le TLS est régi par `safety.allow_insecure_remote`) |
| `locale` | `fr_FR` | Locale Faker (le fichier de stratégies peut la surcharger) |
| `strategy_file` | requis | Fichier de stratégies |
| `mapping.scope` | `run` | `run` : clé HMAC aléatoire par exécution ; `persistent` : clé lue dans un secret |
| `mapping.key_env` / `mapping.key_file` | aucun | Uniquement avec `scope: persistent` (l'un des deux requis, ≥ 32 caractères) |
| `pynonymizer.seed_rows` | `150` (10–100 000) | Taille de la table de valeurs Faker de Pynonymizer |
| `pynonymizer.timeout_s` | `3600` | Délai maximal de Pynonymizer |
| `plugins` | `[]` | Modules de confiance `db_anonymizer_plugins.<module>` à charger |
| `geographic` | voir ci-dessous | Paramètres par défaut du géomasquage |

`mapping.scope: persistent` produit des pseudonymes stables entre exécutions : c'est de la
pseudonymisation, avec une clé à protéger comme une donnée personnelle (voir
[strategies.md](strategies.md#clé-hmac-par-exécution-ou-persistante)).

### `anonymization.geographic`

| Clé | Défaut | Signification |
|---|---|---|
| `enabled` | `false` | Active le géomasquage : obligatoire (`true`) dès que la stratégie déclare des `address_sets`, sinon erreur de configuration ; `check` vérifie alors l'index BAN |
| `ban_dir` | `<datasets_dir>/ban` | Répertoire BAN (`raw/` et `ban-index.sqlite`) |
| `min_distance_m` / `max_distance_m` | `500` / `5000` | Anneau du Donut ; `max` > `min` |
| `same_department` / `same_city` / `same_postcode` | `true` / `false` / `false` | Contraintes sur l'adresse de remplacement |
| `min_candidates` | `20` | Nombre minimal de candidats dans l'anneau |
| `exclude_same_street` | `true` | Exclut les adresses portant le même nom de voie |
| `on_failure` | `abort` | `abort`, `expand_radius`, `city_centroid`, `nullify` |
| `max_expansions` | `2` (0–5) | Agrandissements de l'anneau pour `expand_radius` |
| `expansion_factor` | `2.0` (> 1) | Facteur d'agrandissement du rayon maximal |
| `on_missing_coordinates` | `geocode` | `geocode` (BAN locale), `abort`, `nullify` |

Détails : [geographic-masking.md](geographic-masking.md).

## `objects`

| Clé | Valeurs | Défaut | Effet |
|---|---|---|---|
| `views` | `import`, `skip` | `import` | Vues recopiées avec `DEFINER` retiré et `SQL SECURITY INVOKER` |
| `triggers` | `skip` | `skip` | Seule valeur admise : les triggers de la source ne sont jamais copiés (`--skip-triggers`) |
| `routines` / `events` | `skip` | `skip` | Jamais copiés |

## `validation`

| Clé | Défaut | Contrôle |
|---|---|---|
| `check_schema` | `true` | Tables et colonnes attendues |
| `check_row_counts` | `true` | Nombre de lignes (0 pour `truncate`/`delete`) |
| `check_foreign_keys` | `true` | Absence de lignes orphelines |
| `check_unique_constraints` | `true` | Absence de doublons |
| `check_not_null` | `true` | Absence de `NULL` dans les colonnes `NOT NULL` |
| `check_original_values` | `true` | Valeurs d'origine encore présentes (empreintes HMAC par ligne) |
| `verify_source_unchanged` | `false` | `CHECKSUM TABLE … EXTENDED` de la source avant/après ; vérifié après l'export et **avant** toute publication ; échec (code 3) si une table a changé, destination intacte. Réservé aux sources figées |
| `sensitive_scan.enabled` / `blocking` | `true` / `true` | Recherche heuristique d'e-mails, téléphones, IBAN dans les colonnes conservées |
| `sensitive_scan.sample_rows` | `1000` | Lignes examinées par colonne |
| `sensitive_scan.allowed_email_domains` | `[example.invalid]` | Domaines ignorés |

## `safety`

| Clé | Défaut | Signification |
|---|---|---|
| `allowed_destinations` | `[]` | Liste de `{host, port (3306), database, server_uuid}` ; la destination doit y figurer, `server_uuid` obligatoire pour `sync`, `mark-destination`, `restore` |
| `deny_destination_patterns` | voir ci-dessous | Expressions régulières refusées pour le nom de la base destination (insensibles à la casse) |
| `require_readonly_source` | `true` | Refuse un compte source disposant de droits d'écriture sur la base |
| `allow_insecure_remote` | `false` | Autorise un hôte distant sans TLS vérifié (avertissement au lieu d'un refus, code 3). À réserver à un fournisseur sans TLS vérifiable, après analyse du risque |
| `forbidden_server_uuids` | `[]` | Serveurs qui ne peuvent jamais être une destination (par exemple la production) |

Motifs par défaut : `(^|[_\-])(prod|production|prd|live)([_\-]|$)` et
`^(mysql|sys|information_schema|performance_schema)$`. Remplacer la liste supprime ces motifs :
recopiez-les si vous en ajoutez. Le `server_uuid` se lit avec `check --destination`.

## `backup`

| Clé | Défaut | Signification |
|---|---|---|
| `enabled` | `true` | Sauvegarde de la destination avant publication ; sans sauvegarde, aucun retour arrière automatique n'est possible (code 7 en cas d'échec) |
| `retention_count` | `5` (1–100) | Sauvegardes conservées par projet |
| `encryption` | `none` | `age` : chiffrement vers des destinataires publics |
| `age_recipients_file` | aucun | Requis avec `age` |
| `min_free_space_factor` | `3.0` | Espace libre requis = taille estimée de la destination × facteur |

## `export`

| Clé | Défaut | Signification |
|---|---|---|
| `keep_count` | `3` (1–100) | Dumps anonymisés conservés dans `exports/<project>/` |

## `sync`

| Clé | Défaut | Signification |
|---|---|---|
| `publish_mode` | `direct` | Seul mode disponible en V1 |
| `preserve_destination_tables` | `[]` | Tables de la destination jamais supprimées ni écrasées (exclues du dump publié) |
| `auto_restore_on_failure` | `true` | Restauration automatique de la sauvegarde si l'import ou les contrôles échouent |
| `schedule_enabled` | `false` | Autorise `sync --scheduled` |
| `step_timeout_s` | `7200` (≥ 60) | Délai maximal des étapes d'export, d'import, de sauvegarde et de restauration |

## `hooks`

Listes de noms de hooks enregistrés (`register_hook`), exécutés dans l'ordre :

| Phase | Moment | Base accessible (`ctx.db`) |
|---|---|---|
| `pre_anonymize` | Après chargement, avant anonymisation | Travail |
| `post_anonymize` | Après stratégies et géomasquage | Travail |
| `pre_export` | Avant validation et export | Travail |
| `post_publish` | Après publication réussie (`sync`) | Destination |

Hook intégré : `builtin.drop_temporary_artifacts`. Les autres proviennent des modules de
`anonymization.plugins`.

## `logging`

| Clé | Défaut | Valeurs |
|---|---|---|
| `level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `format` | `text` | `text`, `json` |

Les options globales `--log-level` et `--log-format` ont priorité. Les logs ne contiennent que
des identifiants (tables, colonnes, compteurs, durées) ; voir [security.md](security.md).
