# Architecture — DB Anonymizer

> Statut : V1 — document vivant. Les décisions importantes (ADR) sont détaillées en section 4.

## 1. Vue d'ensemble

DB Anonymizer copie une base MySQL **source** vers une base MySQL **destination** en passant
obligatoirement par une base de **travail** isolée dans laquelle les données sont anonymisées et
validées. Aucune donnée brute n'atteint jamais la destination.

```text
                 (lecture seule)                       (réseau Docker interne, sans port publié)
 ┌────────────┐   mysqldump --single-transaction   ┌──────────────────────────────┐
 │  SOURCE    │ ─────────── flux ─────────────────▶│  WORKSPACE (mysql:8.4)        │
 │ MySQL / ou │   (filtrage DEFINER, objets        │  base anon_<run_id>           │
 │ dump .sql  │    dangereux, tables exclues)      │  1. Pynonymizer (standard)    │
 └────────────┘                                    │  2. Stratégies Python         │
                                                   │     (déterministe, JSON, géo, │
                                                   │      custom, hooks)           │
                                                   │  3. Validation bloquante      │
                                                   └──────────────┬───────────────┘
                                                                  │ mysqldump
                                                                  ▼
                                                    exports/<run_id>.sql.gz (anonymisé)
                                                                  │  (sync uniquement)
                       backups/<run_id>-destination.sql.gz ◀──────┤ 1. sauvegarde destination
                                                                  ▼ 2. publication + contrôles
                                                           ┌────────────┐
                                                           │DESTINATION │  (restauration auto
                                                           └────────────┘   en cas d'échec)
```

Le référentiel BAN (Base Adresse Nationale) est téléchargé et indexé **indépendamment** des
traitements, dans un volume `datasets/ban/`. Aucun géocodage externe n'est jamais effectué.

## 2. Composants Docker

| Service | Image | Rôle | Réseau |
|---|---|---|---|
| `anonymizer` | build local (`python:3.12-slim-bookworm` + clients `mysql`/`mysqldump` 8.4 Oracle) | CLI, orchestration | `workspace` + `egress` |
| `workspace-db` | `mysql:8.4.x` (épinglée) | base de travail jetable, `tmpfs` par défaut | `workspace` uniquement |
| `scheduler` (profil `scheduler`) | même image que `anonymizer` + Supercronic | planification CRON, désactivée par défaut | idem anonymizer |
| `demo-source`, `demo-destination` (compose démo) | `mysql:8.4.x` | bases fictives | `demo` |

- `workspace-db` n'a **aucun port publié**, l'`event_scheduler` est désactivé, les binlogs sont
  désactivés et son `datadir` est un `tmpfs` (taille configurable) : les données brutes ne
  persistent pas après l'arrêt du conteneur.
- Le réseau `workspace` est déclaré `internal: true` : `workspace-db` ne peut joindre ni Internet ni
  la destination.
- `anonymizer` et `scheduler` tournent avec un utilisateur non-root (`uid 10001`). Le socket Docker
  n'est jamais monté.

### Pourquoi les binaires Oracle MySQL 8.4 ?

Pynonymizer et l'outil pilotent les clients `mysql` / `mysqldump`. Les paquets Debian fournissent
les clients MariaDB, dont le `mysqldump` est incompatible avec certaines fonctionnalités MySQL 8.
Les binaires sont copiés depuis l'image officielle `mysql:8.4.x` (multi-stage) avec `libncurses6` ;
leur version est vérifiée au build.

## 3. Modules Python (`src/db_anonymizer/`)

