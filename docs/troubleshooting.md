# Dépannage

Chaque exécution `dry-run`/`export`/`sync` écrit un rapport (`reports/<run_id>.json`) même en
cas d'échec : consultez d'abord `reports <run_id>` (étape en échec, validations, erreurs).
Les erreurs inattendues (code 1) n'affichent que le type d'exception : relancez avec
`--log-level DEBUG` (option globale, avant la commande) pour obtenir la trace, dont les
littéraux sont masqués.

```bash
docker compose run --rm anonymizer --log-level DEBUG dry-run
```

## Configuration (code 2)

| Message | Cause et correction |
|---|---|
| `invalid configuration …: - <chemin>: Extra inputs are not permitted` | Clé inconnue ou mal orthographiée : corriger d'après [configuration.md](configuration.md) |
| `environment variable X is not set` | Placeholder `${X}` sans valeur : compléter `.env` ou utiliser `${X:-défaut}` |
| `set only one of password_env / password_file` | Souvent `workspace` : `password_env` vaut `WORKSPACE_DB_PASSWORD` par défaut ; écrire `password_env: null` |
| `source and destination must use distinct MySQL accounts` | Utiliser trois comptes distincts (source, destination, travail) |
| `configuration file not found: …` | Fichier de configuration ou de stratégies absent. `check`, `plan` et les commandes du workflow exigent le fichier de stratégies : le générer d'abord (`inspect`, `generate-strategy`) |
| `invalid strategy file …` / `empty/YAML-null column rule` | Écrire `"null"` entre guillemets ; corriger la clé signalée |
| `cannot read secret file for … password: /run/secrets/…` | Fichier absent ou illisible par l'UID 10001 (Linux) : voir [installation.md](installation.md#droits-des-fichiers-secrets) |
| `secrets must not contain line breaks or NUL characters` | Réécrire le fichier secret sans saut de ligne interne |
| `… exists (use --force to overwrite)` | `generate-strategy` : choisir un autre `--output` ou `--force` |
| `unknown custom transformer` / `unknown hook` / `cannot import plugin` | Module absent de `anonymization.plugins`, nom mal saisi, ou image non reconstruite après ajout du plugin |

`generate-strategy` écrit par défaut `reports/strategy-<project>.generated.yml` ; `--output`
doit viser un chemin inscriptible (`/data/reports/...`), jamais `/app/config` ni `/app/strategies`.

## Sécurité et couverture (code 3)

