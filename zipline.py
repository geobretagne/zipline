"""
Copie de tableaux de bord, graphiques ou datasets d'une instance Superset à une autre.

Principe :
  1. connexion aux deux instances (mode d'authentification réglable par instance) ;
  2. export des éléments demandés depuis la source (zip Superset) ;
  3. transformation du zip, en mémoire :
     - chaque base de données de la source est remplacée par son équivalent sur la cible
       (même nom par défaut, ou correspondance indiquée dans le .env) ;
     - schémas renommés si besoin, dashboards dépubliés, références d'identifiants retirées ;
  4. import sur la cible en plusieurs temps (datasets, puis graphiques, puis dashboards),
     chaque étape avec écrasement, pour que les modifications soient bien reportées.

Utilisation :
    python zipline.py                         (dashboard(s) indiqué(s) par DASHBOARD dans le .env)
    python zipline.py 58
    python zipline.py "Qualité de l'eau" mon-slug 12
    python zipline.py 301 302 --type chart
    python zipline.py 58 --source GEOBZH --cible DATAREGION --publier
    python zipline.py 58 --zip-seul          (prépare le zip transformé sans l'importer)

    python zipline.py 58 --oublier           (ressaisir les mots de passe enregistrés)

Fichier .env (préfixes SOURCE et CIBLE par défaut, modifiables avec --source / --cible).
Aucun mot de passe dans ce fichier : ils sont demandés au premier lancement puis enregistrés
dans le coffre du système (Gestionnaire d'identification de Windows, via keyring).
    SOURCE_URL=https://geobretagne.fr/superset
    SOURCE_AUTH=basic                 # basic | keycloak | db | cookie
    SOURCE_LOGIN=...
    SOURCE_HEADERS='{"X-Server-Select": "beta"}'     # facultatif

    CIBLE_URL=https://superset.dataregion.fr
    CIBLE_AUTH=keycloak
    CIBLE_LOGIN=...

    # Dashboard(s) copié(s) quand aucun argument n'est donné (titre, slug ou id ; plusieurs séparés par « ; ») :
    DASHBOARD=Titre du dashboard

    # Base d'arrivée : toutes les bases de l'export pointeront vers elle (sinon : même nom que la source)
    CIBLE_BASE=nom de la base sur la cible

    # Facultatif :
    CORRESPONDANCE_BASES='{"nom base source": "nom base cible"}'   # si l'export utilise plusieurs bases
    CORRESPONDANCE_SCHEMAS='{"schema_source": "schema_cible"}'
    URI_BASES='{"nom base cible": "postgresql+psycopg2://utilisateur@hote:5432/base"}'
        -> uniquement pour une base absente de la cible, qui sera alors créée ;
           le mot de passe de la base est demandé et enregistré dans le coffre, pas écrit ici.

Modes d'authentification :
    basic    : authentification HTTP basique (devant Superset ou gérée par Superset)
    keycloak : page de connexion Keycloak (OpenID Connect) remplie par le script
    db       : compte local Superset, jeton JWT via /api/v1/security/login
    cookie   : cookie « session » copié depuis un navigateur connecté (demandé, puis enregistré
               dans le coffre comme un mot de passe)

Entrées du coffre : service « pipeline-superset:<hôte> », identifiant = login (ou « cookie »),
et service « pipeline-superset-base:<hôte cible> », identifiant = nom de la base pour URI_BASES.
"""

import argparse
import getpass
import html
import io
import json
import os
import re
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

import keyring
import requests
from dotenv import load_dotenv
from keyring.errors import KeyringError, PasswordDeleteError
from ruamel.yaml import YAML

load_dotenv()

# type : (route de l'API, colonne du titre, valeur de « type » dans metadata.yaml)
TYPES = {
    "dataset": ("dataset", "table_name", "SqlaTable"),
    "chart": ("chart", "slice_name", "Slice"),
    "dashboard": ("dashboard", "dashboard_title", "Dashboard"),
}
# Ordre d'import : chaque niveau dépend du précédent
ORDRE = ["dataset", "chart", "dashboard"]

