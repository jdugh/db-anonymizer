# Projet : DB Anonymizer

## 1. Contexte et objectif

Je souhaite développer un outil open source, autonome, auto-hébergé et conteneurisé permettant de copier automatiquement une base de données MySQL vers une autre base de données, tout en anonymisant les données sensibles.

Le cas d'utilisation principal est la synchronisation régulière d'une base de production vers un environnement de préproduction ou de développement.

Ce projet doit être générique et réutilisable pour plusieurs applications et clients d'Abitdevs. Le premier cas d'utilisation concret sera le CRM de mon client Union Diag.

Dans un premier temps, je souhaite tester l'intégralité du fonctionnement sur mon environnement de développement local, sous Windows avec Docker Desktop, sans aucune connexion à une base de production.

À terme, l'outil sera probablement installé sur un VPS Linux dédié aux sauvegardes.

## 2. Principes directeurs

- Privilégier les composants open source, gratuits et maintenus.
- Ne pas réinventer les fonctionnalités déjà disponibles dans Pynonymizer.
- Utiliser Python pour l'orchestration et les fonctionnalités complémentaires.
- Utiliser Docker et Docker Compose pour faciliter le déploiement.
- Ne nécessiter aucune interface graphique dans la première version.
- Utiliser des fichiers YAML pour la configuration.
- Ne jamais modifier la base de données source.
- Ne jamais transférer de données non anonymisées vers la destination.
- Adopter une approche stricte de la sécurité : en cas de doute ou d'erreur, interrompre le traitement.
- Ne transmettre aucune donnée sensible à un service externe.
- Concevoir une architecture modulaire, maintenable, documentée et testable.
- Permettre l'ajout ultérieur de nouvelles stratégies d'anonymisation et de nouveaux moteurs de bases de données, sans surdimensionner la V1.

Les commentaires techniques et le code seront en anglais. La documentation utilisateur sera en français.

## 3. Analyse préalable des composants

Avant de commencer le développement, étudier précisément :

- Pynonymizer : https://github.com/rwnx/pynonymizer
- Faker : https://github.com/joke2k/faker
- Base Adresse Nationale : https://adresse.data.gouv.fr/
- SciPy, notamment les index spatiaux.
- PyProj pour les transformations de coordonnées.
- Les outils natifs MySQL pour les exports et imports.

Vérifier notamment :

- Les dernières versions stables et leur maintenance.
- Les licences.
- Les versions MySQL supportées.
- Les possibilités d'intégration de Pynonymizer dans un workflow Python.
- Les stratégies d'anonymisation disponibles nativement.
- La possibilité d'intervenir sur une base de travail intermédiaire avant son export définitif.
- Les possibilités de transformations déterministes et cohérentes entre plusieurs tables.

Ne pas supposer l'existence de fonctionnalités, d'API ou d'options CLI sans les vérifier dans la documentation ou le code source.

Si une limitation de Pynonymizer nécessite une adaptation de l'architecture, la documenter et privilégier une solution simple, robuste et maintenable.

## 4. Architecture technique

Prévoir une architecture Docker Compose comprenant les composants suivants.

### 4.1. Service anonymizer

Conteneur Python responsable de :

- La lecture et la validation de la configuration.
- La vérification des connexions aux bases.
- L'export de la base source.
- L'orchestration des traitements Pynonymizer.
- L'exécution des stratégies Python complémentaires.
- La validation des données transformées.
- La sauvegarde de la destination.
- La publication des données anonymisées.
- La gestion des erreurs.
- La génération des rapports.
- Le nettoyage des ressources temporaires.

Pynonymizer pourra être intégré directement dans ce conteneur ou dans un conteneur distinct, selon les conclusions de l'analyse technique.

### 4.2. Service MySQL temporaire

Instance MySQL servant exclusivement de base de travail intermédiaire.

Cette instance doit :

- Être isolée dans un réseau Docker.
- Ne pas exposer de port publiquement.
- Utiliser une version MySQL configurable et compatible avec la source.
- Être initialisée ou nettoyée à chaque exécution.
- Ne pas conserver inutilement les données brutes après un traitement.
- Ne jamais être accessible par l'application de préproduction.

Étudier les possibilités de stockage temporaire en mémoire ou sur un espace disque sécurisé, en fonction du volume des données.

### 4.3. Référentiel géographique local

Prévoir un volume contenant les données de la Base Adresse Nationale ainsi que les index nécessaires aux recherches spatiales.

Les données BAN doivent être téléchargeables et actualisables indépendamment des traitements d'anonymisation.

