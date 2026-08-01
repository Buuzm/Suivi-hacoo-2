# Suivi Hacoo — version Railway V6

Application privée de suivi des commandes Hacoo, accessible sur ordinateur et téléphone.

## Déploiement Railway

1. Importer les fichiers du dossier à la racine du dépôt GitHub.
2. Ajouter un volume persistant monté sur `/data`.
3. Ajouter les variables suivantes :
   - `APP_USERNAME` : identifiant de connexion
   - `APP_PASSWORD` : mot de passe
   - `SECRET_KEY` : longue chaîne aléatoire
   - `DATA_DIR` : `/data`
   - `COOKIE_SECURE` : `1`
4. Déployer puis générer un domaine Railway dans **Settings > Networking**.

## Actualisation automatique V6

- Préparation / emballage : toutes les **12 heures**
- Transit : toutes les **6 heures**
- Accepté au centre de distribution : toutes les **2 heures**
- Départ du centre de distribution : toutes les **1 heure**
- En cours de livraison : toutes les **45 minutes**
- Prêt pour le ramassage : toutes les **24 heures**
- Livré / récupéré : **aucune actualisation**
- Problème : toutes les **6 heures**
- Erreur ou statut inconnu : nouvelle tentative toutes les **3 heures**

## Sécurité et charge

- Maximum de **5 lectures Playwright simultanées** par défaut.
- Les autres commandes restent dans une file d'attente.
- Les commandes proches de l'arrivée passent en priorité.
- Un délai aléatoire de **10 à 30 secondes** répartit les ouvertures automatiques.
- Une même commande ne peut pas être ajoutée plusieurs fois à la file.
- **Actualiser tout** ne vérifie que les commandes dont le délai est écoulé.
- Le bouton individuel force la mise en file immédiate d'une commande.

Variables facultatives :

- `MAX_CONCURRENT_REFRESHES` : de 1 à 10, valeur recommandée `5`
- `REFRESH_JITTER_MIN_SECONDS` : valeur par défaut `10`
- `REFRESH_JITTER_MAX_SECONDS` : valeur par défaut `30`
- `DISABLE_BACKGROUND_CHECKER` : mettre `1` pour désactiver l'automatisation

## Lancement local

```bash
python -m pip install -r requirements.txt
playwright install chromium
APP_PASSWORD=mot-de-passe COOKIE_SECURE=0 python app.py
```

## Version 7 — Archives et lieu automatique

- Le point relais n'est plus demandé lors de l'ajout d'une commande.
- Dès que Hacoo expose un locker / point relais, il est enregistré automatiquement.
- Le bouton « Commande récupérée » déplace la commande dans Archives.
- Un statut Hacoo « livré / récupéré » archive également la commande automatiquement.
- Les commandes archivées ne sont plus actualisées.
- Une archive peut être restaurée ou supprimée définitivement.
- La suppression d'une archive ne supprime pas les délais déjà enregistrés dans `apprentissage.json`.
- L'interface indique le nombre de livraisons analysées par le moteur d'apprentissage.


## V7.1 — retrait par lieu
- Dans le filtre « À récupérer », affichage d’un sous-carré Total et d’un sous-carré par lieu.
- Un clic sur un lieu n’affiche que ses colis prêts.
- Le conseil de retrait combine toujours tous les lieux et tient compte des autres colis prévus dans les trois jours.


## Version 8.2

- bouton **Sauvegarder** dans l’en-tête ;
- export ZIP de `commandes.json`, `archives.json`, `apprentissage.json` et de leurs sauvegardes `.bak` ;
- numéro de version visible et ajouté aux diagnostics.

## V8.3 — stockage SQLite persistant

Les données ne sont plus enregistrées dans les fichiers JSON du dépôt GitHub. Elles sont stockées dans :

```text
/data/hacoo.db
```

Le dossier `/data` doit être un volume Railway persistant et la variable suivante doit rester configurée :

```text
DATA_DIR=/data
```

Au premier démarrage, la V8.3 importe automatiquement les éventuels fichiers existants :

- `/data/commandes.json`
- `/data/archives.json`
- `/data/apprentissage.json`
- leurs fichiers `.bak` si nécessaire

Une sauvegarde cohérente de la base est créée automatiquement dans `/data/backups` après l'ajout, la modification, l'archivage, la restauration ou la suppression d'une commande. Les 20 sauvegardes les plus récentes sont conservées.

Diagnostic :

```text
/api/storage-diagnostic
```

Il doit afficher `storage_engine: SQLite`, `database_path: /data/hacoo.db` et `writable: true`.


## V8.4 — sécurité anti-disparition
- DATA_DIR vide est automatiquement remplacé par `/data`.
- Une actualisation automatique ne peut plus archiver une commande.
- L’archivage exige le bouton « Commande récupérée ».


## V8.6 — récupération automatique sécurisée

- Une commande est archivée automatiquement seulement lorsque le dernier statut Hacoo confirme explicitement qu'elle a été remise au destinataire ou retirée par le client.
- Les statuts « Prêt pour le ramassage par le client », « Disponible au retrait » et équivalents restent dans l'onglet À récupérer.
- L'archivage automatique crée immédiatement une sauvegarde SQLite dans `/data/backups`.
- Le bouton manuel reste disponible comme solution de secours.
- La base reste forcée dans `/data/hacoo.db` afin de survivre aux redéploiements Railway.


## V8.6 — Code de retrait automatique YOPmail

- Quand une commande passe à « Prêt à être récupéré », l'application consulte automatiquement la boîte YOPmail associée.
- Elle cherche un e-mail de livraison contenant explicitement un code de retrait, un PIN ou un pickup code.
- Le code est affiché sur la commande et conservé dans SQLite ainsi que dans les archives.
- Tant que le code manque, une nouvelle vérification est programmée environ toutes les 30 minutes.
- Pour les domaines YOPmail alternatifs, ajouter leurs domaines dans la variable Railway `YOPMAIL_DOMAINS`, séparés par des virgules.
- Gmail, Outlook et autres boîtes protégées ne sont pas consultés : ils nécessitent une authentification OAuth dédiée.


## V8.7 — Détection élargie des codes de retrait

- Reconnaît aussi : code personnel, code d’ouverture, code de sécurité, code d’accès, code casier, code colis, PIN et mot de passe de retrait.
- Analyse le texte visible et le HTML de l’e-mail.
- Reconnaît davantage de transporteurs et formulations françaises.
- Exclut les dates, heures et longs numéros de suivi afin de limiter les faux codes.


## V8.8 — Correction du faux code PARTAGEZ

- priorité aux codes numériques placés près de « CODE DE RETRAIT » ;
- rejet de tous les mots purement alphabétiques comme PARTAGEZ ;
- nettoyage automatique des faux codes déjà stockés ;
- nouvelle recherche YOPmail automatique après nettoyage.