| Message | Correction |
|---|---|
| `strategy does not safely cover the schema: … decision required (strategy 'todo')` | Remplacer chaque `todo` ou colonne non couverte citée par une décision ; vérifier avec `plan` |
| `schema fingerprint differs from the strategy file` | Le schéma a changé : relire la stratégie (nouvelles colonnes, types), puis mettre à jour `schema_fingerprint` avec la valeur affichée par `plan`/`inspect` |
| `foreign-key column must be 'keep' or use the same deterministic group on both sides` | Aligner les deux côtés de la clé étrangère |
| `remote host … without TLS` / `TLS certificate verification disabled` | Activer `tls.enabled` et `tls.verify` (et `ca_file` si besoin) pour tout hôte distant ; à défaut, décision explicite `safety.allow_insecure_remote: true` |
| `source account has write privileges on …` | Utiliser un compte `SELECT`, `SHOW VIEW` uniquement |
| `views referencing other databases are not allowed` | Exclure/supprimer la vue dans la source ou passer `objects.views: skip` |
| `destination … is not listed in safety.allowed_destinations` | Ajouter l'entrée (hôte, port et base identiques à `destination`) |
| `sync requires safety.allowed_destinations[].server_uuid` | Lire le `server_uuid` avec `check --destination` et l'épingler |
| `destination server_uuid mismatch` | Mauvais serveur ou alias DNS : vérifier l'hôte avant toute autre action ; mettre à jour le pin seulement après changement d'instance volontaire |
| `… is not marked as an anonymizer target (table _dba_target missing)` | Exécuter une fois `mark-destination --confirm …` sur la bonne base |
| `destination sentinel mismatch` | La sentinelle contient un autre `<project>:<base>` (projet renommé ou base d'un autre projet) : vérifier, puis remarquer la base |
| `sync requires --confirm <base>@<uuid8>` | Recopier le jeton affiché (ligne `sync_confirmation_token` de `check --destination`) |
| `scheduled sync requested but sync.schedule_enabled is false` | Activer `sync.schedule_enabled` ou ne pas utiliser `--scheduled` |
| `previous publication … ended in state …: the destination state is uncertain` | Vérifier la destination puis `restore --backup <id> --confirm …`, ou, si elle est correcte, `cleanup --acknowledge-publication` |
| `source tables changed during the run` | `verify_source_unchanged: true` sur une source active : arrêter les écritures ou désactiver l'option |
| `not enough free space in …` | Libérer de l'espace dans `backups/` ou réduire `retention_count` |
| `dump line N: forbidden statement …` | Le flux contient un objet non autorisé (trigger, routine, `USE`…) : cas d'une source dump non issue de `mysqldump` standard ; régénérer le dump avec `--skip-triggers --skip-routines --skip-events` |

`check` renvoie le code 3 si au moins une ligne est en `fail`.

## Validation (code 4)

| Message | Correction |
|---|---|
| `blocking validation failed: original_values:<table>.<col>` | Des lignes ont gardé leur valeur : stratégie inadaptée (`custom` renvoyant la valeur, `faker` avec peu de valeurs possibles) ; voir le détail dans le rapport |
| `… sensitive_scan` | Une colonne conservée contient des e-mails, téléphones ou IBAN : lui donner une stratégie, ou ajouter un domaine fictif à `allowed_email_domains` |
| `policies_applied` | Une condition `where` ou un hook a réintroduit des valeurs |
| `unable to generate a unique value after 50 attempts` | Espace de sortie trop petit (colonne courte, `hex` court) : agrandir `length` ou changer de `kind` |
| `address set …: not enough donut candidates` | Zone peu dense ou départements BAN manquants : télécharger les départements voisins, ajuster l'anneau ou `on_failure` ([geographic-masking.md](geographic-masking.md)) |
| `address set …: an address has no coordinates and could not be geocoded locally` | Adresse incomplète ou ambiguë : vérifier que le département est indexé ; sinon `on_missing_coordinates: nullify` si acceptable |
| `same_department requested but the department is unknown` | Mapper `insee`, `postcode` ou `department` dans le jeu d'adresses |
| `cannot nullify NOT NULL column` | `nullify` impossible sur ce jeu : choisir une autre politique |
| `invalid JSON document found` | Documents JSON invalides : `invalid_json: null` ou `empty_object` si acceptable |

## Verrou (code 5)

`another execution is running (lock held by: …)` : une autre commande (y compris le
planificateur) est en cours. Le verrou est libéré par le noyau à la fin du processus : un
verrou périmé n'est pas possible ; attendez la fin de l'autre exécution.

## Publication (codes 6 et 7)

- **6** : la publication a échoué et la destination a été restaurée. Corriger la cause (droit
  manquant, espace, contrôle post-import) puis relancer `sync`.
- **7** : la restauration automatique a aussi échoué (ou était impossible : sauvegarde
  désactivée, `auto_restore_on_failure: false`). Ne relancez pas `sync` : restaurez
  manuellement (`restore --backup <id> --confirm …`, ou procédure
  [chiffrée](installation.md#restauration)), vérifiez, puis acquittez si nécessaire.

## Erreurs d'exécution (code 1)

| Symptôme | Correction |
|---|---|
| `cannot connect to … (errno 1045)` | Mot de passe ou hôte autorisé du compte : vérifier le fichier secret (pas de BOM, pas d'espace) et l'hôte `'%'`/passerelle Docker |
| `errno 2003` vers `host.docker.internal` | MySQL n'écoute pas sur une interface joignable ou pare-feu : voir [installation.md](installation.md#accéder-à-un-mysql-installé-sur-lhôte-windows) |
| `unexpected error: BanIndexError` | Index BAN absent, invalide ou d'une ancienne version : `update-ban` puis `build-ban-index` (`check` affiche `ban_index`) |
| `unexpected error: BanDownloadError` / `ValueError` sur `update-ban` | Code de département invalide (`20` → `2A,2B`), réseau, fichier corrompu : relancer |
| `pynonymizer failed (exit N): …` | Relancer avec `--log-level DEBUG` : les lignes d'erreur de Pynonymizer sont journalisées avec littéraux masqués |
| `mysql … failed (exit N): MySQL error 1114 …` (table pleine) | `tmpfs` de la base de travail trop petit : augmenter `WORKSPACE_TMPFS_SIZE` |
| `… timeout after Ns` | Augmenter `sync.step_timeout_s` ou `pynonymizer.timeout_s` |
| `missing MySQL client binaries` / comportements incohérents après mise à jour | Image incomplète ou cache de construction corrompu : `docker compose build --no-cache` (au besoin `docker builder prune`) |

## Git Bash (Windows)

Git Bash convertit les arguments commençant par `/` en chemins Windows
(`/data/demo-ban` devient `C:/Program Files/Git/data/demo-ban`). Symptômes : fichier ou
répertoire introuvable dans le conteneur. Préfixez la commande :

```bash
MSYS_NO_PATHCONV=1 docker compose run --rm anonymizer build-ban-index --source-dir /data/datasets/ban/raw
```

## Secrets sous Windows

Windows PowerShell 5.1 (`Set-Content`, `Out-File`, `>`) peut écrire un BOM ou de l'UTF-16 : le
mot de passe lu est alors faux (erreur 1045). Écrivez les secrets avec :

```powershell
[System.IO.File]::WriteAllText("$PWD\secrets\source_db_password.txt", "motdepasse")
```

Un retour à la ligne final est toléré (il est retiré à la lecture).