| Module | Responsabilité |
|---|---|
| `cli.py` | CLI Typer : `check`, `inspect`, `generate-strategy`, `plan`, `mark-destination`, `update-ban`, `build-ban-index`, `dry-run`, `export`, `sync`, `validate`, `restore`, `reports`, `cleanup` |
| `config.py` | Modèles Pydantic stricts (`extra="forbid"`) : configuration d'exécution |
| `strategy.py` | Modèles Pydantic du fichier de stratégies + contrôles de cohérence avec le schéma |
| `credentials.py` | Résolution des secrets (variables d'environnement, Docker Secrets), fichiers d'options MySQL privés, masquage dans les logs |
| `database.py` | Connexions PyMySQL (TLS, timeouts, retry limité), sessions lecture seule, `quote_ident` |
| `mysql_tools.py` | Exécution sécurisée de `mysql`/`mysqldump` (mot de passe via `--defaults-extra-file`), filtres de flux SQL (DEFINER, objets interdits) |
| `schema_inspector.py` | Lecture d'`INFORMATION_SCHEMA`, heuristiques de sensibilité, empreinte du schéma |
| `security.py` | Détection source = destination (`@@server_uuid`), liste blanche, motifs interdits, contrôle des droits |
| `locking.py` | Verrou fichier (`flock`) + verrou consultatif MySQL sur la destination |
| `orchestrator.py` | Enchaînement des étapes, gestion des erreurs, signaux, nettoyage |
| `anonymizers/pynonymizer.py` | Compilation de la stratégie vers un fichier Pynonymizer, exécution en sous-processus (`--only-step ANONYMIZE_DB`) |
| `anonymizers/deterministic.py` | Correspondances HMAC cohérentes entre tables, gestion des collisions et de l'unicité |
| `anonymizers/json_fields.py` | Anonymisation par chemins dans les champs JSON |
| `anonymizers/geographic.py` | Application du Donut Masking à des « jeux d'adresses » (ensembles de colonnes cohérents) |
| `anonymizers/custom.py` + `hooks/` | Registre de transformations et de hooks Python de confiance |
| `geographic/*` | Téléchargement BAN, construction de l'index SQLite R*Tree, géocodage local, Donut Masking, métriques |
| `validation.py` | Contrôles bloquants avant publication |
| `backup.py` | Sauvegarde/restauration de la destination (gzip, SHA-256, chiffrement `age` optionnel, rétention) |
| `publisher.py` | Publication dans la destination avec restauration automatique en cas d'échec |
| `reporting.py` | Rapports console et JSON |

## 4. Décisions clés

### 4.1. Rôle de Pynonymizer (ADR-0001)

Analyse du code source de Pynonymizer 2.5.0 (dernière version, décembre 2024, maintenance faible) :

- il pilote les clients `mysql`/`mysqldump` et **passe le mot de passe en argument `-p…`**
  (visible dans la liste des processus) ;
- l'étape `ANONYMIZE_DB` peut être exécutée seule (`--only-step ANONYMIZE_DB`) sur une base
  existante ;
- `fake_update` puise dans une table de 150 valeurs Faker aléatoires : pas d'unicité, pas de
  déterminisme, pas de cohérence inter-tables ;
- `unique_email` produit des domaines en `.com` (domaine potentiellement réel) ; `literal`
  injecte du SQL brut ; pas de support JSON ; `MD5()` utilisé (indisponible par défaut à partir
  de MySQL 9.6).

**Décision** : Pynonymizer est utilisé pour les stratégies **standards non déterministes** :
`truncate`, `delete`, `faker` (sur colonnes non uniques), `fixed`, `null`, `empty`. Il est lancé
dans un **sous-processus** avec `HOME` pointant vers un répertoire privé contenant un `.my.cnf`
(0600) : aucun mot de passe n'apparaît dans les arguments. Les littéraux SQL sont toujours générés
et échappés par notre code, jamais copiés depuis la configuration. Le reste (déterministe, unicité,
e-mails, JSON, géographie, custom) est implémenté en Python, ce qui ne réinvente pas une
fonctionnalité existante de Pynonymizer.

### 4.2. Confinement des données brutes (ADR-0002)

L'export de la source est **streamé** : `mysqldump` → filtre Python → `mysql` (workspace). L'outil
n'écrit **aucun fichier de dump brut**. Ce n'est pas une garantie d'absence totale sur disque :
MySQL peut utiliser son `tmpdir`, et les couches Docker ou le swap peuvent conserver des fragments.
Mesures de confinement :

- `datadir` **et** `tmpdir` du workspace sur `tmpfs` de taille limitée ; `TMPDIR` de
  l'anonymizer sur `tmpfs` ; `umask 077` ; core dumps désactivés (`ulimit -c 0`) ;
- la sortie d'erreur des sous-processus (`mysql`, `mysqldump`, Pynonymizer) n'est **jamais**
  journalisée telle quelle : un message d'erreur MySQL peut contenir une valeur
  (`Duplicate entry '…'`). Seuls le code d'erreur MySQL et un message dont les littéraux sont
  masqués sont conservés ;
- un dump source fourni en fichier est lu en lecture seule depuis `datasets/dumps/` ; il reste sous
  la responsabilité de l'opérateur (chiffrement, droits).

**Filtre de flux (fail-closed).** Les triggers, routines et événements sont exclus par les options
natives de `mysqldump` (`--skip-triggers --skip-routines --skip-events`). Le filtre traite ensuite
le dump ligne par ligne, en s'appuyant sur le format de sortie de `mysqldump` :

- les lignes de données (`INSERT INTO …`, une instruction par ligne) sont transmises sans
  modification : leur contenu n'est jamais interprété ;
- les clauses `DEFINER=…` des vues sont retirées et `SQL SECURITY INVOKER` est imposé ;
- toute autre construction non reconnue comme sûre (`CREATE TRIGGER|PROCEDURE|FUNCTION|EVENT`,
  `CREATE DATABASE`, `USE`, `DELIMITER`, `DEFINER` résiduel, `LOAD DATA`, `INTO OUTFILE`…)
  **interrompt** le traitement ;
- les vues référençant une autre base sont refusées à l'analyse du schéma (`VIEW_TABLE_USAGE`).

Les tables `truncate` / `exclude` ne sont jamais exportées avec leurs données : seule leur structure
(`--no-data`) est copiée pour `truncate`, rien pour `exclude`.

### 4.3. Cohérence inter-tables (ADR-0003)

`valeur_anonymisée = générateur(HMAC-SHA256(clé, groupe ‖ normalisation(valeur)))`

- La **clé** est aléatoire et propre à l'exécution (par défaut) : aucune table de correspondance
  persistante, aucune stabilité entre exécutions.
- Une clé persistante (Docker Secret) peut être configurée pour obtenir une stabilité entre
  exécutions — c'est alors de la **pseudonymisation** (voir `docs/strategies.md`).
- **Contrat de sortie par groupe** : toutes les colonnes d'un groupe doivent être de types
  compatibles ; la longueur produite est la **plus petite** longueur maximale des colonnes du
  groupe, de sorte que la même valeur est stockée partout (pas de troncature divergente).
- **Collisions** : vérifiées sur la valeur finale, comparée sous une forme insensible à la casse et
  aux accents (compatible avec les collations `_ci`/`_ai`). L'attribution est **indépendante de
  l'ordre** : les entrées sont traitées dans l'ordre de leur condensat HMAC, et une valeur en
  collision est régénérée avec un compteur. Un groupe dont la capacité est insuffisante est refusé.
- Les valeurs sont générées en Python (Faker initialisé à partir du condensat, version de Faker
  épinglée), puis appliquées par `UPDATE … JOIN` sur une table temporaire indexée par
  `SHA2(valeur)`.

### 4.4. Géomasquage (ADR-0004)

- Référentiel : CSV BAN départementaux (`adresses-XX.csv.gz`, Licence Ouverte 2.0), vérifiés
  (gzip, en-tête, taille, ETag/Last-Modified, SHA-256 local), indexés dans **SQLite + R*Tree**
  (persistant, faible empreinte mémoire, aucun chargement complet). SciPy n'est pas nécessaire :
  le pré-filtrage se fait par boîte englobante R*Tree, la distance exacte par `pyproj.Geod`
  (géodésique WGS84, en mètres, valable en métropole et outre-mer).
- Donut Masking : candidats dans l'anneau `[min_distance_m, max_distance_m]`, filtres
  département/commune/code postal, exclusion de l'adresse d'origine, minimum de candidats, tirage
  **uniforme** parmi les candidats (pas le plus proche), tirage déterministe pour une même adresse
  dans une exécution.
- Un « jeu d'adresses » (`address_set`) mappe les rôles BAN (numéro, rep, voie, CP, commune,
  INSEE, département, région, lat, lon, id BAN, géométrie, adresse complète, complément) vers les
  colonnes d'une table : ils sont mis à jour ensemble, par clé primaire, en une instruction par ligne.