Aucun géocodage externe ne doit être réalisé avec des adresses issues de la production.

### 4.4. Environnement de démonstration

Fournir un environnement Docker Compose de démonstration indépendant comprenant :

- Une base MySQL source fictive.
- Une base MySQL destination.
- Une base MySQL de travail.
- Un jeu de données synthétiques.
- Une configuration d'anonymisation fonctionnelle.

Ce mode de démonstration doit permettre de tester l'ensemble du workflow sans disposer d'une base externe.

## 5. Connexions aux bases de données

L'outil doit permettre de configurer indépendamment les connexions source et destination.

Les configurations suivantes doivent toutes être supportées :

- Deux bases sur une même instance MySQL.
- Deux bases sur deux instances MySQL différentes.
- Deux bases locales.
- Une source distante et une destination distante.
- Une source distante et une destination locale.
- Une source fournie sous la forme d'un dump SQL existant.

Dans le cas concret d'Union Diag, les bases de production et de préproduction sont actuellement hébergées sur la même instance OVH Web Cloud Databases.

À court terme, la préproduction sera déplacée vers une autre instance MySQL OVH.

Ce changement devra nécessiter uniquement une modification de la configuration de connexion, sans modification du code.

Prévoir :

- La prise en charge de TLS, avec vérification des certificats.
- Des comptes MySQL distincts pour la source et la destination.
- Un compte source disposant uniquement des droits nécessaires à la lecture et à l'export.
- Des droits d'écriture limités exclusivement à la base de destination.
- Une gestion sécurisée des identifiants par variables d'environnement ou Docker Secrets.
- Une vérification préalable des versions MySQL et des droits disponibles.
- Un mode de test de connexion non destructif.

La vérification de l'identité des bases doit tenir compte des alias DNS et ne pas se limiter à comparer textuellement les noms d'hôtes.

## 6. Workflow complet de synchronisation

Implémenter le workflow suivant :

1. Charger et valider la configuration.
2. Acquérir un verrou empêchant les exécutions concurrentes.
3. Vérifier les connexions et les droits MySQL.
4. Vérifier que la source et la destination ne correspondent pas à la même base.
5. Analyser le schéma de la source.
6. Vérifier que toutes les tables et colonnes disposent d'une politique de traitement.
7. Réaliser un export cohérent de la source ou récupérer un dump existant.
8. Restaurer les données dans l'instance MySQL de travail.
9. Exécuter les transformations Pynonymizer.
10. Exécuter les stratégies Python complémentaires.
11. Supprimer ou neutraliser les secrets et les configurations sensibles.
12. Vérifier l'intégrité et la cohérence des données transformées.
13. Générer un dump anonymisé.
14. Sauvegarder la base de destination existante.
15. Publier les données anonymisées dans la destination.
16. Effectuer les contrôles post-import.
17. Générer un rapport d'exécution.
18. Nettoyer les données et ressources temporaires.
19. Libérer le verrou d'exécution.

En cas d'erreur avant la publication, la destination doit rester inchangée.

En cas d'échec pendant la publication, prévoir une procédure de restauration de la destination.

Étudier une stratégie de publication via une base intermédiaire lorsque les droits MySQL le permettent. Ne pas supposer qu'un import MySQL complet peut être effectué dans une transaction atomique, notamment en présence de DDL.

Documenter les limites et les éventuelles périodes d'indisponibilité de la destination.

Prévoir une stratégie de publication compatible avec les restrictions d'un MySQL managé OVH.

## 7. Anonymisation standard

Utiliser autant que possible Pynonymizer pour les traitements standards.

L'outil devra permettre de configurer les transformations suivantes :

- Prénoms.
- Noms.
- Civilités.
- Raisons sociales.
- Adresses email.
- Numéros de téléphone.
- Dates de naissance.
- Identifiants personnels.
- SIRET et SIREN, selon leur sensibilité.
- Coordonnées bancaires.
- Adresses IP.
- Identifiants externes.
- URLs sensibles.
- Commentaires.
- Champs de texte libre.
- Champs JSON.
- Noms de fichiers.
- Mots de passe et hashes.
- Tokens d'authentification.
- Clés API.
- Secrets applicatifs.

Prévoir différentes politiques :

- Conservation explicite.
- Remplacement par une valeur fixe.
- Génération aléatoire.
- Génération via Faker.
- Transformation déterministe.
- Remplacement par NULL.
- Suppression du contenu.
- Vidage d'une table.
- Exclusion d'une table.
- Transformation personnalisée Python.
- Transformation géographique.

