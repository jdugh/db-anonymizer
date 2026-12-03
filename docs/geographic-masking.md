# Géomasquage (Donut Masking)

Les adresses sont remplacées par d'autres **adresses réelles de la Base Adresse Nationale**,
choisies dans un anneau autour de l'adresse d'origine. Tout le traitement est local : aucun
service de géocodage externe n'est appelé.

## Référentiel BAN

- Source : fichiers CSV départementaux `adresses-XX.csv.gz`, publiés sous **Licence Ouverte
  2.0** (Etalab). URL : `https://adresse.data.gouv.fr/data/ban/adresses/latest/csv/adresses-XX.csv.gz`.
- Téléchargement : `update-ban --departments 69,01,38`. Codes acceptés : `01` à `95` (`2A`,
  `2B` pour la Corse, pas `20`) et `971` à `978`. Les codes sont validés avant tout accès
  réseau.
- Vérifications par fichier : statut HTTP, taille annoncée (`Content-Length`), taille maximale,
  intégrité gzip complète, en-tête CSV exact, SHA-256 ; le fichier est écrit sous un nom
  temporaire puis renommé.
- `datasets/ban/raw/manifest.json` enregistre par département : URL, SHA-256, taille, `ETag`,
  `Last-Modified`, date de téléchargement, nombre de lignes. Relancer `update-ban` actualise les
  départements demandés.
- Seule l'image `anonymizer` (réseau `egress`) télécharge ; les fichiers ne contiennent que des
  données publiques.

## Index local

`build-ban-index` (option `--source-dir`, par défaut `<ban_dir>/raw`) construit
`<ban_dir>/ban-index.sqlite` : table des adresses, index spatial **SQLite R*Tree**, table des
communes (centroïde, nombre d'adresses, code postal), métadonnées (départements, SHA-256 des
sources, `Last-Modified`, date de construction, licence). Chaque fichier est contrôlé contre le
manifeste ; la construction se fait dans un fichier temporaire renommé à la fin. Les lignes
sans coordonnées sont ignorées.

Choix techniques : l'index est persistant, ouvert en lecture seule et jamais chargé
entièrement en mémoire. SciPy (arbre k-d en mémoire) n'est pas utilisé : le pré-filtrage par
boîte englobante R*Tree suffit, la distance exacte est ensuite calculée par `pyproj.Geod`
(distance **géodésique** WGS84 en mètres, valable en métropole et outre-mer ; les degrés ne
sont jamais traités comme des mètres).

Reconstruisez l'index après chaque `update-ban`. Le rapport d'exécution reprend les
métadonnées de l'index (`ban`).

## Algorithme

Pour chaque adresse à masquer :

1. boîte englobante conservatrice du cercle de rayon `max_distance_m` ; si elle contient plus
   de 20 000 adresses (ville dense, grand rayon), un sous-ensemble aléatoire uniforme de
   20 000 identifiants est tiré (l'uniformité du choix final est préservée, seul le nombre de
   candidats devient une estimation) ;
2. filtres : même département (`same_department`, défaut), même commune INSEE (`same_city`),
   même code postal (`same_postcode`) ; exclusion de l'adresse d'origine (identifiant BAN, ou
   numéro + voie + INSEE) ; exclusion de toute adresse portant le **même nom de voie**
   normalisé, quelle que soit la commune (`exclude_same_street`, défaut) ;
3. conservation des candidats dont la distance géodésique est dans
   `[min_distance_m, rayon]` ;
4. si au moins `min_candidates` candidats : **tirage uniforme** parmi eux (jamais « le plus
   proche »).

Le tirage est piloté par un générateur initialisé par HMAC (clé de l'exécution, nom du jeu
d'adresses, composantes de l'adresse) : deux lignes portant la même adresse reçoivent la même
adresse de remplacement au cours d'une exécution, et des remplacements différents d'une
exécution à l'autre avec `mapping.scope: run`.

## Jeux d'adresses (`address_sets`)

Un jeu d'adresses regroupe les colonnes d'une adresse d'une table ; elles sont mises à jour
ensemble, ligne par ligne, par clé primaire.

```yaml
address_sets:
  property_address:
    table: properties               # action anonymize, clé primaire obligatoire
    fields:
      housenumber: street_number
      rep: street_repetition
      street: street_name
      complement: address_complement
      full_address: full_address
      postcode: postcode
      city: city
      insee: insee_code
      lat: latitude
      lon: longitude
      geometry: location
      ban_id: ban_id
    full_address_template: "{housenumber}{rep} {street}, {postcode} {city}"
    complement: "null"              # null | empty | keep
    params:                         # surcharges facultatives des valeurs par défaut
      max_distance_m: 3000
      on_failure: expand_radius
```