- **Machine d'états fail-closed** :
  1. coordonnées présentes → Donut ;
  2. coordonnées absentes → géocodage **local** BAN (`on_missing_coordinates: geocode`) ; échec →
     `abort` par défaut (ou `nullify` si configuré) ;
  3. moins de `min_candidates` candidats → `on_failure` : `abort` (défaut), `expand_radius`
     (au plus `max_expansions` fois), `city_centroid` (adresse synthétique au centroïde de la
     commune, sans numéro), `nullify` (tous les champs géographiques à NULL, refusé si une colonne
     est NOT NULL) ;
  4. dans tous les cas, aucune composante de l'adresse d'origine n'est conservée silencieusement :
     la validation vérifie l'absence des valeurs originales (empreintes HMAC) dans les colonnes
     de rue et de coordonnées du jeu d'adresses.

### 4.5. Publication (ADR-0005)

OVH Web Cloud Databases ne permet pas `CREATE DATABASE` en SQL et les droits `RENAME`/`TRIGGER`
ne sont pas documentés. La V1 implémente donc la publication **directe**, réservée à des
destinations **hors production** (préproduction, développement) :

1. vérification de l'identité de la destination (voir 4.6) ;
2. **sonde de capacités non destructive** : droits effectifs (`SHOW GRANTS`), création et
   suppression d'une table de sonde, espace disque local pour la sauvegarde ;