Respecter les types SQL, les longueurs maximales, les contraintes NOT NULL, les contraintes d'unicité et les clés étrangères.

Prévoir la possibilité d'utiliser Faker avec la locale française `fr_FR`.

Les identifiants techniques nécessaires aux relations entre les tables pourront être conservés lorsqu'ils ne présentent pas de risque de réidentification incompatible avec l'objectif du traitement.

## 8. Cohérence entre les tables

Il est indispensable de pouvoir conserver la cohérence des données anonymisées entre plusieurs tables.

Exemple :

Une adresse email identique présente dans les tables utilisateurs, apporteurs d'affaires et contacts doit pouvoir être remplacée par une même adresse fictive.

Prévoir :

- Des groupes de transformations partageant une même correspondance.
- La gestion des collisions.
- La conservation des contraintes d'unicité.
- Une normalisation configurable des valeurs avant transformation.
- La cohérence entre plusieurs colonnes ou plusieurs tables.
- La possibilité de préserver les correspondances au sein d'une même exécution.

Par défaut, ne pas conserver durablement de table de correspondance entre valeurs originales et valeurs anonymisées.

Une éventuelle stabilité entre plusieurs exécutions devra être optionnelle, reposer sur un mécanisme cryptographique approprié et faire l'objet d'une documentation spécifique concernant les risques de pseudonymisation.

Ne pas utiliser de simples hashes non salés sur les emails ou les données facilement devinables.

Pour les emails fictifs, utiliser par défaut un domaine réservé tel que `example.invalid`.

## 9. Anonymisation géographique

### 9.1. Contexte métier

Le CRM Union Diag exploite des données géographiques pour :

- Calculer des isochrones avec OpenRouteService.
- Regrouper géographiquement des dossiers.
- Calculer des distances.
- Rechercher des biens immobiliers dans un périmètre.
- Analyser la proximité entre des diagnostiqueurs et des biens.
- Exploiter des données réglementaires dépendant de la localisation.

Il ne faut donc pas remplacer les adresses de production par des adresses aléatoires situées à l'autre bout de la France.

L'objectif est de préserver approximativement la distribution géographique et les regroupements des données tout en réduisant les risques de réidentification.

### 9.2. Utilisation de la Base Adresse Nationale

Utiliser un référentiel local issu de la BAN.

Prévoir :

- Le téléchargement de données nationales ou départementales.
- La sélection des départements nécessaires.
- La mise à jour du référentiel.
- Le suivi de la date et de la version des données.
- La vérification de l'intégrité des téléchargements.
- La construction d'un index spatial performant.
- La persistance des index sur disque.
- Une consommation mémoire raisonnable.

Ne pas charger inutilement toutes les adresses françaises en mémoire.

Étudier les formats de stockage et d'indexation les plus adaptés, par exemple SQLite avec RTree ou des index spatiaux SciPy associés à un stockage persistant.

### 9.3. Stratégie Donut Masking

Implémenter une stratégie sélectionnant une adresse de substitution existante dans un anneau géographique autour de l'adresse initiale.

Paramètres configurables :

- Distance minimale de déplacement : 500 mètres par défaut.
- Distance maximale de déplacement : 5 000 mètres par défaut.
- Conservation du département.
- Conservation facultative de la commune.
- Conservation facultative du code postal.
- Nombre minimal d'adresses candidates.
- Exclusion systématique de l'adresse originale.
- Conservation éventuelle du type de territoire.
- Cohérence des substitutions pour les adresses identiques.
- Gestion configurable des cas sans candidat.

Les distances doivent être calculées correctement en mètres, en utilisant une projection appropriée ou un calcul géodésique. Ne pas assimiler directement des degrés de latitude et longitude à des mètres.

La sélection ne doit pas privilégier systématiquement l'adresse la plus proche.

### 9.4. Cohérence des champs géographiques

Lors du remplacement d'une adresse, mettre à jour de manière cohérente l'ensemble des champs associés :

- Numéro de rue.
- Indice de répétition.
- Nom de rue.
- Complément d'adresse.
- Adresse complète.
- Code postal.
- Commune.
- Code INSEE.
- Département.
- Région, si disponible.
- Latitude.
- Longitude.
- Identifiant BAN, si utilisé.
- Géométrie MySQL, si utilisée.

Les champs représentant une adresse doivent être traités comme un ensemble cohérent, et non comme des colonnes indépendantes.

Prévoir une configuration permettant de mapper les différents champs de la BAN vers les colonnes d'une table.

### 9.5. Adresses non géocodées

Lorsqu'une adresse source ne dispose pas de coordonnées GPS, prévoir une recherche dans le référentiel BAN local à partir des informations disponibles.