# Clés de « extra » des bases refusées par certaines versions de Superset à l'import
EXTRA_A_RETIRER = ["cost_estimate_enabled", "metadata_cache_timeout"]


# ---------------------------------------------------------------------------
# Outils
# ---------------------------------------------------------------------------

def env(nom, defaut=None):
    """Lit une variable du .env ; arrêt si elle est absente et sans valeur par défaut."""
    valeur = os.getenv(nom) or defaut
    if valeur is None:
        raise SystemExit(f"Variable {nom} introuvable dans le .env")
    return valeur


def env_json(nom):
    """Variable du .env au format JSON ; {} si absente."""
    valeur = os.getenv(nom)
    if not valeur:
        return {}
    try:
        return json.loads(valeur)
    except json.JSONDecodeError as e:
        raise SystemExit(f"Variable {nom} : JSON invalide ({e})")


def saisir_et_confirmer(invite):
    """Demande un secret deux fois jusqu'à ce que les deux saisies correspondent."""
    while True:
        secret1 = getpass.getpass(f"{invite}\n")
        if not secret1:
            print("La saisie ne peut pas être vide. Réessayez.")
            continue
        secret2 = getpass.getpass("Confirmez la saisie :\n")
        if secret1 == secret2:
            return secret1
        print("[ERREUR] Les deux saisies ne correspondent pas. Réessayez.\n")


def secret(service, identifiant, invite):
    """Secret lu dans le coffre du système ; demandé puis enregistré s'il est absent."""
    try:
        valeur = keyring.get_password(service, identifiant)
        if not valeur:
            valeur = saisir_et_confirmer(invite)
            keyring.set_password(service, identifiant, valeur)
        return valeur
    except KeyringError as e:
        raise SystemExit(f"Coffre de mots de passe inaccessible : {e}")


def oublier_secret(service, identifiant):
    """Retire une seule entrée du coffre (les autres ne sont pas touchées)."""
    try:
        keyring.delete_password(service, identifiant)
        return True
    except PasswordDeleteError:
        return False


def rison(v):
    """Encode une valeur Python en Rison (format du paramètre « q » de l'API Superset)."""
    if v is True:
        return "!t"
    if v is False:
        return "!f"
    if v is None:
        return "!n"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return "'" + v.replace("!", "!!").replace("'", "!'") + "'"
    if isinstance(v, (list, tuple)):
        return "!(" + ",".join(rison(x) for x in v) + ")"
    if isinstance(v, dict):
        return "(" + ",".join(f"{k}:{rison(x)}" for k, x in v.items()) + ")"
    raise TypeError(f"Type non géré en Rison : {type(v).__name__}")


def verifier(r, action):
    """Arrêt avec un message lisible si la réponse HTTP est une erreur."""
    if not r.ok:
        raise SystemExit(f"{action} : échec {r.status_code} ({r.url})\n{r.text[:1000]}")
    return r


def creer_yaml():
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096   # pas de retour à la ligne dans les longues valeurs (SQL, JSON)
    yaml.representer.add_representer(
        type(None), lambda self, d: self.represent_scalar("tag:yaml.org,2002:null", "null"))
    return yaml


def charger_yaml(yaml, octets):
    return yaml.load(octets.decode("utf-8"))


def ecrire_yaml(yaml, data):
    flux = io.StringIO()
    yaml.dump(data, flux)
    return flux.getvalue().encode("utf-8")


# ---------------------------------------------------------------------------
# Client Superset
# ---------------------------------------------------------------------------