3. sauvegarde de la destination (`mysqldump`, gzip, SHA-256, relecture complète du fichier) ;
4. ouverture d'un **journal de publication** persistant (`workspace/publication.journal.json`) ;
5. verrou consultatif `GET_LOCK` sur la destination ; nouvelle vérification d'identité ;
6. suppression des objets de la base destination (hors tables préservées et table sentinelle),
   import du dump anonymisé ;
7. contrôles post-import (tables, nombres de lignes, clés étrangères) ;
8. en cas d'échec aux étapes 6-7 : **restauration automatique** depuis la sauvegarde (une seule
   tentative, jamais de relance de l'import) ; journal clos avec l'état final.

Limites assumées :

- `GET_LOCK` ne protège que contre une autre exécution de l'outil, pas contre l'application de
  préproduction. **La publication doit avoir lieu dans une fenêtre de maintenance** (application
  arrêtée ou en lecture seule) ; les écritures faites pendant la fenêtre peuvent être perdues par
  une restauration.
- Tant que le journal indique un état incertain (échec de restauration, interruption pendant
  l'étape 6), **toute nouvelle exécution `sync` est refusée** jusqu'à une décision explicite de
  l'opérateur (`restore` ou `cleanup --acknowledge-publication`).
- La destination est incohérente pendant l'étape 6 (durée ≈ temps d'import).
- Évolution prévue : base « ombre » pré-créée côté OVH + bascule `RENAME TABLE` atomique, après
  qualification des droits sur une base OVH jetable (voir `docs/mysql-ovh.md`).

### 4.6. Sécurité de la cible

Avant toute opération destructive :

- `@@server_uuid` + nom de base de la source et de la destination sont comparés (insensible aux
  alias DNS et aux IP) ;
- la destination doit figurer dans `safety.allowed_destinations` **avec son `server_uuid`
  (obligatoire pour `sync`)** ;
- la destination doit contenir la **table sentinelle** `_dba_target`, créée par une commande
  explicite (`mark-destination`), dont l'identifiant doit correspondre au projet configuré ;
  une base qui ne contient pas cette table (par exemple la production) ne peut pas être écrasée ;
- les noms de base correspondant à des motifs dangereux (`prod`, `production`, `live`, bases
  système…) sont refusés ;
- `sync` exige `--confirm <base>@<8 premiers caractères du server_uuid>` (ou l'exécution
  planifiée explicitement autorisée) ;
- l'identité est revérifiée immédiatement avant la sauvegarde et avant la suppression ;
- `dry-run` et `export` ne lisent **jamais** le secret de la destination et ne s'y connectent pas :
  ils fonctionnent sans ce secret (testé), et seul `sync` peut construire un `Publisher`.
  Recommandation d'exploitation : ne pas fournir le secret destination pour ces commandes.

## 5. Codes de retour

| Code | Signification |
|---|---|
| 0 | Succès |
| 1 | Erreur inattendue (destination inchangée sauf indication contraire dans le rapport) |
| 2 | Configuration invalide / usage |
| 3 | Contrôle de sécurité bloquant (même base, destination non autorisée, colonne non catégorisée…) |
| 4 | Validation des données échouée — rien n'a été publié |
| 5 | Une autre exécution est en cours (verrou) |
| 6 | Échec de publication — destination restaurée depuis la sauvegarde |
| 7 | **Échec de publication ET de restauration** — intervention manuelle requise |
| 130 | Interruption (SIGINT/SIGTERM) |

## 6. Limites connues (V1)

Voir `docs/security.md` et `docs/geographic-masking.md`. En résumé : l'outil ne garantit pas la
conformité RGPD ; les données doivent être considérées comme pseudonymisées tant qu'une analyse de
risque n'a pas été menée ; le géomasquage 500 m–5 km réduit mais n'élimine pas le risque de
réidentification ; l'effacement physique des données temporaires n'est pas garanti.