Ne jamais transmettre l'adresse originale à un service externe.

En cas d'échec, appliquer une politique configurable :

- Interrompre le traitement.
- Remplacer par une adresse synthétique cohérente à l'échelle de la commune.
- Élargir progressivement le rayon lorsque cela est autorisé.
- Supprimer les informations géographiques concernées.

Par défaut, interrompre le traitement si aucune stratégie sûre ne peut être appliquée.

Ne jamais conserver silencieusement l'adresse originale.

### 9.6. Conservation des regroupements géographiques

Dans la V1, utiliser principalement la stratégie Donut Masking.

Prévoir une architecture permettant d'ajouter ultérieurement :

- Le déplacement par groupes géographiques.
- Le déplacement collectif avec variation individuelle.
- Des stratégies tenant compte de la densité locale.
- Des stratégies de géomasquage adaptatif.

Ne pas implémenter obligatoirement ces stratégies avancées dans la V1.

### 9.7. Validation géographique

Produire des indicateurs permettant d'évaluer :

- La distance minimale des déplacements.
- La distance maximale.
- La distance moyenne et médiane.
- Le nombre d'adresses sans candidat.
- Le nombre d'adresses dont la commune a changé.
- Le nombre d'adresses dont le département a changé.
- Le nombre de collisions.
- L'évolution de la distribution géographique.
- L'évolution de la proximité entre les points, sur un échantillon configurable.

Attention : un déplacement de 500 mètres à 5 kilomètres ne garantit pas une anonymisation irréversible. L'outil ne doit pas prétendre garantir automatiquement la conformité RGPD.

Les données doivent être considérées comme potentiellement pseudonymisées tant que le risque de réidentification n'a pas été évalué.

## 10. Données dérivées et règles métier

Prévoir un mécanisme de hooks Python exécutés avant ou après les transformations standards.

Cela permettra notamment de :

- Invalider les isochrones existantes.
- Vider les caches géographiques.
- Supprimer les anciennes réponses de géocodage.
- Invalider les distances précalculées.
- Supprimer ou recalculer les données réglementaires liées aux adresses.
- Neutraliser les configurations SMTP.
- Désactiver les webhooks.
- Supprimer les tokens de production.
- Réinitialiser certains comptes de test.
- Appliquer les règles spécifiques à une application.

Prévoir des hooks de pré-export et de post-import si nécessaire.

Les hooks doivent être explicitement autorisés et provenir du code de confiance du projet. Ne pas exécuter arbitrairement du code téléchargé ou contenu dans la configuration.

Il n'est pas nécessaire d'intégrer OpenRouteService directement dans la V1.

## 11. Protection des environnements de test

La synchronisation ne doit pas permettre à l'environnement de destination de contacter accidentellement de véritables clients.

Prévoir des mécanismes pour :

- Remplacer toutes les adresses email susceptibles d'être utilisées pour des envois.
- Neutraliser les numéros de téléphone.
- Supprimer les tokens et sessions existantes.
- Réinitialiser les mots de passe ou rendre les comptes inutilisables.
- Créer ou conserver des comptes de test explicitement autorisés.
- Supprimer les secrets de production.
- Neutraliser les configurations SMTP, SMS et webhooks stockées en base.
- Préserver les configurations propres à la destination lorsque cela est nécessaire.

Documenter les protections qui doivent également être appliquées dans l'application elle-même, notamment le blocage des communications sortantes ou l'utilisation d'un serveur SMTP de test.

Ne pas considérer que la seule modification des données garantit l'absence d'envoi externe.

## 12. Configuration YAML

Créer un format de configuration générique et documenté.

Exemple indicatif, à adapter après l'analyse technique :

```yaml
version: 1

project: union-diag

source:
  type: mysql
  host: ${SOURCE_DB_HOST}
  port: 3306
  database: ${SOURCE_DB_NAME}
  username: ${SOURCE_DB_USER}
  password_env: SOURCE_DB_PASSWORD
  tls:
    enabled: true
    verify: true

destination:
  type: mysql
  host: ${DEST_DB_HOST}
  port: 3306
  database: ${DEST_DB_NAME}
  username: ${DEST_DB_USER}
  password_env: DEST_DB_PASSWORD
  tls:
    enabled: true
    verify: true

workspace:
  cleanup: true

anonymization:
  strict_mode: true
  locale: fr_FR
  strategy_file: strategies/union-diag.yml

  geographic:
    enabled: true
    provider: BAN
    strategy: donut
    min_distance_m: 500
    max_distance_m: 5000
    same_department: true
    same_city: false
    same_postcode: false
    min_candidates: 20
    consistent_mapping: true
    on_failure: abort

validation:
  check_schema: true
  check_foreign_keys: true
  check_unique_constraints: true
  check_sensitive_data: true
  check_geographic_consistency: true

sync:
  backup_destination: true
  abort_on_error: true
  schedule_enabled: false
  schedule: "0 3 * * 0"

logging:
  level: INFO
  format: json
```

