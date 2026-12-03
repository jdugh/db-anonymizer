# Plan d'implémentation — DB Anonymizer V1

## 1. Environnement constaté (2026-12-03)

| Élément | Constat | Conséquence |
|---|---|---|
| OS | Windows 11, Docker Desktop 29.9 (Compose v5.6), 8 CPU / 8 Go alloués | tests exécutés dans des conteneurs Linux |
| Python hôte | 3.14 + 3.12 (venv `.venv` en 3.12) | image et CI en Python 3.12 |
| Clients MySQL hôte | absents | clients Oracle 8.4 embarqués dans l'image |
| MySQL local | conteneur `mysql-liciel` (8.4.9, port 3306) = base CRM de dev | **non utilisé** avant la phase 24 et une validation explicite |
| Production Union Diag | OVH Web Cloud Databases, `8.4.11-11` (vraisemblablement Percona Server 8.4) | workspace `mysql:8.4.x` |
| Réseau | interception TLS sur l'hôte (uv : `UnknownIssuer`) | `--system-certs` côté hôte ; à surveiller pour les builds |

## 2. Analyse des composants (résumé)

| Composant | Version | Licence | Usage retenu |
|---|---|---|---|
| Pynonymizer | 2.5.0 (déc. 2024, maintenance faible) | MIT | stratégies standards, `--only-step ANONYMIZE_DB`, sous-processus |
| Faker | 40.69.0 (version **épinglée** : sorties non stables entre versions) | MIT | `fr_FR`, générateurs |
| PyProj | 3.8.0 | MIT | distances géodésiques (`Geod.inv`) |
| SciPy | 1.18.1 | BSD-3 | **non retenu** : SQLite R*Tree suffit (persistant, faible RAM) |
| SQLite R*Tree | stdlib `sqlite3` (vérifié au build) | domaine public | index spatial BAN |
| BAN | CSV départementaux `adresses-XX.csv.gz` | Licence Ouverte 2.0 | référentiel local |
| MySQL | image `mysql:8.4.x` (LTS) ; `mysqldump` non déprécié en 8.4 | GPLv2 | workspace + clients |
| Supercronic | v0.2.x | MIT | planification facultative |
| PyMySQL, Pydantic, Typer, Rich, PyYAML | dernières stables | MIT/BSD | connexions, config, CLI |

Risques principaux identifiés :

1. **Mot de passe en argument** dans Pynonymizer → contourné via `HOME` privé + `.my.cnf`.
2. **Pynonymizer peu maintenu** → usage limité, encapsulé derrière une interface ; remplaçable.
3. **OVH** : pas de `CREATE DATABASE`, TLS MySQL non documenté, droits TRIGGER/RENAME incertains →
   publication directe + sauvegarde + restauration automatique ; TLS vérifiable et configurable.
4. **Écrasement d'une mauvaise base** → `server_uuid`, liste blanche, motifs interdits,
   confirmation explicite, dry-run incapable d'écrire.
5. **Fuite de données brutes** → flux sans fichier brut, workspace `tmpfs` sur réseau interne,
   rapports et logs sans valeurs.
6. **Couverture incomplète du schéma** → mode strict : toute table/colonne non catégorisée bloque.

## 3. Étapes

| # | Étape | Livrables | Revue Codex |
|---|---|---|---|
| 0 | Analyse, architecture, plan | `docs/architecture.md` (ADR en §4), ce plan | **revue d'architecture** |
| 1 | Socle | `pyproject`, Dockerfile, compose, config Pydantic, secrets, logs, verrou, CLI `check` | |
| 2 | Schéma | `inspect`, `generate-strategy`, empreinte, couverture stricte | |
| 3 | Export / workspace | flux mysqldump → filtre → workspace, dump existant, objets dangereux | **avant fonctions de sécurité** |
| 4 | Anonymisation standard | compilation Pynonymizer, exécution sécurisée | |
| 5 | Déterministe / JSON / custom / hooks | moteur HMAC, collisions, unicité, registre de confiance | **après stratégies** |
| 6 | Géographie | BAN download/index, géocodage local, Donut, métriques | |
| 7 | Validation, export, sauvegarde, publication, restauration, rapports | `dry-run`, `export`, `sync`, `restore`, `validate`, `reports`, `cleanup` | **après synchronisation** |
| 8 | Démo | `docker-compose.demo.yml`, `demo/seed.sql`, BAN fictive, e2e | |
| 9 | Planification, CI, qualité | Supercronic, GitHub Actions (ruff, mypy, pytest, pip-audit, Trivy) | |
| 10 | Documentation FR + bilan | README, docs/*.md, limites | **avant jalon final** |
| 11 | Base de dev locale (section 24) | processus d'analyse + décisions à valider | sur validation explicite uniquement |

## 4. Stratégie de tests

- **Unitaires** (sans base) : configuration, stratégies, moteur déterministe, JSON, Donut (BAN de
  test), filtres de flux SQL, sécurité, verrou, masquage des logs.
- **Intégration** : couverte en pratique par la suite E2E (MySQL réels dans Docker) ; aucun test
  d'intégration isolé n'existe en V1 (le marqueur `integration` est réservé).
- **E2E** (stack de démo) : `check` → `inspect` → `dry-run` → `export` → `sync` → `validate`, source
  inchangée (`CHECKSUM TABLE`), destination inchangée après `dry-run`, blocage sur colonne ajoutée.

Toutes les données de test sont fictives. Aucun test ne dépend d'OVH ni d'Internet (BAN de test
générée localement).

## 5. Décisions nécessitant une validation humaine

- Toute connexion à une base non locale ou réelle, et le premier traitement de la base CRM de
  développement (section 24).
- Les stratégies proposées pour le schéma Union Diag (fichier généré, à relire).
- Le choix d'activer une clé de correspondance persistante (pseudonymisation).
