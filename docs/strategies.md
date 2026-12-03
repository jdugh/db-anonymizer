# Fichier de stratégies

Le fichier de stratégies décrit, table par table et colonne par colonne, ce qui arrive aux
données. Il est indépendant des connexions et référencé par `anonymization.strategy_file`.
Exemples : `strategies/example.yml`, `strategies/demo.yml`. Les clés inconnues sont refusées.

```yaml
version: 1
schema_fingerprint: sha256:...   # écrit par generate-strategy
locale: fr_FR                    # optionnel, surcharge anonymization.locale
groups: {...}                    # groupes de cohérence
tables: {...}                    # une décision par table et par colonne
address_sets: {...}              # géomasquage (voir geographic-masking.md)
```

## Actions sur les tables

| Action | Copie vers la base de travail | Résultat publié | Minimisation |
|---|---|---|---|
| `anonymize` (défaut) | Structure + lignes | Colonnes transformées selon `columns` | Selon les stratégies de colonnes |
| `keep` | Structure + lignes | Copie à l'identique (décision explicite) | Aucune : réservé aux données de référence non personnelles |
| `truncate` | Structure seule | Table vide | Les lignes ne quittent jamais la source |
| `delete` | Structure seule | Table vide | Identique à `truncate` pour une source MySQL (Pynonymizer exécute un `DELETE` au lieu d'un `TRUNCATE`) |
| `exclude` | Rien | Table absente | Ni structure ni lignes |

Forme courte : `sessions: truncate`. `columns` n'est autorisé qu'avec `anonymize`. `reason`
(texte libre) documente la décision. Pour une source de type dump, toutes les lignes sont
restaurées dans la base de travail, puis les tables `exclude` sont supprimées et les tables
`truncate`/`delete` vidées.

Une table `truncate`/`delete`/`exclude` référencée par une clé étrangère d'une table conservée
produit un avertissement de couverture ; l'exécution échouera ensuite à la validation des
clés étrangères si des lignes y font référence. Traitez la table référençante en conséquence.

## Stratégies de colonnes

| Stratégie | Paramètres | Moteur | Effet |
|---|---|---|---|
| `keep` | | aucun | Valeur conservée |
| `todo` | `suggestion`, `reason` | aucun | Décision manquante : bloque en mode strict |
| `null` | `where` | Pynonymizer | `NULL` (refusé sur une colonne `NOT NULL`) |
| `empty` | `where` | Pynonymizer | Chaîne vide (colonnes texte uniquement) |
| `fixed` | `value`, `where` | Pynonymizer | Constante (littéral SQL généré et échappé par l'outil) |
| `faker` | `provider`, `args`, `where` | Pynonymizer ; Python si la colonne est `UNIQUE` | Valeur Faker aléatoire |
| `deterministic` | `group` | Python | Correspondance HMAC du groupe, identique dans toutes les tables |
| `custom` | `function`, `args` | Python | Transformation de confiance enregistrée |
| `json` | `fields`, `others`, `invalid_json` | Python | Transformation par chemins JSON |

Formes courtes : `keep`, `empty`, `todo`, `"null"`. **Piège YAML** : `null` non quoté est la
valeur nulle YAML et non la stratégie ; il est refusé. Écrivez `colonne: "null"`.

Remarques :

- `faker` via Pynonymizer tire dans une table de `pynonymizer.seed_rows` valeurs : ni unicité,
  ni déterminisme, ni cohérence entre tables. Les valeurs trop longues sont tronquées à la
  taille de la colonne. Sur une colonne `UNIQUE` (seule dans sa clé), l'outil utilise à la
  place un groupe privé unique en Python ; `where` y est alors refusé.
- `where` est une condition SQL brute, appliquée telle quelle : c'est de la configuration de
  confiance, au même titre que le code. Elle n'existe que pour `null`, `empty`, `fixed`,
  `faker`. Une condition qui ne correspond à aucune ligne produit un avertissement.
- `custom` et `json` mettent à jour les lignes par clé primaire : la table doit en avoir une.
- Colonnes binaires (`blob`, `binary`…) : `faker`/`deterministic` refusés ; utilisez `null`,
  `fixed`, `keep` ou `custom`.

## Groupes de cohérence

```yaml
groups:
  email:     {kind: email, normalize: [trim, lower], domain: example.invalid}
  phone:     {kind: digits, normalize: [digits], keep_prefix: 2}
  last_name: {kind: faker, provider: last_name, normalize: [trim, lower, strip_accents]}
  reference: {kind: hex, length: 12}
  external:  {kind: uuid}
```

| Clé | Défaut | Signification |
|---|---|---|
| `kind` | requis | `email`, `faker`, `digits`, `hex`, `uuid` |
| `normalize` | `[trim]` | Étapes appliquées avant le calcul : `trim`, `lower`, `upper`, `digits`, `alnum`, `collapse_spaces`, `strip_accents` |
| `domain` | `example.invalid` | `email` : domaine des adresses produites (`<identifiant>.<suffixe>@<domaine>`) |
| `provider`, `args` | requis pour `faker` | Générateur Faker (initialisé par le condensat HMAC) |
| `length` | 32 | `hex` : longueur produite |
| `keep_prefix` | `0` (0–6) | `digits` : chiffres initiaux conservés (`2` garde « 06 ») ; le format d'origine (espaces, points, `+33`) est conservé |
| `skip_empty` | `true` | Une valeur vide après normalisation n'est pas transformée |

Principe : `valeur = générateur(HMAC-SHA256(clé, groupe ‖ valeur normalisée))`. Deux valeurs
égales après normalisation donnent le même résultat, dans toutes les colonnes et tables du
groupe : un e-mail partagé entre `users` et `contacts` reste partagé.

**Contrat de longueur** : la longueur produite est la plus petite longueur maximale des colonnes
du groupe, pour stocker la même valeur partout. Une colonne numérique exige un groupe `digits` ;
un groupe ne peut pas mélanger colonnes numériques et texte ; un groupe `email` exige au moins
`len(domain) + 9` caractères, un groupe `uuid` 36.

**Unicité** : un groupe est injectif par défaut, sauf `kind: faker` (noms, villes : espace de
sortie réduit). L'unicité est forcée dès qu'une colonne du groupe appartient à une clé unique.
En mode unique, les collisions sont vérifiées sur la valeur finale, insensible à la casse et aux
accents, et une valeur produite égale à une valeur d'origine du groupe est rejetée ; les entrées
sont attribuées dans l'ordre de leur condensat (résultat indépendant de l'ordre des tables).
Après 50 tentatives sans valeur libre, l'exécution échoue (code 4).

### Clé HMAC par exécution ou persistante

- `mapping.scope: run` (défaut) : clé aléatoire propre à chaque exécution, jamais écrite. Les
  valeurs changent à chaque exécution ; aucune table de correspondance n'existe.
- `mapping.scope: persistent` : clé lue dans `key_file`/`key_env` (≥ 32 caractères). Les
  pseudonymes sont stables d'une exécution à l'autre, ce qui permet de relier des jeux de
  données successifs. C'est de la **pseudonymisation** : quiconque détient la clé et une valeur
  d'origine peut recalculer le pseudonyme. Conservez la clé comme un secret (secret Docker,
  accès restreint, rotation documentée), jamais à côté des exports. Une mise à jour de Faker peut
  modifier les pseudonymes des groupes `email`/`faker`.