Les valeurs sont indicatives. Ce fichier n'est pas supposé correspondre à la syntaxe native de Pynonymizer.

Séparer autant que possible :

- La configuration des connexions.
- Les règles d'anonymisation.
- Les règles métier.
- Les secrets.
- Les paramètres d'exécution.

Valider strictement la configuration, par exemple avec Pydantic.

Refuser les paramètres inconnus ou incohérents.

## 13. Analyse automatique du schéma MySQL

Implémenter une commande permettant d'analyser une base existante sans la modifier.

Utiliser notamment `INFORMATION_SCHEMA` pour identifier :

- Les tables.
- Les colonnes.
- Les types SQL.
- Les contraintes.
- Les clés primaires.
- Les clés étrangères.
- Les index uniques.
- Les vues.
- Les colonnes générées.
- Les triggers.
- Les procédures stockées et événements, lorsqu'ils sont accessibles.

Prévoir une détection heuristique des colonnes potentiellement sensibles à partir :

- Du nom des tables.
- Du nom des colonnes.
- Du type des colonnes.
- Des commentaires SQL, si disponibles.
- Des relations entre les tables.

Par exemple :

- `email`
- `mail`
- `firstname`
- `lastname`
- `nom`
- `prenom`
- `telephone`
- `phone`
- `adresse`
- `address`
- `latitude`
- `longitude`
- `password`
- `token`
- `secret`
- `iban`

Générer un fichier YAML initial proposant des stratégies pour les colonnes détectées.

Ce fichier devra être soumis à une validation humaine avant utilisation.

Les colonnes non reconnues doivent être marquées comme nécessitant une décision explicite, et non automatiquement considérées comme non sensibles.

En mode strict, toute nouvelle table ou colonne non catégorisée doit bloquer la synchronisation.

Prévoir une empreinte du schéma permettant de détecter les évolutions entre deux exécutions.

Ne jamais afficher de données réelles dans le rapport d'analyse du schéma.

## 14. Interface CLI

Fournir une CLI claire et documentée, par exemple avec Typer ou Click.

Commandes souhaitées :

```bash
# Vérifier la configuration et les connexions
docker compose run --rm anonymizer check

# Analyser le schéma source
docker compose run --rm anonymizer inspect

# Générer un fichier de stratégies initial
docker compose run --rm anonymizer generate-strategy

# Télécharger ou mettre à jour les données BAN
docker compose run --rm anonymizer update-ban

# Construire les index géographiques
docker compose run --rm anonymizer build-ban-index

# Tester le workflow sans modifier la destination
docker compose run --rm anonymizer dry-run

# Générer uniquement un dump anonymisé
docker compose run --rm anonymizer export

# Synchroniser la source vers la destination
docker compose run --rm anonymizer sync

# Vérifier une base déjà anonymisée
docker compose run --rm anonymizer validate

# Consulter les rapports
docker compose run --rm anonymizer reports

# Nettoyer les ressources temporaires
docker compose run --rm anonymizer cleanup
```

Ces commandes sont des propositions à implémenter.

Prévoir des options permettant de sélectionner le fichier de configuration et le niveau de logs.

La commande `dry-run` doit être incapable de modifier la destination, même en cas d'erreur de configuration.

Une commande de simulation légère pourra également être proposée pour vérifier la configuration et estimer les traitements sans exporter les données.

## 15. Planification automatique

Prévoir deux modes d'exécution :

### Mode manuel

Déclenchement depuis la CLI.

### Mode automatique

Déclenchement selon une expression CRON configurable.

Étudier une solution simple et robuste :

- Supercronic dans un service Docker dédié.
- CRON ou timer systemd sur l'hôte.
- Autre solution équivalente, si elle est justifiée.

La planification doit être désactivée par défaut, notamment dans l'environnement de développement local.

Prévoir :

- Un verrou d'exécution.
- Des codes de retour explicites.
- Une gestion correcte des interruptions.
- Des timeouts configurables.
- Des tentatives de reconnexion limitées pour les erreurs transitoires.
- L'absence de relance automatique d'une opération destructive dont l'état est incertain.

