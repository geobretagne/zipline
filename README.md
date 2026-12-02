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