## Champs JSON

```yaml
metadata:
  strategy: json
  fields:
    contact.email: {strategy: deterministic, group: email}
    phones.*: {strategy: deterministic, group: phone}
    tags.*: keep
    visit: "null"
  others: redact          # keep | redact | null
  invalid_json: abort     # abort | null | empty_object
```

- Chemins séparés par `.` ; `*` correspond à n'importe quelle clé ou index de tableau. Un chemin
  qui désigne un objet ou un tableau applique la stratégie au sous-arbre entier.
- Stratégies de feuille : `keep`, `null`, `empty`, `fixed`, `faker` (aléatoire, non
  déterministe), `deterministic`.
- `others` s'applique aux feuilles non listées : `redact` remplace les chaînes par
  `[redacted]` et les nombres par `0` (booléens et `null` conservés), `null` les met à `null`,
  `keep` les conserve (la colonne est alors incluse dans le scan des données sensibles).
- `invalid_json` : un document illisible arrête l'exécution par défaut.

## Transformations personnalisées et hooks

Seul le code du paquet `db_anonymizer_plugins` (répertoire `plugins/`, copié dans l'image) et
listé dans `anonymization.plugins` est chargé ; rien n'est chargé depuis la configuration, une
URL ou un chemin. Toute modification d'un plugin impose de reconstruire l'image.

```python
from db_anonymizer.anonymizers.custom import HookContext, register_hook, register_transformer

@register_transformer("my_app.case_reference")
def case_reference(value, ctx, *, prefix="ANO"):
    # ctx.registry : groupes de cohérence ; ctx.table, ctx.column : position
    if value is None:
        return None
    return f"{prefix}-{ctx.registry.get('case_ref').map(str(value))[:12]}"

@register_hook("my_app.reset_test_accounts")
def reset_test_accounts(ctx: HookContext) -> None:
    ctx.db.execute("UPDATE users SET email = 'admin@example.invalid' WHERE id = 1")
    ctx.note("test account reset")   # message sans valeur, ajouté au rapport
```

- Transformateur : `fonction(valeur, ctx, **args)`, appelé pour chaque ligne ; une valeur
  identique à l'originale fait échouer la validation (tolérance 0 %). `ctx.registry.get(nom)`
  exige un groupe déclaré dans `groups`.
- Hook : reçoit `HookContext` (`phase`, `db`, `database`, `run_id`, `registry`, `note()`).
  Phases et bases accessibles : [configuration.md](configuration.md#hooks). Usages typiques :
  invalider isochrones et caches géographiques, supprimer les réponses de géocodage, neutraliser
  SMTP/SMS/webhooks, réinitialiser des comptes de test autorisés.
- Exemple complet : `plugins/db_anonymizer_plugins/demo.py`.

## Règles de couverture (mode strict)

Vérifiées par `plan`, `dry-run`, `export` et `sync` avant tout export de données :

- chaque table de la source a une entrée (les tables propres à l'outil `_dba_target`,
  `_dba_probe`, `_pynonymizer_seed_fake_data` sont ignorées) ; une table ou colonne de la
  stratégie absente du schéma est une erreur ;
- en `anonymize`, chaque colonne a une stratégie autre que `todo`, sauf les colonnes gérées par
  un `address_set` (qui ne doivent pas avoir de stratégie de colonne) ;
- `null` interdit sur `NOT NULL` ; constante (`empty`/`fixed` sans `where`) interdite sur une
  colonne `UNIQUE` ; valeur `fixed` trop longue ou texte sur colonne numérique refusés ;
- une colonne de clé étrangère (des deux côtés) doit être `keep` ou utiliser le **même groupe
  déterministe** des deux côtés ;
- une colonne générée n'accepte que `keep` (elle est recalculée) ;
- un `address_set` exige une clé primaire ;
- l'**empreinte du schéma** (`schema_fingerprint` : tables, types, nullabilité, clés, noms des
  triggers) doit correspondre. Après un changement de schéma, relisez la stratégie puis mettez
  à jour l'empreinte (affichée par `inspect` et `plan`).

Toute violation donne le code 3, avec la liste des éléments concernés. `strict_mode: false`
transforme les `todo` en avertissements mais n'est pas recommandé.

## Générer une stratégie

1. `inspect` : métadonnées, candidats sensibles, décisions requises.
2. `generate-strategy --output /data/reports/<nom>.generated.yml` : brouillon contenant
   l'empreinte, les groupes utilisés, une proposition par colonne détectée (heuristiques sur
   noms, types et commentaires), `keep` pour les clés et horodatages, `todo` pour le reste et
   pour les adresses, coordonnées, fichiers et identifiants externes.