Ne pas exposer le socket Docker au conteneur uniquement pour gérer la planification.

## 16. Sécurité

La sécurité est une exigence centrale.

Implémenter au minimum :

- Aucun droit d'écriture sur la source.
- Des identifiants distincts pour la source et la destination.
- Un blocage si les deux connexions désignent la même base.
- Une liste explicite des destinations autorisées.
- Une protection contre les noms de bases et configurations manifestement dangereux.
- Une validation préalable avant toute opération destructive.
- La gestion sécurisée des secrets.
- L'exclusion des secrets du dépôt Git.
- L'absence de données personnelles dans les logs.
- L'absence de mots de passe dans les arguments visibles des processus.
- La protection des dumps temporaires.
- Le nettoyage des données brutes après traitement.
- Des conteneurs non-root lorsque cela est possible.
- Des réseaux Docker isolés.
- Des images Docker avec versions maîtrisées.
- Une analyse des dépendances et vulnérabilités.
- La protection contre les injections SQL.
- La vérification TLS des connexions distantes.
- Une protection contre les exécutions concurrentes.

Traiter également les objets MySQL susceptibles de poser des problèmes de sécurité ou de compatibilité :

- Triggers.
- Événements planifiés.
- Vues.
- Clauses DEFINER.
- Procédures stockées.
- Fonctions.
- Références à des bases externes.

Les événements MySQL et les traitements susceptibles de déclencher des effets de bord doivent être désactivés dans l'environnement temporaire.

Ne pas importer automatiquement des objets susceptibles de provoquer des communications externes ou de référencer la production.

Le nettoyage ne doit jamais pouvoir supprimer un volume ou un répertoire extérieur au workspace prévu.

Ne pas promettre un effacement physique sécurisé des données sur SSD ou dans les couches Docker. Privilégier la minimisation, l'isolation et le chiffrement des espaces temporaires.

## 17. Sauvegardes et restauration

Avant de remplacer les données de destination, créer une sauvegarde permettant un retour arrière.

Prévoir :

- Une compression des dumps.
- Un calcul d'empreinte pour vérifier leur intégrité.
- Une rétention configurable.
- Une possibilité de chiffrement.
- Une procédure documentée de restauration.
- Une vérification de l'espace disque disponible.
- Une vérification préalable que la sauvegarde est exploitable.
- Une commande de restauration explicite et protégée.

Distinguer clairement :

- Les dumps bruts issus de la source.
- Les dumps anonymisés.
- Les sauvegardes de la destination.

Ne pas intégrer obligatoirement de stockage cloud dans la V1.

## 18. Validation des données

Avant publication, vérifier notamment :

- L'intégrité du schéma.
- La présence des tables attendues.
- Le nombre de lignes par table, en tenant compte des exclusions prévues.
- Les contraintes de clés étrangères.
- Les contraintes d'unicité.
- Les contraintes NOT NULL.
- La compatibilité des types.
- La cohérence des transformations inter-tables.
- La cohérence des adresses.
- Les distances de déplacement géographique.
- La suppression des secrets.
- L'application effective des politiques d'anonymisation.
- L'absence de valeurs originales dans les champs devant obligatoirement être modifiés.

La détection heuristique des données sensibles est une protection complémentaire, et non une garantie absolue.

Les champs JSON, les textes libres et les champs binaires doivent faire l'objet de politiques spécifiques.

En cas d'échec d'un contrôle bloquant, ne pas publier les données dans la destination.

## 19. Rapports d'exécution

Produire des rapports lisibles en console et exportables au format JSON.

Chaque rapport doit contenir :

- Un identifiant d'exécution.
- La date de début et de fin.
- La durée totale.
- La durée de chaque étape.
- Le nombre de tables traitées.
- Le nombre de lignes traitées.
- Le nombre de transformations par stratégie.
- Les statistiques géographiques.
- Les avertissements.
- Les erreurs.
- Les résultats des validations.
- Le statut final.
- Les versions des composants.
- La version de la configuration utilisée.
- La version du référentiel BAN.

Ne jamais inclure les valeurs originales des données sensibles dans les rapports.

Prévoir ultérieurement une notification par email ou webhook, sans l'imposer dans la V1.

## 20. Organisation du dépôt

Proposer une structure proche de celle-ci, à adapter si nécessaire :

