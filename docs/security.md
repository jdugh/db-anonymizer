# Sécurité

## Modèle de menace

| Risque | Exemple |
|---|---|
| Modification de la source | Compte avec droits d'écriture, trigger exécuté, erreur de configuration |
| Écrasement d'une mauvaise base | Production désignée comme destination, alias DNS, faute de frappe |
| Fuite de données brutes | Dump brut sur disque, message d'erreur MySQL contenant une valeur, logs, rapports |
| Anonymisation incomplète | Colonne ajoutée au schéma, champ libre ou JSON oublié, valeur d'origine restée en place |
| Effets de bord | Trigger, événement ou routine importé ; vue référençant la production |
| Contact de vrais clients | Préproduction envoyant des e-mails, SMS ou webhooks avec des données anonymisées mais des configurations réelles |
| Exécution concurrente ou interrompue | Deux `sync` simultanés ; publication interrompue relancée à l'aveugle |

## Source

- Compte dédié en lecture seule (`SELECT`, `SHOW VIEW`). `check` et chaque exécution analysent
  `SHOW GRANTS` : un droit d'écriture sur la base source bloque (`require_readonly_source`,
  défaut) ou produit un avertissement.
- Sessions ouvertes en `SET SESSION TRANSACTION READ ONLY` ; export par
  `mysqldump --single-transaction --skip-lock-tables` (aucun verrou de table).
- Option `validation.verify_source_unchanged` : `CHECKSUM TABLE … EXTENDED` avant et après ;
  une différence fait échouer l'exécution (code 3). À réserver aux sources figées : une
  application qui écrit pendant l'exécution provoque un échec, y compris après une publication
  réussie.
- La source et la base de travail doivent être des serveurs différents (`server_uuid`), et
  source/destination ne peuvent pas désigner la même base.

## Destination

Avant toute opération destructive :

1. le nom de la base ne doit correspondre à aucun motif de `deny_destination_patterns`
   (`prod`, `production`, `prd`, `live`, bases système par défaut) ;
2. la destination doit figurer dans `safety.allowed_destinations` (hôte, port, base) avec son
   `server_uuid`, comparé à `@@server_uuid` du serveur réellement joint (insensible aux alias
   DNS et aux adresses IP) ; un serveur de `forbidden_server_uuids` est toujours refusé ;
3. la base doit contenir la **table sentinelle** `_dba_target`, créée explicitement par
   `mark-destination`, dont le contenu (`<project>:<base>`) doit correspondre au projet ; une
   base non marquée, comme la production, ne peut pas être écrasée ;
4. `sync`, `mark-destination` et `restore` exigent `--confirm <base>@<8 premiers caractères du
   server_uuid>` (sauf `sync --scheduled`, autorisé seulement si `sync.schedule_enabled: true`) ;
5. les droits du compte destination sont vérifiés, puis la destination est sauvegardée ;
6. sous verrou consultatif MySQL (`GET_LOCK`), l'identité et la sentinelle sont **revérifiées
   immédiatement avant la suppression**, puis une **sonde de capacités** crée et supprime une
   table de test (après la sauvegarde) ;
