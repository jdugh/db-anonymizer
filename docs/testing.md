# Tests

Toutes les données de test sont fictives. Aucun test ne dépend d'OVH ni d'Internet.

## Organisation

| Répertoire | Contenu | Dépendances |
|---|---|---|
| `tests/unit/` | Configuration, stratégies, couverture, moteur déterministe, JSON, plan Pynonymizer, filtre SQL, sécurité, verrou et publication, secrets et logs, absence de données dans les erreurs, rapports, génération de stratégie | Python uniquement |
| `tests/unit/geographic/` | Téléchargement BAN (réponses simulées), index R*Tree, géocodeur local, Donut, métriques, calculs géodésiques et régions | Python + BAN synthétique |
| `tests/e2e/` | Workflow complet sur la pile de démonstration | Docker |
| `tests/fixtures/ban/` | Fichiers BAN synthétiques `adresses-69.csv.gz`, `adresses-01.csv.gz` | |

Le marqueur `integration` est déclaré dans `pyproject.toml` mais aucun test ne l'utilise en V1.

## Exécuter les tests unitaires

Prérequis : Python 3.12 et `uv`.

```powershell
uv sync --frozen --python 3.12
uv run pytest tests/unit -q
uv run ruff check src tests scripts plugins
uv run mypy
```

```bash
uv sync --frozen --python 3.12
uv run pytest tests/unit -q --cov=db_anonymizer --cov-report=term-missing:skip-covered
uv run ruff check src tests scripts plugins
uv run mypy
```

Exécutez toujours `pytest tests/unit` (ou `-m "not e2e"`) : un `pytest` sans argument inclut
les tests de bout en bout, qui démarrent Docker.

## Exécuter les tests de bout en bout

Les tests (re)créent la pile `docker-compose.demo.yml`, construisent l'image
`db-anonymizer:0.1.0` et suppriment la pile à la fin (`down -v`). Ils écrivent dans
`exports/`, `backups/`, `reports/`, `workspace/` du dépôt.

```powershell
uv run pytest -m e2e tests/e2e -q
```

```bash
# Linux : répertoires accessibles à l'UID 10001 du conteneur
mkdir -p workspace exports backups reports datasets
sudo chown -R 10001:10001 workspace exports backups reports datasets
chmod 0644 demo/secrets/*.txt
sudo -E env "PATH=$PATH" uv run pytest -m e2e tests/e2e -q
```

`sudo` n'est nécessaire sous Linux que pour lire les fichiers produits par l'UID 10001.

## Ce que vérifient les tests de bout en bout

| Test | Vérification |
|---|---|
| `test_check_passes` | `check --destination` sans échec |
| `test_dry_run_does_not_modify_destination` | `CHECKSUM TABLE` de la destination identiques avant/après `dry-run` |
| `test_dry_run_never_needs_destination_secret` | `dry-run` réussit avec un secret destination inexistant ; `sync` échoue |
| `test_export_contains_no_original_emails` | Aucun e-mail d'origine dans le dump exporté ; ni `CREATE TRIGGER` ni `DEFINER=` |
| `test_sync_publishes_consistent_anonymized_data` | Source inchangée ; e-mails en `example.invalid` ; e-mails partagés entre tables toujours partagés ; `sessions` vide ; `audit_log` absente ; sentinelle présente ; aucun trigger ; adresses déplacées de 500 à 5 000 m |
| `test_validate_destination` | `validate` sans échec |
| `test_new_uncategorized_column_blocks` | Une colonne ajoutée à la source bloque le `dry-run` (code 3, colonne citée) |
| `test_failed_publication_restores_destination` | `restore` refusé sans `--confirm` (code 3) puis réussi ; publication en échec (droit `CREATE VIEW` retiré) → code 6, destination identique, journal `restored`, `sync` suivant réussi |
| `test_concurrent_execution_is_refused` | Exécution concurrente refusée (code 5) |
| `test_no_secret_or_personal_data_in_reports` | Ni secret, ni e-mail, ni téléphone d'origine dans les rapports |

## Jeux de données

- **BAN synthétique** : `python scripts/make_ban_fixture.py [répertoire]` régénère de façon
  déterministe `tests/fixtures/ban/` (communes, voies, codes et coordonnées fictifs au format
  BAN ; zone dense autour de (45.75, 4.85), commune rurale isolée, département voisin `01`).
- **Base de démonstration** : `python scripts/make_demo_seed.py` régénère `demo/seed.sql`
  (CRM fictif, Faker `fr_FR` à graine fixe, adresses tirées de la BAN synthétique, une vue et un
  trigger pour tester leur traitement).

Exécutez-les avec `uv run python scripts/...` pour disposer de Faker et pyproj.

## Intégration continue

`.github/workflows/ci.yml` (push sur `main`/`master`, pull requests) :

| Job | Étapes |
|---|---|
| `quality` | `uv sync --frozen`, Ruff, mypy strict, tests unitaires avec couverture, `pip-audit --strict` sur les dépendances exportées |
| `image` | Construction des cibles `runtime` et `scheduler`, analyse Trivy (échec sur HIGH/CRITICAL corrigeable) |
| `e2e` | Après `quality` : préparation des répertoires (UID 10001), tests `-m e2e` sur la pile de démonstration |
