# Bilan de développement — V1 (2026-12-03)

Ce bilan distingue ce qui est **implémenté et testé**, ce qui est **implémenté mais non éprouvé
en conditions réelles**, et les **limites** connues.

## 1. Fonctionnalités implémentées

| Exigence (PROMPT) | État | Vérification |
|---|---|---|
| Docker Compose, workspace MySQL isolé (réseau interne, tmpfs, pas de port) | ✅ | E2E |
| Environnement de démonstration autonome (source/destination fictives, BAN synthétique) | ✅ | E2E, `scripts/demo.*` |
| Configuration YAML stricte (Pydantic, clés inconnues refusées), secrets par fichiers | ✅ | unitaires |
| Analyse du schéma (`inspect`), empreinte, heuristiques, `generate-strategy` (todo) | ✅ | unitaires + E2E |
| Couverture stricte : nouvelle colonne non catégorisée → blocage (code 3) | ✅ | E2E |
| Pynonymizer (truncate/delete/faker/fixed/null/empty) via `--only-step ANONYMIZE_DB`, sans mot de passe en argument | ✅ | E2E + compatibilité du fichier généré avec le parseur Pynonymizer |
| Correspondances HMAC cohérentes entre tables (e-mails, téléphones, SIRET…), unicité, collisions | ✅ | unitaires + E2E (e-mails partagés conservés) |
| Champs JSON, transformations custom, hooks de confiance (plugins) | ✅ | unitaires + E2E |
| Géomasquage BAN : index SQLite R*Tree, géocodage local, Donut 500–5000 m, rue d'origine exclue, machine d'états fail-closed, métriques | ✅ | 98 tests géo + E2E (distances mesurées ≥ 499 m et ≤ 5001 m) |
| Validation bloquante (schéma, lignes, FK, unicité, NOT NULL, politiques, valeurs d'origine, scan sensible, anneau) | ✅ | unitaires + E2E |
| `dry-run` sans lecture du secret destination ; destination inchangée | ✅ | E2E (checksums + config sans secret) |
| `export` (dump anonymisé, SHA-256, rotation) | ✅ | E2E (aucun e-mail d'origine dans le dump) |
| `sync` : sentinelle, `server_uuid`, jeton de confirmation, verrou, sauvegarde, sonde, import, contrôles, restauration automatique, journal | ✅ | E2E (succès, refus sans droit, échec injecté → restauré, code 6) |
| `restore` protégé, `validate`, `reports`, `cleanup`, `mark-destination` | ✅ | E2E |
| Verrou d'exécution (Linux `flock`, Windows `msvcrt`) | ✅ | unitaires + E2E (code 5) |
| Planification Supercronic (profil désactivé par défaut) | ⚠️ image construite, non exécutée en conditions réelles | build |
| Chiffrement `age` des sauvegardes | ⚠️ implémenté, non testé de bout en bout | revue de code |
| Téléchargement BAN réel (`update-ban`) | ⚠️ testé avec un faux serveur uniquement (pas de réseau dans les tests) | unitaires |
| CI GitHub Actions (ruff, mypy, pytest, pip-audit, Trivy, E2E) | ⚠️ écrite, jamais exécutée sur GitHub (dépôt non poussé) | — |

## 2. Tests réellement exécutés (2026-12-03, poste Windows 11 + Docker Desktop)

| Suite | Résultat |
|---|---|
| Unitaires (`pytest tests/unit`) | **518 réussis**, 0 échec |
| Bout en bout (`pytest -m e2e tests/e2e`, pile de démo) | **10 réussis**, 0 échec (≈ 5 min) |
| Lint `ruff` / typage `mypy --strict` | aucun problème (39 fichiers source) |
| `pip-audit` (dépendances de production, dans un conteneur) | aucune vulnérabilité connue |
| Trivy (image runtime, HIGH/CRITICAL corrigeables) | aucune après mises à jour Debian au build |

Couverture des tests unitaires : 58 % ; les modules dépendant d'une base (orchestrateur,
workspace, publication, CLI, application géographique) sont couverts par les tests E2E, dont la
couverture n'est pas mesurée.

## 3. Revues indépendantes Codex

Trois revues réellement exécutées (architecture, implémentation, jalon) : 2 + 2 constats
critiques et 12 constats « high » au total, tous traités ; un désaccord partiel documenté
(`DEFINER`, voir `docs/architecture.md` §7 et §8). Une troisième itération sur l'implémentation
n'a pas été lancée (limite de deux itérations par point de contrôle).

## 4. Limites restantes

- **Pas de garantie RGPD** : les données doivent être considérées comme pseudonymisées tant
  qu'une analyse de risque n'a pas été menée ; le géomasquage réduit sans l'éliminer le risque de
  réidentification ; `city_centroid` est une protection plus faible.
- **OVH non qualifié** : droits effectifs, TLS MySQL 8.4 et comportement de restauration restent
  à vérifier sur une base OVH jetable (procédure dans `docs/mysql-ovh.md`) avant tout `sync` réel.
- **Publication directe** (pas de bascule atomique) : fenêtre de maintenance requise ; la bascule
  par base « ombre » + `RENAME TABLE` est une évolution.
- Une source « fichier de dump » est une entrée de confiance (lignes `INSERT` non analysées).
- La vérification du compte source en lecture seule n'analyse pas les droits obtenus par rôles.
- Pas d'effacement physique sécurisé (SSD, couches Docker) ; minimisation et tmpfs à la place.
- Géométries : SRID 4326 uniquement.
- Pynonymizer est peu maintenu (dernière version 12/2024) et impose un workspace MySQL < 9.6.

## 5. Prochaine étape : premier test sur la base de développement locale

Suivre `docs/premier-test-base-locale.md`. Rien n'a été exécuté sur le conteneur `mysql-liciel` :
la création des comptes, l'analyse du schéma et chaque étape suivante attendent une validation
explicite.
