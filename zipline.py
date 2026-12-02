"""
Copie d'un dashboard Superset d'une instance à une autre.

Tout se règle dans le .env (voir .env.exemple) :
  - les deux instances (adresse, mode d'authentification, login) ;
  - le nom du dashboard à copier (DASHBOARD) ;
  - le nom de la base sur la cible (CIBLE_BASE), seulement s'il diffère de celui de la source.

Étapes :
  1. connexion aux deux instances ;
  2. export du dashboard depuis la source (zip Superset) ;
  3. transformation du zip, en mémoire : la base de la source est remplacée par celle de la cible
     (même nom par défaut, ou CIBLE_BASE), dashboard importé en brouillon ;
  4. import sur la cible en trois temps (datasets, graphiques, dashboard), avec écrasement.

Aucun mot de passe dans le .env : ils sont demandés au premier lancement puis enregistrés dans le
coffre du système (Gestionnaire d'identification de Windows, via keyring). Un mot de passe refusé
est retiré du coffre et redemandé au lancement suivant.

Modes d'authentification (SOURCE_AUTH / CIBLE_AUTH) :
    basic    : authentification HTTP basique
    keycloak : page de connexion Keycloak remplie par le script
    db       : compte local Superset (jeton JWT)
    cookie   : cookie « session » copié depuis un navigateur connecté

Utilisation :
    python zipline.py
"""

import getpass
import html
import io
import json
import os
import re
import zipfile
from urllib.parse import urlparse

import keyring
import requests
from dotenv import load_dotenv
from keyring.errors import KeyringError, PasswordDeleteError
from ruamel.yaml import YAML

load_dotenv()

# Import en trois temps : (route de l'API, valeur de « type » dans metadata.yaml)
ETAPES_IMPORT = [
    ("dataset", "SqlaTable"),
    ("chart", "Slice"),
    ("dashboard", "Dashboard"),
]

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
    return valeur.strip()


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


def rison(v):
    """Encode une valeur Python en Rison (format du paramètre « q » de l'API Superset)."""
    if isinstance(v, bool):
        return "!t" if v else "!f"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return "'" + v.replace("!", "!!").replace("'", "!'") + "'"
    if isinstance(v, list):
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
    def __init__(self, prefixe):
        self.prefixe = prefixe
        self.url = env(f"{prefixe}_URL").rstrip("/")
        self.hote = urlparse(self.url).hostname
        self.mode = env(f"{prefixe}_AUTH", "basic").lower()
        if self.mode not in ("basic", "keycloak", "db", "cookie"):
            raise SystemExit(f"{prefixe}_AUTH inconnu : « {self.mode} » (basic, keycloak, db ou cookie)")
        # Entrée du coffre : une par instance (hôte) et par compte
        self.service = f"pipeline-superset:{self.hote}"
        self.identifiant = "cookie" if self.mode == "cookie" else env(f"{prefixe}_LOGIN")

        self.s = requests.Session()
        entetes = os.getenv(f"{prefixe}_HEADERS")
        if entetes:
            try:
                self.s.headers.update(json.loads(entetes))
            except json.JSONDecodeError as e:
                raise SystemExit(f"Variable {prefixe}_HEADERS : JSON invalide ({e})")
        self.s.headers["Referer"] = self.url + "/"
        self._csrf = False

        print(f"Connexion à {self.url} ({self.mode})...")
        self._connecter()
        self._verifier_utilisateur()

    # ----- Mot de passe (coffre du système) -----

    def _secret(self):
        invite = (f"Cookie « session » de {self.hote} (copié depuis le navigateur connecté) :"
                  if self.mode == "cookie" else f"Mot de passe de {self.identifiant} sur {self.hote} :")
        try:
            valeur = keyring.get_password(self.service, self.identifiant)
            if not valeur:
                valeur = saisir_et_confirmer(invite)
                keyring.set_password(self.service, self.identifiant, valeur)
            return valeur
        except KeyringError as e:
            raise SystemExit(f"Coffre de mots de passe inaccessible : {e}")

    def _refuse(self, message):
        """Secret refusé : retiré du coffre (cette entrée seulement) pour être redemandé."""
        try:
            keyring.delete_password(self.service, self.identifiant)
        except PasswordDeleteError:
            pass
        raise SystemExit(f"{message}\nLe mot de passe enregistré a été retiré du coffre : "
                         "il sera redemandé au prochain lancement.")

    # ----- Authentification -----

    def _connecter(self):
        if self.mode == "basic":
            self.s.auth = (self.identifiant, self._secret())
        elif self.mode == "keycloak":
            self._connexion_keycloak()
        elif self.mode == "db":
            r = self.s.post(f"{self.url}/api/v1/security/login", json={
                "username": self.identifiant, "password": self._secret(),
                "provider": "db", "refresh": True})
            if r.status_code == 401:
                self._refuse("Connexion refusée : identifiant ou mot de passe incorrect.")
            verifier(r, "Connexion (compte local Superset)")
            self.s.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        else:
            self.s.cookies.set("session", self._secret(), domain=self.hote)

    def _connexion_keycloak(self):
        # /login/ redirige vers la page de connexion Keycloak
        r = verifier(self.s.get(f"{self.url}/login/"), "Accès à la page de connexion")
        m = re.search(r'action="([^"]*login-actions/authenticate[^"]*)"', r.text)
        if not m:
            raise SystemExit(f"Formulaire de connexion Keycloak introuvable (page : {r.url})")
        # Envoi des identifiants ; Keycloak renvoie vers Superset qui ouvre la session
        r = verifier(self.s.post(html.unescape(m.group(1)), data={
            "username": self.identifiant, "password": self._secret(), "credentialId": ""}),
            "Connexion Keycloak")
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
            return   # route absente sur les anciennes versions : utilisateur non vérifié
        if r.status_code == 401 and self.mode in ("basic", "cookie"):
            self._refuse(f"Superset ({self.hote}) ne reconnaît pas l'utilisateur.")
        if r.status_code != 200:
            raise SystemExit(f"Superset ({self.hote}) ne reconnaît pas l'utilisateur "
                             f"({r.status_code} {r.text[:200]}). Vérifier {self.prefixe}_AUTH.")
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

    def chercher(self, route, colonne, valeur):
        """Éléments dont la colonne vaut exactement « valeur » : [{"id": ..., colonne: ...}]."""
        q = rison({"filters": [{"col": colonne, "opr": "eq", "value": valeur}],
                   "columns": ["id", colonne], "page_size": 100})
        return self.get(f"/api/v1/{route}/", f"Recherche {route}", params={"q": q}).json()["result"]


