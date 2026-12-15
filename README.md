# zipline - copie d'un dashboard Superset d'une instance à une autre

Exporte un dashboard d'une instance Superset source, l'adapte à l'instance cible, puis l'importe sur la cible.
Tout se règle dans le `.env` ; le lancement se fait sans argument.

---

## Fonctionnement

1. **Connexion** aux deux instances, chacune avec son propre mode d'authentification.
2. **Export** depuis la source du dashboard dont le titre est indiqué dans `DASHBOARD`.
3. **Transformation du zip**, en mémoire :
   - la base de données de la source est remplacée par celle de la cible : **même nom par défaut**,
     ou le nom indiqué dans `CIBLE_BASE` ; la connexion existante sur la cible est conservée telle quelle ;
   - références d'identifiants propres à la source retirées des graphiques ;
   - dashboard importé en brouillon.
4. **Import** sur la cible en trois temps : datasets, puis graphiques, puis dashboard, avec écrasement
   des éléments de même UUID.
5. **Vérification** du dashboard importé sur la cible (voir [Tests effectués](#tests-effectués)).

Aucun mot de passe n'est écrit dans un fichier : ils sont demandés au premier lancement puis enregistrés
dans le coffre de Windows (Gestionnaire d'identification). Un mot de passe refusé est retiré du coffre et
redemandé au lancement suivant. Les sessions ouvertes sur les instances ne durent que le temps du lancement.

---

## Mise en place

### 1. Dépendances

```powershell
& "C:\chemin\vers\python.exe" -m pip install -r requirements.txt
```

Sur le réseau DREAL, ajouter `--proxy http://<hôte>:<port>`.

### 2. Fichier `.env`

Copier `.env.exemple` en `.env` (dans le dossier du script), puis le remplir. Le `.env` n'est pas versionné.

```ini
DASHBOARD=test_dataetat

SOURCE_URL=https://geobretagne.fr/superset
SOURCE_AUTH=basic
SOURCE_LOGIN=identifiant_source
SOURCE_HEADERS='{"X-Server-Select": "beta"}'

CIBLE_URL=https://superset.dataregion.fr
CIBLE_AUTH=keycloak
CIBLE_LOGIN=identifiant_cible
CIBLE_BASE=databretagne_clea
```

| Variable | Rôle |
|---|---|
| `DASHBOARD` | Titre exact du dashboard sur la source |
| `SOURCE_URL` / `CIBLE_URL` | Adresse de chaque instance |
| `SOURCE_AUTH` / `CIBLE_AUTH` | Mode d'authentification (voir ci-dessous) |
| `SOURCE_LOGIN` / `CIBLE_LOGIN` | Identifiant sur chaque instance (inutile en mode `cookie`) |
| `SOURCE_HEADERS` / `CIBLE_HEADERS` | En-têtes HTTP en plus, en JSON entre apostrophes (facultatif) |
| `CIBLE_BASE` | Nom de la base sur la cible, **seulement s'il diffère** de celui de la source (facultatif) |

### 3. Lancement

```powershell
python zipline.py
```

Au premier lancement, les mots de passe de la source et de la cible sont demandés (avec confirmation), puis enregistrés.

---

## Modes d'authentification

Pour savoir lequel utiliser, ouvrir l'instance dans un navigateur en navigation privée :

| Ce qui s'affiche | Mode |
|---|---|
| Petite fenêtre du navigateur demandant identifiant et mot de passe | `basic` |
| Redirection vers une page de connexion externe (`/realms/` dans l'adresse) | `keycloak` |
| Page de connexion de Superset (`/login/`) | `db` |
| Aucun ne fonctionne (double authentification…) | `cookie` : valeur du cookie `session` copiée depuis le navigateur connecté (F12 → Application → Cookies) |

---

## Tests effectués

### Avant l'import

| Test | En cas d'échec |
|---|---|
| Variables obligatoires présentes dans le `.env` | Arrêt : variable introuvable |
| Mode d'authentification reconnu (`basic`, `keycloak`, `db`, `cookie`) | Arrêt : mode inconnu |
| `SOURCE_HEADERS` / `CIBLE_HEADERS` en JSON valide | Arrêt : JSON invalide |
| Connexion acceptée par chaque instance | Arrêt ; le mot de passe enregistré est retiré du coffre et redemandé au lancement suivant |
| Utilisateur reconnu par Superset (`/api/v1/me/`), pour ne pas travailler en anonyme | Arrêt (vérification ignorée sur les anciennes versions sans cette route) |
| Dashboard `DASHBOARD` présent sur la source, et un seul de ce titre | Arrêt : dashboard introuvable, ou liste des id en double |
| Base présente sur la cible (même nom, ou `CIBLE_BASE`) | Arrêt : base introuvable |
| Chaque appel à l'API (export, import…) réussi | Arrêt avec le code HTTP, l'adresse et le début de la réponse |

### Après l'import

| Test | Méthode | En cas d'échec |
|---|---|---|
| Dashboard importé retrouvé sur la cible | Recherche par titre | Arrêt |
| Chaque graphique de la source présent dans le dashboard importé | Comparaison, par nom, des graphiques de l'export et de ceux du dashboard sur la cible (`/api/v1/dashboard/{id}/charts`) | Erreur : graphique absent |
| Chaque graphique s'exécute sans erreur | Requête enregistrée du graphique (dans l'export de la source) rejouée sur le dataset de la cible (`/api/v1/chart/data`), sans rien enregistrer | Erreur : message renvoyé par Superset (colonne absente, table introuvable, connexion à la base refusée…) |

Résultat affiché :

- tout est bon : `Terminé : N graphique(s) importé(s), aucune erreur détectée.` ;
- erreurs : `[ERREUR] Import effectué, mais X erreur(s) sur la cible`, puis chaque graphique et son
  erreur ; l'import reste en place et le script se termine avec le **code 1** ;
- graphique sans requête enregistrée dans l'export (graphique ancien, jamais réenregistré, ou type
  ancien comme deck.gl) : signalé `[ATTENTION] … non vérifié(s)`. Pour qu'il soit vérifié, l'ouvrir
  puis l'enregistrer sur la source.

Limite : les graphiques sont rapprochés par nom. Deux graphiques de même nom dans le dashboard
peuvent voir leurs requêtes interverties pendant le test.

### Erreurs courantes

| Message | Cause |
|---|---|
| `aucune entrée dans pg_hba.conf pour l'hôte …` | Le serveur Superset de la cible n'a pas le droit de se connecter au serveur PostgreSQL : ligne à ajouter dans `pg_hba.conf` par l'administrateur de la base, ou connexion de la base à corriger sur la cible. Le bouton *Tester la connexion* de la base dans Superset permet de le vérifier. |
| `Import dataset : échec 500` (page HTML) | Erreur interne de Superset, détail dans ses logs. Causes fréquentes : connexion à la base refusée (cas ci-dessus), ou dataset déjà présent sur la cible avec un autre UUID (même table, même schéma, même base). |

---

## Utilisation sur un autre poste

Rien n'est propre à un poste. Il faut :

1. **Python 3** et les dépendances (`pip install -r requirements.txt`) ;
2. **le `.env`**, avec **le login de la personne** dans `SOURCE_LOGIN` et `CIBLE_LOGIN` ;
3. **un accès réseau aux deux instances** (sur un poste DREAL, au besoin `HTTPS_PROXY`) ;
4. **des droits sur les deux instances** : export sur la source, import sur la cible.

Les mots de passe sont enregistrés dans le coffre de la session Windows de chaque utilisateur :
chacun les saisit une fois, ils ne passent pas d'un poste ou d'un utilisateur à l'autre.

---

## À savoir

- La base doit déjà exister sur la cible : seul son **nom** est nécessaire, pas ses identifiants de connexion.
- Le titre du dashboard doit être unique sur la source.
- L'import écrase les datasets, graphiques et dashboard de même UUID déjà présents sur la cible.
- La base de la cible doit être joignable par le serveur Superset de la cible : sans cela, l'import des
  datasets ou les graphiques échouent.