class Superset:
    def __init__(self, prefixe, oublier=False):
        self.prefixe = prefixe
        self.url = env(f"{prefixe}_URL").rstrip("/")
        self.hote = urlparse(self.url).hostname
        self.mode = env(f"{prefixe}_AUTH", "basic").lower()
        if self.mode not in ("basic", "keycloak", "db", "cookie"):
            raise SystemExit(f"{prefixe}_AUTH inconnu : « {self.mode} » (basic, keycloak, db ou cookie)")
        # Entrée du coffre : une par instance (hôte) et par compte
        self.service = f"pipeline-superset:{self.hote}"
        self.identifiant = "cookie" if self.mode == "cookie" else env(f"{prefixe}_LOGIN")
        if oublier and oublier_secret(self.service, self.identifiant):
            print(f"Secret enregistré pour {self.identifiant} sur {self.hote} supprimé.")

        self.s = requests.Session()
        self.s.headers.update(env_json(f"{prefixe}_HEADERS"))
        self.s.headers["Referer"] = self.url + "/"
        self._csrf = False
        print(f"Connexion à {self.url} ({prefixe}, mode {self.mode})...")
        self._connecter()
        self._verifier_utilisateur()

    # ----- Authentification -----

    def _secret(self):
        invite = (f"Cookie « session » de {self.hote} (copié depuis le navigateur connecté) :"
                  if self.mode == "cookie" else f"Mot de passe de {self.identifiant} sur {self.hote} :")
        return secret(self.service, self.identifiant, invite)

    def _refuse(self, message):
        """Secret refusé : retiré du coffre pour être redemandé au prochain lancement."""
        oublier_secret(self.service, self.identifiant)
        raise SystemExit(f"{message}\nLe secret enregistré a été retiré du coffre : "
                         "il sera redemandé au prochain lancement.")

    def _connecter(self):
        if self.mode == "basic":
            self.s.auth = (self.identifiant, self._secret())
        elif self.mode == "keycloak":
            self._connexion_keycloak(self.identifiant, self._secret())
        elif self.mode == "db":
            r = self.s.post(f"{self.url}/api/v1/security/login", json={
                "username": self.identifiant,
                "password": self._secret(),
                "provider": "db",
                "refresh": True,
            })
            if r.status_code == 401:
                self._refuse("Connexion refusée : identifiant ou mot de passe incorrect (compte local Superset).")
            verifier(r, "Connexion (compte local Superset)")
            self.s.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        else:
            self.s.cookies.set("session", self._secret(), domain=self.hote)

    def _connexion_keycloak(self, identifiant, mot_de_passe):
        # /login/ redirige vers la page de connexion Keycloak
        r = verifier(self.s.get(f"{self.url}/login/"), "Accès à la page de connexion")
        m = re.search(r'action="([^"]*login-actions/authenticate[^"]*)"', r.text)
        if not m:
            raise SystemExit(f"Formulaire de connexion Keycloak introuvable (page : {r.url})")
        # Envoi des identifiants ; Keycloak renvoie vers Superset qui ouvre la session
        r = verifier(self.s.post(html.unescape(m.group(1)), data={
            "username": identifiant, "password": mot_de_passe, "credentialId": ""}), "Connexion Keycloak")
        if urlparse(r.url).hostname != self.hote:
            self._refuse("Connexion Keycloak refusée : identifiant ou mot de passe incorrect "
                         "(ou étape supplémentaire demandée, double authentification par exemple).")

    def _verifier_utilisateur(self):
        """Évite de travailler en anonyme sans le savoir (résultats partiels)."""
        r = self.s.get(f"{self.url}/api/v1/me/")
        if r.status_code == 401 and self.mode == "basic":
            # Cas d'une authentification transmise à Superset : la session s'ouvre sur /login/
            self.s.get(f"{self.url}/login/")
            r = self.s.get(f"{self.url}/api/v1/me/")
        if r.status_code == 404:
            print("  (route /api/v1/me/ absente sur cette version : utilisateur non vérifié)")
            return
        if r.status_code == 401 and self.mode in ("basic", "cookie"):
            self._refuse(f"{self.prefixe} : Superset ne reconnaît pas l'utilisateur ({r.status_code}). "
                         + ("Cookie expiré ?" if self.mode == "cookie" else
                            "Mot de passe incorrect, ou mode d'authentification à revoir."))
        if r.status_code != 200:
            raise SystemExit(f"{self.prefixe} : Superset ne reconnaît pas l'utilisateur "
                             f"({r.status_code} {r.text[:200]}). Vérifier le mode d'authentification.")
        print(f"  Connecté en tant que : {r.json()['result'].get('username')}")

    # ----- Requêtes -----

    def get(self, chemin, action, **kwargs):
        return verifier(self.s.get(f"{self.url}{chemin}", **kwargs), action)

    def post(self, chemin, action, **kwargs):
        if not self._csrf:
            # Jeton CSRF obligatoire pour les POST avec une session
            r = self.get("/api/v1/security/csrf_token/", "Récupération du jeton CSRF")
            self.s.headers["X-CSRFToken"] = r.json()["result"]
            self._csrf = True
        return verifier(self.s.post(f"{self.url}{chemin}", **kwargs), action)

    def lister(self, route, filtres, colonnes):
        """Tous les résultats d'une liste filtrée (pagination gérée)."""
        resultats, page = [], 0
        while True:
            q = rison({"filters": filtres, "columns": colonnes, "page": page, "page_size": 100})
            donnees = self.get(f"/api/v1/{route}/", f"Liste {route}", params={"q": q}).json()
            resultats += donnees["result"]
            if not donnees["result"] or len(resultats) >= donnees["count"]:
                return resultats
            page += 1

    def exporter(self, route, ids):
        r = self.get(f"/api/v1/{route}/export/", f"Export {route} {ids}", params={"q": rison(ids)})
        return r.content

    def importer(self, route, zip_octets, nom_fichier):
        return self.post(
            f"/api/v1/{route}/import/", f"Import {route}",
            files={"formData": (nom_fichier, zip_octets, "application/zip")},
            data={"overwrite": "true"},
        )