| Rôle | Valeur écrite |
|---|---|
| `housenumber`, `rep`, `street` | Numéro, indice de répétition, nom de voie BAN |
| `postcode`, `city`, `insee` | Code postal, commune, code INSEE |
| `department`, `region` | Département, nom de la région |
| `lat`, `lon` | Coordonnées (7 décimales) |
| `ban_id` | Identifiant BAN |
| `geometry` | `POINT(lon lat)` |
| `full_address` | Rendu de `full_address_template` (rôles disponibles : `housenumber`, `rep`, `street`, `postcode`, `city`, `insee`, `department`, `region`, `lat`, `lon`, `ban_id`) |
| `complement` | Selon `complement` : `null` (défaut), `empty`, `keep` |

Règles :

- il faut `lat` + `lon` (ensemble), ou `street`/`full_address` ; une colonne ne peut avoir
  qu'un rôle et ne doit pas figurer aussi dans `columns` ;
- les colonnes numériques (`housenumber`, `postcode`, `insee`, `department`) reçoivent les
  chiffres de la valeur ; les textes sont tronqués à la taille de la colonne ;
- un complément seul (« 3e étage ») n'est pas localisable : seule la politique `complement`
  s'applique ; une ligne sans aucune composante n'est pas modifiée ;
- `params` peut surcharger `min_distance_m`, `max_distance_m`, `same_department`, `same_city`,
  `same_postcode`, `min_candidates`, `exclude_same_street`, `on_failure`,
  `on_missing_coordinates` ; `max_expansions` et `expansion_factor` ne sont réglables que dans
  `anonymization.geographic`.

### Géométrie

Seul le SRID **4326** (WGS84) est pris en charge (`geometry_srid`, pas de reprojection). La
lecture et l'écriture imposent l'ordre des axes longitude-latitude
(`axis-order=long-lat`), quel que soit l'ordre par défaut de MySQL 8 pour le SRID 4326. La
colonne doit être de type `POINT` ou `GEOMETRY`.

## Machine d'états (fail-closed)

| Situation | Comportement |
|---|---|
| Coordonnées présentes (`lat`/`lon` ou `geometry`) | Donut |
| Coordonnées absentes, `on_missing_coordinates: geocode` (défaut) | Géocodage local BAN (voie + numéro, sinon centroïde de la voie), puis Donut |
| Géocodage impossible ou `on_missing_coordinates: abort` | Arrêt (code 4) ; si `on_failure: nullify`, mise à `NULL` |
| `on_missing_coordinates: nullify` | Tous les champs du jeu à `NULL` |
| Moins de `min_candidates` candidats, `on_failure: abort` (défaut) | Arrêt (code 4) |
| `on_failure: expand_radius` | Rayon maximal multiplié par `expansion_factor` jusqu'à `max_expansions` fois (le rayon minimal est conservé), puis arrêt |
| `on_failure: city_centroid` | Adresse synthétique au centroïde de la commune, sans numéro ni voie (arrêt si la commune est inconnue) |
| `on_failure: nullify` | Tous les champs du jeu à `NULL` ; refusé si une colonne est `NOT NULL` |

Le géocodeur local refuse les cas ambigus (même nom de voie dans plusieurs communes d'un code
postal). `same_department` exige un département connu (colonne, code INSEE ou code postal) ;
`same_city` exige le code INSEE, `same_postcode` le code postal.

Aucune composante de l'adresse d'origine n'est conservée silencieusement : la validation
contrôle que les colonnes de rue, adresse complète, coordonnées, identifiant BAN et géométrie
ne contiennent plus leur valeur d'origine (tolérance 0 %) et qu'aucun déplacement n'est sorti de
l'anneau.

## Métriques du rapport

La section `geographic` du rapport contient uniquement des agrégats : nombre d'adresses
déplacées (`moved`), centroïdes (`city_centroid`), mises à `NULL` (`nullified`), géocodées
(`geocoded`), échecs de géocodage (`geocode_failed`), absences de candidats (`no_candidate`),
changements de commune et de département, collisions (plusieurs adresses d'origine envoyées sur
la même adresse), distances (min, max, moyenne, médiane), distribution par département avant et
après, violations de l'anneau.

## Limites

- Le Donut Masking **réduit** le risque de réidentification, il ne le supprime pas. Combiné à
  d'autres attributs (surface, dates, montants, effectifs), un bien peut rester identifiable.
- En zone peu dense, peu d'adresses existent dans l'anneau : `abort` est le comportement sûr ;
  agrandir le rayon dégrade l'utilité, `city_centroid` agrège toutes les adresses d'une commune
  au même point et peut se trouver à moins de `min_distance_m` de l'adresse d'origine.
- La distribution géographique est approximativement conservée (même département par défaut),
  les distances entre biens proches ne le sont pas.
- Les données dérivées des adresses (isochrones, caches de géocodage, distances précalculées,
  données réglementaires liées à l'adresse) ne sont pas recalculées : traitez-les par
  `truncate` ou par un hook.
- Seule la BAN est utilisée : adresses hors France non prises en charge.

## Évolutions envisagées

Stratégies par groupes géographiques (déplacement conjoint de biens liés), pondération par
densité, autres référentiels ou systèmes de coordonnées, intégration d'un calcul d'isochrones.
Aucune n'est disponible en V1.