```text
db-anonymizer/
├── docker-compose.yml
├── docker-compose.demo.yml
├── docker-compose.dev.yml
├── Dockerfile
├── .dockerignore
├── .gitignore
├── .env.example
├── pyproject.toml
├── README.md
├── LICENSE
├── CHANGELOG.md
├── CLAUDE.md
│
├── config/
│   ├── example.yml
│   └── demo.yml
│
├── strategies/
│   ├── example.yml
│   └── demo.yml
│
├── src/
│   └── db_anonymizer/
│       ├── cli.py
│       ├── config.py
│       ├── orchestrator.py
│       ├── database.py
│       ├── schema_inspector.py
│       ├── backup.py
│       ├── validation.py
│       ├── reporting.py
│       ├── security.py
│       ├── locking.py
│       │
│       ├── anonymizers/
│       │   ├── base.py
│       │   ├── pynonymizer.py
│       │   ├── deterministic.py
│       │   ├── geographic.py
│       │   └── custom.py
│       │
│       ├── geographic/
│       │   ├── ban_downloader.py
│       │   ├── ban_repository.py
│       │   ├── spatial_index.py
│       │   ├── geocoder.py
│       │   └── metrics.py
│       │
│       └── hooks/
│
├── datasets/
├── workspace/
├── backups/
├── reports/
│
├── demo/
│   └── seed.sql
│
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── security/
│   └── e2e/
│
└── docs/
    ├── architecture.md
    ├── installation.md
    ├── configuration.md
    ├── strategies.md
    ├── geographic-masking.md
    ├── security.md
    ├── mysql-ovh.md
    ├── testing.md
    └── troubleshooting.md
```

Les répertoires contenant des données, des dumps, des sauvegardes et des rapports d'exécution doivent être exclus de Git.

## 21. Tests automatisés

Utiliser pytest et mettre en place des tests unitaires, d'intégration et de bout en bout.

Couvrir notamment :

- La validation de la configuration.
- Les connexions MySQL.
- La détection d'une source identique à la destination.
- La détection des alias de connexion dangereux.
- L'impossibilité de modifier la source.
- L'impossibilité de modifier la destination en mode dry-run.
- Les transformations standards.
- Les transformations déterministes.
- La cohérence entre plusieurs tables.
- Les contraintes d'unicité.
- Les clés étrangères.
- La sélection d'une adresse dans un rayon configurable.
- La distance minimale de déplacement.
- La cohérence des champs géographiques.
- Les cas sans adresse candidate.
- Les champs JSON.
- Les changements de schéma.
- Les erreurs Pynonymizer.
- L'échec d'un import.
- La restauration de la destination.
- Les exécutions concurrentes.
- L'absence de secrets dans les logs.
- Le nettoyage des fichiers temporaires.
- La présence de triggers ou d'objets MySQL dangereux.

Utiliser uniquement des données fictives dans les tests automatisés.

Prévoir un petit référentiel géographique de test afin de pouvoir exécuter les tests sans télécharger la BAN complète.

Les tests ne doivent dépendre ni d'une connexion OVH ni de données réelles.

## 22. Qualité du code et CI/CD

Prévoir :

- Typage Python.
- Ruff pour le linting et le formatage.
- Vérification statique des types.
- Pytest.
- Gestion reproductible des dépendances.
- Analyse des dépendances vulnérables.
- Analyse des images Docker avec Trivy.
- Pipeline CI exécutant les tests et les contrôles de qualité.
- Documentation des décisions d'architecture importantes.

Privilégier la simplicité et éviter les abstractions prématurées.

## 23. Documentation

Le README doit permettre à un développeur de :

1. Cloner le dépôt.
2. Configurer les variables d'environnement.
3. Construire les images Docker.
4. Lancer l'environnement de démonstration.
5. Analyser une base MySQL.
6. Générer une configuration de stratégies.
7. Télécharger les données BAN nécessaires.
8. Exécuter un dry-run.
9. Générer un dump anonymisé.
10. Synchroniser une base de destination.
11. Consulter les rapports.
12. Restaurer une sauvegarde.
13. Ajouter une stratégie personnalisée.
14. Configurer une exécution automatique.

Fournir des exemples de commandes compatibles avec Windows PowerShell et Linux Bash.

Documenter notamment l'accès à une instance MySQL installée directement sur Windows depuis un conteneur Docker Desktop, via `host.docker.internal` lorsque cela est approprié.

Documenter également le futur déploiement sur un VPS Linux et la connexion à des instances OVH Web Cloud Databases.

## 24. Premier test sur ma base de développement locale

Après avoir validé le fonctionnement de l'environnement de démonstration, je souhaite pouvoir utiliser ma véritable base de développement locale comme source.

Le scénario sera le suivant :