# ---------------------------------------------------------------------------
# Résolution des éléments demandés (id, slug ou titre)
# ---------------------------------------------------------------------------

def resoudre_ids(instance, type_element, valeurs):
    route, col_titre, _ = TYPES[type_element]
    ids = []
    for v in valeurs:
        if v.isdigit():
            ids.append(int(v))
            continue
        if type_element == "dashboard":
            # /api/v1/dashboard/<id ou slug>
            r = instance.s.get(f"{instance.url}/api/v1/dashboard/{quote(v, safe='')}")
            if r.ok:
                ids.append(r.json()["result"]["id"])
                continue
        trouves = instance.lister(route, [{"col": col_titre, "opr": "eq", "value": v}], ["id", col_titre])
        if len(trouves) != 1:
            detail = ", ".join(f"{t['id']} ({t[col_titre]})" for t in trouves) or "aucun résultat"
            raise SystemExit(f"{type_element} « {v} » : {len(trouves)} correspondance(s) sur la source "
                             f"({detail}). Indiquer l'identifiant.")
        ids.append(trouves[0]["id"])
    return ids


# ---------------------------------------------------------------------------
# Bases de données de la cible
# ---------------------------------------------------------------------------

def uuid_base_cible(cible, nom, yaml):
    """UUID de la base nommée « nom » sur la cible, ou None si elle n'existe pas."""
    trouves = cible.lister("database", [{"col": "database_name", "opr": "eq", "value": nom}],
                           ["id", "database_name"])
    if not trouves:
        return None
    id_base = trouves[0]["id"]
    uuid = cible.get(f"/api/v1/database/{id_base}", "Lecture de la base cible").json()["result"].get("uuid")
    if uuid:
        return uuid
    # Versions où l'UUID n'est pas exposé : lu dans l'export de la base
    with zipfile.ZipFile(io.BytesIO(cible.exporter("database", [id_base]))) as z:
        for n in z.namelist():
            if "/databases/" in n and n.endswith((".yaml", ".yml")):
                return charger_yaml(yaml, z.read(n))["uuid"]
    raise SystemExit(f"UUID de la base « {nom} » introuvable sur la cible.")


