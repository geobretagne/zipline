# zipline - copie de dashboards Superset d'une instance à une autre

Exporte un ou plusieurs dashboards (ou graphiques, ou datasets) d'une instance Superset source,
les adapte à l'instance cible, puis les importe sur la cible.

---

## Fonctionnement

1. **Connexion** aux deux instances, chacune avec son propre mode d'authentification.
2. **Export** depuis la source : le dashboard est retrouvé par son titre, son slug ou son identifiant.
3. **Transformation du zip**, en mémoire :
   - chaque base de données de la source est remplacée par la base d'arrivée sur la cible
     (retrouvée par son nom, puis par son UUID) ; la connexion existante de la cible est conservée telle quelle ;
   - schémas renommés si besoin ;
   - références d'identifiants propres à la source retirées des graphiques ;
   - dashboards importés en brouillon (sauf `--publier`).
4. **Import** sur la cible, en trois temps : datasets, puis graphiques, puis dashboards, avec écrasement
   des éléments de même UUID.

Aucun mot de passe n'est écrit dans un fichier : ils sont demandés au premier lancement puis enregistrés
dans le coffre de Windows (Gestionnaire d'identification). Les sessions ouvertes sur les instances ne
durent que le temps du lancement.

---

## Mise en place

### 1. Dépendances

```powershell
& "C:\chemin\vers\python.exe" -m pip install -r requirements.txt
```

Sur le réseau DREAL, ajouter `--proxy http://<hôte>:<port>`.

### 2. Fichier `.env`

À placer dans le dossier du script. Ne pas le versionner.

```ini
# ===== Source (export) =====
SOURCE_URL=https://geobretagne.fr/superset
SOURCE_AUTH=basic
SOURCE_LOGIN=identifiant_source
SOURCE_HEADERS='{"X-Server-Select": "beta"}'

# ===== Cible (import) =====
CIBLE_URL=https://superset.dataregion.fr
CIBLE_AUTH=keycloak
CIBLE_LOGIN=identifiant_cible

# ===== Quoi copier, et vers quelle base =====
DASHBOARD=Titre du dashboard
BASE_CIBLE=databretagne_clea
```

### 3. Premier lancement

```powershell
python zipline.py
```

Les mots de passe de la source et de la cible sont demandés (avec confirmation), puis enregistrés.

---

## Modes d'authentification

À choisir par instance avec `<PRÉFIXE>_AUTH`. Pour savoir lequel utiliser, ouvrir l'instance dans un
navigateur en navigation privée :

| Ce qui s'affiche | Mode |
|---|---|
| Petite fenêtre du navigateur demandant identifiant et mot de passe | `basic` |
| Redirection vers une page de connexion externe (`/realms/` dans l'adresse) | `keycloak` |
| Page de connexion de Superset (`/login/`) | `db` |
| Aucun ne fonctionne (double authentification…) | `cookie` : valeur du cookie `session` copiée depuis le navigateur connecté (F12 → Application → Cookies) |

---

## Options

### Ligne de commande

| Option | Effet |
|---|---|
| *(aucun argument)* | Copie le ou les dashboards de `DASHBOARD` |
| `zipline.py 58 "Titre" mon-slug` | Copie les éléments indiqués (prioritaire sur `DASHBOARD`) |
| `--type chart` / `--type dataset` | Copie des graphiques ou des datasets au lieu de dashboards (éléments à donner en argument) |
| `--source X` / `--cible Y` | Utilise les variables `X_…` / `Y_…` du `.env` (défaut : `SOURCE`, `CIBLE`) |
| `--publier` | Publie les dashboards importés (défaut : brouillon) |
| `--zip-seul` | Écrit le zip transformé dans le dossier courant, sans rien importer |
| `--oublier` | Supprime les mots de passe enregistrés de la source et de la cible, puis les redemande |

### Variables du `.env`

| Variable | Rôle |
|---|---|
| `<PRÉFIXE>_URL` | Adresse de l'instance (obligatoire) |
| `<PRÉFIXE>_AUTH` | `basic`, `keycloak`, `db` ou `cookie` (défaut : `basic`) |
| `<PRÉFIXE>_LOGIN` | Identifiant (inutile en mode `cookie`) |
| `<PRÉFIXE>_HEADERS` | En-têtes HTTP en plus, en JSON entre apostrophes (facultatif) |
| `DASHBOARD` | Dashboard(s) copié(s) sans argument : titre, slug ou id ; plusieurs séparés par `;` |
| `BASE_CIBLE` | Nom de la base d'arrivée sur la cible ; toutes les bases de l'export y sont rattachées |
| `CORRESPONDANCE_BASES` | `'{"base source": "base cible"}'` : si l'export utilise plusieurs bases (prioritaire sur `BASE_CIBLE`) |
| `CORRESPONDANCE_SCHEMAS` | `'{"schéma source": "schéma cible"}'` : si les schémas ont un autre nom sur la cible |
| `URI_BASES` | `'{"base cible": "postgresql+psycopg2://utilisateur@hôte:5432/base"}'` : base absente de la cible, à créer ; son mot de passe est demandé puis enregistré |

---

## Utilisation sur un autre poste

Rien n'est propre à un poste : aucun chemin en dur, `.env` cherché à partir du dossier du script,
mots de passe dans le coffre du poste. Sur un autre poste, il faut :

1. **Python 3** et les dépendances (`pip install -r requirements.txt`, avec le proxy sur le réseau DREAL) ;
2. **le `.env`** copié à côté de `zipline.py`, avec **le login de la personne** dans `SOURCE_LOGIN` et
   `CIBLE_LOGIN` (il ne contient aucun mot de passe) ;
3. **un accès réseau aux deux instances** (sur un poste DREAL, au besoin `HTTPS_PROXY`) ;
4. **des droits sur les deux instances** : export sur la source, import sur la cible, avec le compte de la personne.

Les mots de passe sont enregistrés dans le coffre de **la session Windows** de chaque utilisateur :
chacun les saisit une fois au premier lancement, ils ne passent pas d'un poste ou d'un utilisateur à l'autre.
Le script fonctionne aussi sous macOS et Linux (Trousseau ou coffre du bureau) ; sur un serveur Linux sans
interface graphique, `keyring` peut ne trouver aucun coffre.

---

## À savoir

- La base d'arrivée doit exister sur la cible (sauf `URI_BASES`) ; seul son **nom** est nécessaire, pas ses identifiants de connexion.
- Un mot de passe refusé est retiré du coffre et redemandé au lancement suivant.
- L'import écrase les datasets, graphiques et dashboards de même UUID déjà présents sur la cible.
- Les noms de schéma écrits dans le SQL des datasets virtuels ne sont pas modifiés par `CORRESPONDANCE_SCHEMAS`.