- Source : ma base CRM de développement locale.
- Destination : une nouvelle base locale dédiée aux tests d'anonymisation.
- Base de travail : instance MySQL temporaire Docker.
- Planification automatique : désactivée.
- Connexions aux bases de production : interdites.
- Publication : uniquement sur déclenchement manuel.

Je fournirai ultérieurement le schéma de ma base CRM.

Ne pas inventer les noms des tables et colonnes spécifiques à Union Diag.

Préparer un processus permettant d'analyser ce schéma, de proposer une première configuration et de me signaler les décisions nécessitant une validation humaine.

Le premier test sur ma base devra obligatoirement commencer par un dry-run, puis par la génération d'un dump anonymisé, avant toute autorisation de synchronisation vers la destination.

## 25. Périmètre de la V1

Fonctionnalités obligatoires :

- Support MySQL.
- Docker Compose.
- Intégration de Pynonymizer.
- Orchestration Python.
- Configuration YAML.
- Analyse du schéma.
- Génération assistée des stratégies.
- Transformations standards.
- Transformations cohérentes entre tables.
- Hooks métier.
- Géomasquage BAN.
- Validation des données.
- Dry-run.
- Export anonymisé.
- Synchronisation vers une destination.
- Sauvegarde et restauration.
- Planification automatique facultative.
- Rapports.
- Tests.
- Documentation.
- Environnement de démonstration.

Fonctionnalités hors périmètre de la V1 :

- Interface web.
- Support PostgreSQL.
- Gestion centralisée de plusieurs projets via une interface.
- Intelligence artificielle pour la détection des données personnelles.
- Stockage cloud des sauvegardes.
- Notifications avancées.
- Stratégies complexes de déplacement par groupes géographiques.
- Intégration directe à OpenRouteService.

## 26. Méthode de développement attendue

Tu es responsable de la conception et du développement principal du projet.

Commence par :

1. Examiner l'environnement de développement disponible.
2. Étudier Pynonymizer et les composants externes.
3. Identifier les contraintes et risques techniques.
4. Définir précisément l'architecture.
5. Rédiger un plan d'implémentation dans `docs/implementation-plan.md`.
6. Rédiger la documentation d'architecture initiale.
7. Initialiser le dépôt Git s'il ne l'est pas déjà.
8. Implémenter le projet progressivement.
9. Ajouter les tests au fur et à mesure.
10. Exécuter les tests.
11. Valider le workflow complet dans l'environnement de démonstration.
12. Documenter les résultats et les limitations restantes.

Ne te limite pas à produire une architecture théorique ou du pseudo-code : je souhaite obtenir un outil réellement fonctionnel.

Travaille par étapes cohérentes, avec des commits Git explicites lorsque l'environnement le permet.

Tu peux prendre de manière autonome les décisions techniques non bloquantes, en les documentant.

En revanche, demande une validation explicite avant toute action destructive, toute connexion à une base non locale ou tout traitement de données réelles.

Si Codex est disponible, utilise-le comme reviewer indépendant et avocat du diable, notamment pour :

- La validation de l'architecture.
- La sécurité du workflow.
- Les risques d'écrasement de la production.
- La gestion des erreurs.
- Les risques de fuite de données.
- La qualité du géomasquage.
- La couverture des tests.

Claude reste responsable du développement principal. Codex intervient principalement pour les revues critiques. Ne pas considérer une revue comme réalisée si Codex n'a pas effectivement été exécuté.

## 27. Critères d'acceptation

Le projet sera considéré comme fonctionnel lorsque je pourrai :

- Lancer l'environnement de démonstration avec Docker Compose.
- Analyser une base MySQL source.
- Générer et personnaliser les règles d'anonymisation.
- Anonymiser les données personnelles.
- Remplacer les adresses par des adresses BAN situées dans un rayon configurable.
- Préserver les relations entre les tables.
- Générer un dump anonymisé.
- Synchroniser une base source vers une destination.
- Vérifier que la source n'a jamais été modifiée.
- Vérifier qu'un dry-run ne modifie pas la destination.
- Bloquer la synchronisation lorsqu'une colonne non catégorisée apparaît.
- Bloquer la publication lorsque les validations échouent.
- Restaurer la destination en cas d'échec.
- Consulter les rapports.
- Exécuter les tests automatisés avec succès.
- Comprendre les limitations de sécurité et d'anonymisation restantes.

À la fin du développement, produire un bilan précisant les fonctionnalités réellement implémentées, les tests réellement exécutés, leurs résultats et les éventuelles limitations.

Commence maintenant par l'analyse technique et le plan d'implémentation, puis poursuis le développement de l'outil.