# ---------------------------------------------------------------------------
# Transformation du zip
# ---------------------------------------------------------------------------

def dossier(nom):
    """« racine/datasets/base/x.yaml » -> « datasets » ; « racine/metadata.yaml » -> « »."""
    morceaux = nom.split("/")
    return morceaux[1] if len(morceaux) > 2 else ""


def uri_avec_mot_de_passe(uri, hote_cible, nom_base):
    """Ajoute à l'URI (sans mot de passe) celui de la base, lu dans le coffre."""
    morceaux = urlsplit(uri)
    if not morceaux.username or "@" not in morceaux.netloc:
        raise SystemExit(f"URI_BASES « {nom_base} » : l'URI doit contenir l'utilisateur "
                         "(postgresql+psycopg2://utilisateur@hote:port/base), sans mot de passe.")
    if morceaux.password:
        raise SystemExit(f"URI_BASES « {nom_base} » : retirer le mot de passe de l'URI, "
                         "il est demandé puis enregistré dans le coffre.")
    mot_de_passe = secret(f"pipeline-superset-base:{hote_cible}", nom_base,
                          f"Mot de passe de la base « {nom_base} » ({morceaux.username}) à créer sur {hote_cible} :")
    utilisateur, hote = morceaux.netloc.rsplit("@", 1)
    netloc = f"{utilisateur}:{quote(mot_de_passe, safe='')}@{hote}"
    return urlunsplit(morceaux._replace(netloc=netloc))


def transformer(fichiers, cible, publier, yaml):
    """fichiers : {chemin dans le zip: octets}. Renvoie le même dictionnaire transformé."""
    correspondance_bases = env_json("CORRESPONDANCE_BASES")
    base_cible = os.getenv("CIBLE_BASE", "").strip()
    correspondance_schemas = env_json("CORRESPONDANCE_SCHEMAS")
    uri_bases = env_json("URI_BASES")
    resultat = dict(fichiers)
    uuids = {}   # uuid de la base source -> uuid de la base cible

    # 1. Bases : remplacées par leur équivalent sur la cible
    for nom, contenu in fichiers.items():
        if dossier(nom) != "databases":
            continue
        data = charger_yaml(yaml, contenu)
        nom_source = data["database_name"]
        # Priorité : correspondance précise, puis base d'arrivée unique, puis même nom
        nom_cible = correspondance_bases.get(nom_source) or base_cible or nom_source
        uuid_cible = uuid_base_cible(cible, nom_cible, yaml)
        if uuid_cible:
            # Base existante : Superset ne modifie pas sa connexion à l'import
            print(f"Base « {nom_source} » -> « {nom_cible} » (existante sur la cible)")
        elif nom_cible in uri_bases:
            uuid_cible = data["uuid"]
            data["sqlalchemy_uri"] = uri_avec_mot_de_passe(uri_bases[nom_cible], cible.hote, nom_cible)
            print(f"Base « {nom_source} » -> « {nom_cible} » (sera créée sur la cible)")
        else:
            raise SystemExit(f"Base « {nom_cible} » introuvable sur la cible. Indiquer le nom de la base "
                             "d'arrivée dans CIBLE_BASE (ou CORRESPONDANCE_BASES), ou la créer via URI_BASES.")
        uuids[data["uuid"]] = uuid_cible
        data["uuid"] = uuid_cible
        data["database_name"] = nom_cible
        data["cache_timeout"] = None
        if isinstance(data.get("extra"), dict):
            for cle in EXTRA_A_RETIRER:
                data["extra"].pop(cle, None)
        resultat[nom] = ecrire_yaml(yaml, data)

    # 2. Datasets, graphiques, dashboards
    for nom, contenu in fichiers.items():
        type_dossier = dossier(nom)
        if type_dossier not in ("datasets", "charts", "dashboards") or not nom.endswith((".yaml", ".yml")):
            continue
        data = charger_yaml(yaml, contenu)

        if type_dossier == "datasets":
            data["database_uuid"] = uuids.get(data["database_uuid"], data["database_uuid"])
            if data.get("schema") in correspondance_schemas:
                data["schema"] = correspondance_schemas[data["schema"]]

        elif type_dossier == "charts":
            # Identifiants propres à la source : recalculés par Superset à l'import
            if isinstance(data.get("params"), dict):
                data["params"]["datasource"] = None
            data["query_context"] = None

        elif type_dossier == "dashboards":
            data["published"] = publier

        resultat[nom] = ecrire_yaml(yaml, data)

    return resultat