3. Relecture humaine : remplacer chaque `todo`, vérifier aussi chaque `keep`, décider des tables
   signalées (sessions, jetons, journaux, caches, géocodage, isochrones, files de tâches),
   déclarer les `address_sets` et retirer leurs colonnes de `columns`.
4. `plan` jusqu'à `"ok": true`, puis `dry-run`.

## Contrôles de validation

Exécutés dans la base de travail après anonymisation et hooks, avant tout export ; un échec
bloque (code 4) et rien n'est publié.

| Contrôle | Règle |
|---|---|
| `schema` | Tables et colonnes attendues (hors `exclude`) |
| `row_counts` | Même nombre de lignes qu'avant anonymisation ; 0 pour `truncate`/`delete` |
| `foreign_keys` | Aucune ligne orpheline |
| `unique_constraints` | Aucun doublon |
| `not_null` | Aucun `NULL` dans une colonne `NOT NULL` |
| `policies_applied` | `truncate`/`delete` vides ; `null`/`empty`/`fixed` appliqués à toutes les lignes visées |
| `original_values:<table>.<colonne>` | Part des lignes ayant conservé leur valeur : 0 % pour `deterministic`, `custom` et colonnes de rue/coordonnées/identifiant BAN/géométrie/adresse complète ; 10 % pour `faker` ; colonne « catégorielle » (≤ 10 valeurs distinctes, par exemple civilité) : avertissement seulement |
| `sensitive_scan` | E-mails hors domaines autorisés, téléphones français, IBAN dans les colonnes texte conservées (échantillon de `sample_rows`) |
| `geographic` | Déplacements hors de l'anneau configuré |

La comparaison des valeurs d'origine repose sur des empreintes HMAC (clé aléatoire) par ligne :
aucune valeur n'est conservée. `validate` rejoue en lecture sur la destination les contrôles
de schéma connu, clés étrangères, unicité, politiques et données sensibles.