## 7. Revue d'architecture Codex (2026-12-03) — suites données

| Constat Codex | Sévérité | Décision |
|---|---|---|
| Identité de la destination non épinglée | critique | **Corrigé** : `server_uuid` obligatoire, table sentinelle, confirmation incluant l'UUID, double vérification |
| Publication directe sans frontière de reprise | critique | **Partiellement** : journal bloquant, sonde de capacités, pas de relance, fenêtre de maintenance documentée. Désaccord partiel : la cible est une préproduction ; la bascule atomique dépend de droits OVH non vérifiés et reste une évolution |
| Données brutes hors datadir (tmpdir, stderr…) | haute | **Corrigé** : tmpfs, `TMPDIR`, umask, core dumps, stderr jamais journalisé brut ; formulation corrigée |
| Filtre SQL non spécifié | haute | **Corrigé** : exclusion native des objets + filtre ligne à ligne fail-closed, tests adverses |
| Troncature divergente dans un groupe | haute | **Corrigé** : contrat de sortie par groupe, collisions sur valeur finale insensible casse/accents, ordre canonique |
| Dry-run garanti par convention | haute | **Partiellement** : le secret destination n'est jamais lu (test négatif). Pas de profil Docker séparé en V1 (documenté) |
| Absence de candidat géographique | haute | **Corrigé** : machine d'états fail-closed explicite + tests |
| Tests sans plateforme OVH | haute | **Partiellement** : sonde de capacités avant destruction + procédure de qualification OVH documentée ; la CI reste indépendante d'OVH |

## 8. Revues d'implémentation Codex (2026-12-03) — suites données

Deux itérations (limite fixée par `CLAUDE.md`). Les constats ont été corrigés dans le code et
couverts par des tests ; la troisième revue n'a pas été lancée sans autorisation explicite.

| Itération | Constat Codex | Sévérité | Décision |
|---|---|---|---|
| 1 | Sonde de capacités pouvant supprimer une table `_dba_probe` existante avant sauvegarde | critique | **Corrigé** : nom aléatoire vérifié absent, sonde après sauvegarde et verrou |
| 1 | Hooks `pre_export` exécutés après la validation | critique | **Corrigé** : tous les hooks modifiants avant la validation |
| 1 | Purge du workspace par préfixe | haute | **Corrigé** : registre des bases créées + serveur workspace distinct de la source et de la destination |
| 1 | Sauvegardes `age` non restaurables automatiquement | haute | **Corrigé** : copie de restauration en clair (0600, tmpfs) le temps de la publication |
| 1 | Triggers/routines/événements de la destination non sauvegardés | haute | **Corrigé** : inventaire + options mysqldump correspondantes, suppression des objets périmés |
| 1 | Règles conditionnelles / custom non validées | haute | **Corrigé** : contrôle sur les lignes ciblées, snapshot des colonnes custom |
| 1 | SRID ≠ 4326 mal géré | haute | **Corrigé** : seul SRID 4326 accepté (limite V1) |
| 1 | Tracebacks DEBUG avec valeurs | moyenne | **Corrigé** : littéraux masqués |
| 2 | Verrou destination pris après l'instantané (restauration d'un état périmé) | critique | **Corrigé** : `GET_LOCK` avant inventaire et sauvegarde, conservé jusqu'à la fin |
| 2 | Échec du chiffrement laissant un dump en clair | haute | **Corrigé** : nettoyage du clair et du chiffré partiel |
| 2 | Droits vérifiés insuffisants pour recréer les objets au rollback | haute | **Corrigé** : droits exigés selon l'inventaire et le contenu du dump (vues, triggers, routines, événements) |
| 2 | La restauration modifie les `DEFINER` | haute | **Désaccord partiel** : restaurer les `DEFINER` d'origine exige `SET_ANY_DEFINER`, indisponible sur OVH. À la place, la publication est **refusée** si des objets appartiennent à un autre compte, sauf `sync.allow_definer_remap: true` ; `SQL SECURITY` n'est plus réécrit à la restauration |
| 2 | Faker conditionnel non validé | haute | **Corrigé** : snapshot des lignes ciblées par le prédicat |
| 2 | Erreur de restauration masquée | moyenne | **Corrigé** : chaînage sur l'erreur de restauration + diagnostic assaini dans le journal |
