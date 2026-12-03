# Changelog

Toutes les évolutions notables de ce projet sont consignées ici.

Le format suit [Keep a Changelog](https://keepachangelog.com/fr/1.1.0/) et le projet adhère au
[versionnage sémantique](https://semver.org/lang/fr/).

## [0.1.0] - 2026-12-03

Première version.

### Ajouté

- CLI `db-anonymizer` : `check`, `inspect`, `generate-strategy`, `plan`, `update-ban`,
  `build-ban-index`, `dry-run`, `export`, `sync`, `validate`, `mark-destination`, `restore`,
  `reports`, `cleanup` ; codes de retour explicites (0 à 7, 130).
- Configuration YAML strictement validée (clés inconnues refusées), placeholders
  `${VAR}`/`${VAR:-défaut}`, secrets par fichier (secrets Docker) ou variable d'environnement.
- Fichier de stratégies séparé : actions de table (`anonymize`, `keep`, `truncate`, `delete`,
  `exclude`) et stratégies de colonne (`keep`, `todo`, `null`, `empty`, `fixed`, `faker`,
  `deterministic`, `custom`, `json`) ; mode strict bloquant toute table ou colonne non
  catégorisée et tout changement d'empreinte du schéma.
- Analyse du schéma (métadonnées uniquement) et génération assistée d'un brouillon de
  stratégies avec décisions à prendre (`todo`).
- Intégration de Pynonymizer 2.5.0 en sous-processus pour les stratégies standards, sans mot de
  passe dans les arguments.
- Correspondances déterministes HMAC-SHA256 cohérentes entre tables (groupes `email`, `faker`,
  `digits`, `hex`, `uuid`), contrat de longueur par groupe, unicité et gestion des collisions ;
  clé par exécution ou persistante.
- Anonymisation des champs JSON par chemins ; transformations et hooks Python de confiance
  (`db_anonymizer_plugins`), phases `pre_anonymize`, `post_anonymize`, `pre_export`,
  `post_publish`.
- Géomasquage Donut à partir de la BAN locale : téléchargement vérifié avec manifeste, index
  SQLite R*Tree, distances géodésiques, géocodage local, jeux d'adresses multi-colonnes,
  géométries SRID 4326, machine d'états fail-closed, métriques agrégées.
- Base de travail MySQL 8.4 isolée (tmpfs, réseau interne), chargement en flux à travers un
  filtre SQL fail-closed (triggers, routines, événements exclus ; `DEFINER` retirés).
- Validation bloquante : schéma, nombres de lignes, clés étrangères, unicité, `NOT NULL`,
  politiques appliquées, valeurs d'origine résiduelles, scan heuristique des données
  sensibles, anneau géographique.
- Publication `sync` protégée : liste blanche avec `server_uuid`, table sentinelle
  `_dba_target`, jeton de confirmation, motifs de noms interdits, sonde de capacités,
  sauvegarde vérifiée (gzip, SHA-256, chiffrement `age` facultatif, rétention), journal de
  publication bloquant, restauration automatique et commande `restore` protégée.
- Rapports console et JSON sans valeurs de données ; logs texte ou JSON avec masquage des
  secrets.
- Images Docker non-root en lecture seule (cibles `runtime` et `scheduler`), Compose de base et
  de démonstration, planification facultative par Supercronic.
- Environnement de démonstration (CRM fictif, BAN synthétique), scripts `demo` et
  `init-secrets` pour PowerShell et Bash, modèle de configuration pour le premier test local.
- Tests unitaires et de bout en bout ; CI GitHub Actions (Ruff, mypy, pytest, pip-audit, Trivy).
- Documentation utilisateur en français (`README.md`, `docs/`).

### Limites connues

- Publication directe uniquement (pas de bascule atomique).
- Dumps anonymisés exportés non chiffrés.
- Aucune garantie de conformité RGPD ni d'effacement physique des données temporaires.