7. après import : contrôle des nombres de lignes et des clés étrangères ; en cas d'échec,
   restauration automatique depuis la sauvegarde (une seule tentative, jamais de relance de
   l'import).

`dry-run` et `export` ne lisent jamais le secret de la destination et ne s'y connectent pas
(vérifié par un test de bout en bout avec un secret inexistant). Seul `sync` peut construire
l'objet de publication. Recommandation : ne fournissez pas le secret destination aux
environnements qui n'exécutent que ces commandes.

### Journal de publication

`workspace/publication.journal.json` suit les états `backup_done`, `destination_modified`,
puis `published`, `restored` ou `restore_failed`. Tout état autre que `published`, `restored`
ou `acknowledged` (y compris un journal illisible) signifie que l'état de la destination est
incertain : `check` le signale et **tout `sync` est refusé** jusqu'à une décision explicite :
`restore` d'une sauvegarde, ou `cleanup --acknowledge-publication` après vérification manuelle.

`GET_LOCK` ne protège que contre une autre exécution de l'outil, pas contre l'application de
destination : publiez dans une fenêtre de maintenance (application arrêtée). Les écritures
effectuées pendant la fenêtre peuvent être perdues par une restauration.

## Confinement des données brutes

- **Aucun fichier de dump brut n'est écrit par l'outil** : `mysqldump` (source) → filtre Python →
  `mysql` (base de travail), en flux.
- `datadir` et `tmpdir` de `workspace-db` sur `tmpfs` de taille limitée ; `TMPDIR` de
  l'anonymizer (`/data/workspace/tmp`) sur `tmpfs` ; dump du `dry-run` écrit dans ce `tmpfs`
  puis supprimé ; `umask 077` ; core dumps désactivés (`ulimit -c 0`).
- `workspace-db` : réseau Docker `internal` (aucun accès Internet ni à la destination), aucun
  port publié, binlog et planificateur d'événements désactivés, `local_infile` désactivé.
  Compte `anonymizer` limité aux bases `anon_%` ; les bases orphelines ne sont supprimées que si
  l'outil a enregistré leur création ; `cleanup` refuse tout chemin hors du workspace.
- La sortie d'erreur de `mysql`, `mysqldump` et Pynonymizer n'est jamais journalisée telle
  quelle : seuls le code d'erreur MySQL et un message dont les littéraux entre guillemets et
  les longs nombres sont masqués sont conservés (un message MySQL peut contenir une valeur :
  `Duplicate entry '…'`).
- Logs : identifiants uniquement (tables, colonnes, compteurs), filtre de masquage des secrets ;
  traces d'exception réduites au type sauf en `DEBUG` (littéraux masqués).
- Rapports : noms, compteurs, empreintes ; jamais de valeur de données (vérifié par un test).
- Mots de passe : jamais dans les arguments des processus ; fichiers d'options MySQL `0600`
  dans un répertoire privé ; Pynonymizer reçoit un `HOME` privé avec `.my.cnf` et un
  environnement expurgé.

Ce n'est pas une garantie d'absence totale sur disque : swap, couches Docker, journaux du
moteur MySQL peuvent conserver des fragments.

## Filtre du flux SQL (fail-closed)

- `mysqldump` est lancé avec `--skip-triggers --skip-routines --skip-events
  --set-gtid-purged=OFF`.
- Les lignes `INSERT INTO` (une instruction par ligne dans le format `mysqldump`) passent sans
  être interprétées.
- Les clauses `DEFINER` des vues sont retirées et `SQL SECURITY INVOKER` imposé.
- Toute autre ligne contenant, hors littéraux, `TRIGGER`, `PROCEDURE`, `FUNCTION`, `EVENT`,
  `DATABASE`, `USE`, `DELIMITER`, `GRANT`, `OUTFILE`, `INFILE`, `SET GLOBAL`, etc. **arrête**
  le traitement. Les métadonnées GTID sont supprimées.
- Les vues référençant une autre base sont refusées à l'analyse du schéma.

Le même filtre s'applique au dump anonymisé avant publication. Les sauvegardes de la
destination (contenu propre à la destination) sont restaurées avec ses triggers et routines,
`DEFINER` retiré.

## Objets MySQL

| Objet | Traitement |
|---|---|
| Triggers, routines, événements de la source | Jamais copiés ; comptés en avertissement dans le rapport |
| Vues | Copiées (`objects.views: import`) sans `DEFINER`, en `SQL SECURITY INVOKER` ; refusées si elles référencent une autre base |
| Tables `truncate`/`exclude` | Lignes jamais exportées |
| Objets de la destination | Sauvegardés (triggers, routines, événements inclus) puis supprimés avant import |

## Gestion des secrets

- `secrets/*.txt` et `.env` sont ignorés par Git ; secrets Docker montés dans `/run/secrets/`.
- Comptes distincts imposés pour source, destination et base de travail.
- Clé de correspondance persistante (si utilisée) : secret dédié, jamais dans le dépôt.
- Sauvegardes : chiffrement `age` facultatif vers des destinataires publics ; l'identité privée
  reste hors du serveur.

## Conteneurs et chaîne d'approvisionnement

- `anonymizer`/`scheduler` : UID 10001 non-root, système de fichiers racine en lecture seule,
  `cap_drop: [ALL]`, `no-new-privileges`, `config/` et `strategies/` en lecture seule ; le
  socket Docker n'est jamais monté (planification par Supercronic dans le conteneur).
- Images de base épinglées (`python:3.12.x-slim-bookworm`, `mysql:8.4.x`), Supercronic
  vérifié par SHA-256, dépendances Python verrouillées (`uv.lock`), Faker épinglé.
- CI : `pip-audit --strict` sur les dépendances, Trivy sur l'image (échec sur vulnérabilité
  HIGH/CRITICAL corrigeable).
- Plugins et hooks : uniquement du code livré dans l'image (`db_anonymizer_plugins`) et listé
  dans la configuration ; les conditions `where` sont du SQL de confiance.

## Protections à mettre en place dans l'application de destination

Modifier les données ne garantit pas l'absence d'envoi externe : une préproduction peut
envoyer des e-mails à `example.invalid` sans conséquence, mais aussi utiliser des adresses
présentes dans des champs non identifiés, des files de tâches, des fichiers ou sa propre
configuration. À appliquer dans l'application et l'infrastructure :

- serveur SMTP de test (par exemple Mailpit) ou transport de messagerie désactivé, configuré
  dans l'environnement de l'application et non dans la base ;
- fournisseurs SMS, notifications push et webhooks désactivés ou pointés vers des bouchons ;
- règles de sortie réseau (pare-feu, proxy) n'autorisant que les services nécessaires ;
- clés d'API de production absentes de l'environnement de préproduction ;
- tâches planifiées et files de messages vidées ou désactivées au démarrage ;
- comptes de test explicitement créés ou réinitialisés par un hook (`post_anonymize`).

Côté données, l'outil fournit les moyens de neutraliser ce qui est stocké en base : groupes
`email` vers `example.invalid`, téléphones transformés, `"null"` pour jetons et secrets, `fixed`
avec `where` pour les paramètres SMTP/SMS/webhooks, `truncate` des sessions et files de tâches,
`preserve_destination_tables` pour les configurations propres à la destination.

## Limites

- Aucun effacement sécurisé : SSD, couches Docker, swap, fichiers supprimés.
- La détection de données sensibles (génération de stratégie, scan de validation) est
  heuristique : ce n'est pas une garantie. Les textes libres, fichiers et binaires exigent une
  décision explicite.
- Le contrôle « lecture seule » analyse `SHOW GRANTS` du compte : les droits obtenus par des
  **rôles**, les révocations partielles ou les droits au niveau des tables ne sont pas
  analysés finement. Le compte doit être créé lecture seule par construction.
- Une source de type dump est une **entrée de confiance** : les lignes `INSERT INTO` ne sont pas
  analysées. Son impact est limité à la base de travail.
- Le géomasquage et les pseudonymes réduisent le risque de réidentification sans l'annuler :
  les données doivent être considérées comme pseudonymisées tant qu'une analyse de risque n'a
  pas conclu autrement. L'outil ne garantit pas la conformité RGPD.
- Publication directe : destination incohérente pendant l'import ; voir
  [mysql-ovh.md](mysql-ovh.md) pour l'évolution prévue.