def construire_zip(fichiers, type_metadata, yaml):
    """Zip en mémoire, avec le type voulu dans metadata.yaml (un type par route d'import)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for nom, contenu in fichiers.items():
            if nom.endswith("/metadata.yaml") and dossier(nom) == "":
                meta = charger_yaml(yaml, contenu)
                meta["type"] = type_metadata
                contenu = ecrire_yaml(yaml, meta)
            archive.writestr(nom, contenu)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Programme principal
# ---------------------------------------------------------------------------

def lire_arguments():
    p = argparse.ArgumentParser(description="Copie d'éléments Superset d'une instance à une autre.")
    p.add_argument("elements", nargs="*",
                   help="identifiants, titres ou slugs (slug : dashboards uniquement). "
                        "Sans argument : variable DASHBOARD du .env (plusieurs séparés par « ; »)")
    p.add_argument("--type", choices=ORDRE, default="dashboard", help="type d'élément (défaut : dashboard)")
    p.add_argument("--source", default="SOURCE", help="préfixe des variables de la source dans le .env")
    p.add_argument("--cible", default="CIBLE", help="préfixe des variables de la cible dans le .env")
    p.add_argument("--publier", action="store_true", help="publier les dashboards importés (défaut : brouillon)")
    p.add_argument("--zip-seul", action="store_true", help="écrire le zip transformé sans l'importer")
    p.add_argument("--oublier", action="store_true",
                   help="supprimer les mots de passe enregistrés de la source et de la cible, puis les redemander")
    args = p.parse_args()
    if not args.elements:
        if args.type != "dashboard":
            p.error(f"indiquer les {args.type}s à copier en argument")
        args.elements = [v.strip() for v in os.getenv("DASHBOARD", "").split(";") if v.strip()]
        if not args.elements:
            p.error("aucun dashboard indiqué : le donner en argument, ou renseigner DASHBOARD dans le .env")
    return args


def main():
    args = lire_arguments()
    yaml = creer_yaml()
    route, _, _ = TYPES[args.type]

    # 1. Export depuis la source
    source = Superset(args.source, args.oublier)
    ids = resoudre_ids(source, args.type, args.elements)
    print(f"Export {args.type} {ids}...")
    with zipfile.ZipFile(io.BytesIO(source.exporter(route, ids))) as z:
        fichiers = {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
    racine = next(iter(fichiers)).split("/")[0]
    print(f"  {len(fichiers)} fichiers exportés")

    # 2. Transformation (la cible est interrogée pour retrouver ses bases)
    cible = Superset(args.cible, args.oublier)
    fichiers = transformer(fichiers, cible, args.publier, yaml)

    if args.zip_seul:
        chemin = Path(f"{racine}_transforme_{datetime.now():%Y%m%dT%H%M%S}.zip")
        chemin.write_bytes(construire_zip(fichiers, TYPES[args.type][2], yaml))
        print(f"Zip écrit : {chemin.resolve()}")
        return

    # 3. Import par niveaux, jusqu'au type demandé
    for type_import in ORDRE[: ORDRE.index(args.type) + 1]:
        route_import, _, type_metadata = TYPES[type_import]
        print(f"Import {type_import}...")
        cible.importer(route_import, construire_zip(fichiers, type_metadata, yaml), f"{racine}.zip")
        print("  OK")
    print("Terminé.")


if __name__ == "__main__":
    main()