# ---------------------------------------------------------------------------
# Étapes
# ---------------------------------------------------------------------------

def id_dashboard(source, titre):
    """Identifiant du dashboard nommé « titre » sur la source."""
    trouves = source.chercher("dashboard", "dashboard_title", titre)
    if not trouves:
        raise SystemExit(f"Dashboard « {titre} » introuvable sur la source (vérifier DASHBOARD dans le .env).")
    if len(trouves) > 1:
        raise SystemExit(f"Plusieurs dashboards s'appellent « {titre} » sur la source "
                         f"(id {', '.join(str(t['id']) for t in trouves)}) : les renommer pour les distinguer.")
    return trouves[0]["id"]


def uuid_base_cible(cible, nom, yaml):
    """UUID de la base nommée « nom » sur la cible."""
    trouves = cible.chercher("database", "database_name", nom)
    if not trouves:
        raise SystemExit(f"Base « {nom} » introuvable sur la cible. Si elle porte un autre nom sur la cible, "
                         "l'indiquer dans CIBLE_BASE (.env).")
    id_base = trouves[0]["id"]
    uuid = cible.get(f"/api/v1/database/{id_base}", "Lecture de la base cible").json()["result"].get("uuid")
    if uuid:
        return uuid
    # Versions où l'UUID n'est pas exposé : lu dans l'export de la base
    r = cible.get("/api/v1/database/export/", "Export de la base cible", params={"q": rison([id_base])})
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        for n in z.namelist():
            if "/databases/" in n and n.endswith((".yaml", ".yml")):
                return charger_yaml(yaml, z.read(n))["uuid"]
    raise SystemExit(f"UUID de la base « {nom} » introuvable sur la cible.")


def dossier(nom):
    """« racine/datasets/base/x.yaml » -> « datasets » ; « racine/metadata.yaml » -> « »."""
    morceaux = nom.split("/")
    return morceaux[1] if len(morceaux) > 2 else ""


def transformer(fichiers, cible, yaml):
    """fichiers : {chemin dans le zip: octets}. Renvoie le même dictionnaire transformé."""
    base_cible = os.getenv("CIBLE_BASE", "").strip()
    resultat = dict(fichiers)
    uuids = {}   # uuid de la base source -> uuid de la base cible

    # 1. Base : remplacée par celle de la cible (CIBLE_BASE, sinon même nom)
    for nom, contenu in fichiers.items():
        if dossier(nom) != "databases":
            continue
        data = charger_yaml(yaml, contenu)
        nom_source = data["database_name"]
        nom_cible = base_cible or nom_source
        uuid_cible = uuid_base_cible(cible, nom_cible, yaml)
        print(f"Base « {nom_source} » -> « {nom_cible} »")
        uuids[data["uuid"]] = uuid_cible
        data["uuid"] = uuid_cible
        data["database_name"] = nom_cible
        data["cache_timeout"] = None
        if isinstance(data.get("extra"), dict):
            for cle in EXTRA_A_RETIRER:
                data["extra"].pop(cle, None)
        resultat[nom] = ecrire_yaml(yaml, data)

    # 2. Datasets, graphiques, dashboard
    for nom, contenu in fichiers.items():
        type_dossier = dossier(nom)
        if type_dossier not in ("datasets", "charts", "dashboards") or not nom.endswith((".yaml", ".yml")):
            continue
        data = charger_yaml(yaml, contenu)
        if type_dossier == "datasets":
            data["database_uuid"] = uuids.get(data["database_uuid"], data["database_uuid"])
        elif type_dossier == "charts":
            # Identifiants propres à la source : recalculés par Superset à l'import
            if isinstance(data.get("params"), dict):
                data["params"]["datasource"] = None
            data["query_context"] = None
        else:
            data["published"] = False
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

def main():
    yaml = creer_yaml()
    titre = env("DASHBOARD")

    # 1. Export depuis la source
    source = Superset("SOURCE")
    id_dash = id_dashboard(source, titre)
    print(f"Export du dashboard « {titre} » (id {id_dash})...")
    r = source.get("/api/v1/dashboard/export/", "Export du dashboard", params={"q": rison([id_dash])})
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        fichiers = {n: z.read(n) for n in z.namelist() if not n.endswith("/")}
    racine = next(iter(fichiers)).split("/")[0]

    # 2. Transformation (la cible est interrogée pour retrouver la base)
    cible = Superset("CIBLE")
    fichiers = transformer(fichiers, cible, yaml)

    # 3. Import en trois temps : datasets, graphiques, dashboard
    for route, type_metadata in ETAPES_IMPORT:
        print(f"Import {route}...")
        cible.post(f"/api/v1/{route}/import/", f"Import {route}",
                   files={"formData": (f"{racine}.zip", construire_zip(fichiers, type_metadata, yaml),
                                       "application/zip")},
                   data={"overwrite": "true"})
    print("Terminé.")


if __name__ == "__main__":
    main()