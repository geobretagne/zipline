import os
import io
import zipfile
from pathlib import Path
from ruamel.yaml import YAML
import requests
from dotenv import load_dotenv
from datetime import datetime
import tempfile

load_dotenv()  # charge les variables du fichier .env dans os.environ


def env(nom):
    """Lit une variable du .env et arrête le script si elle est absente."""
    valeur = os.getenv(nom)
    if not valeur:
        raise SystemExit(f"Variable {nom} introuvable dans le .env")
    return valeur


# ---------- Configuration (.env) ----------
URL_DEPART = env("SOURCE").rstrip("/")
URL_ARRIVEE = env("CIBLE").rstrip("/")

# Superset de départ (geobretagne.fr/superset)
SOURCE_LOGIN = env("SOURCE_LOGIN")
SOURCE_PASSWORD = env("SOURCE_PASSWORD")

# Superset d'arrivée (superset.preprod.dataregion.fr)
CIBLE_LOGIN = env("CIBLE_LOGIN")
CIBLE_PASSWORD = env("CIBLE_PASSWORD")

# Base de données référencée par le tableau de bord.
# DB_UUID est obligatoire : si la cible connaît déjà une base avec cet UUID,
# Superset la réutilise telle quelle et ne demande pas de mot de passe.
# Les autres DB_* ne servent que si la base doit être créée sur la cible.
BASE_UUID = env("DB_UUID")
BASE_NAME = os.getenv("DB_SUPERSET_NAME")  # facultatif : nom affiché dans Superset

DB_PARAMS = {k: os.getenv(k) for k in ("DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME")}
if all(DB_PARAMS.values()):
    SQLALCHEMY_URI = (
        f"postgresql+psycopg2://{DB_PARAMS['DB_USER']}:{DB_PARAMS['DB_PASSWORD']}"
        f"@{DB_PARAMS['DB_HOST']}:{DB_PARAMS['DB_PORT']}/{DB_PARAMS['DB_NAME']}"
    )
else:
    SQLALCHEMY_URI = None
    print("DB_* incomplets : la base doit déjà exister sur la cible avec l'UUID", BASE_UUID)


# ---------- Constantes et variables ----------

ID_DASHBOARD = 58



horodatage = datetime.now().strftime("%Y%m%dT%H%M%S")
dossier_tmp = tempfile.TemporaryDirectory()   # supprimé automatiquement à la fin du script
dossier = Path(dossier_tmp.name)
chemin_zip = dossier / f"dashboard_export_{horodatage}.zip"


yaml = YAML()
yaml.representer.add_representer(
    type(None),
    lambda self, d: self.represent_scalar("tag:yaml.org,2002:null", "null")
)
yaml.preserve_quotes = True






# ---------- Export du tableau de bord depuis URL_DEPART ----------

# 1. Authentification (geobretagne.fr/superset : authentification HTTP basique)
print(f"Connexion à {URL_DEPART}...")
s = requests.Session()
s.headers["X-Server-Select"] = "beta"
s.auth = (SOURCE_LOGIN, SOURCE_PASSWORD)

# 2. Export du zip
r = s.get(f"{URL_DEPART}/api/v1/dashboard/export/", params={"q": f"!({ID_DASHBOARD})"})
r.raise_for_status()
chemin_zip.write_bytes(r.content)
print("Export récupéré")








# ---------- tRANSFORMATION DU FICHIER zip ----------

with zipfile.ZipFile(chemin_zip, "r") as archive:
    print("Extraction...")
    nom_racine = archive.namelist()[0].split("/")[0]
    archive.extractall(dossier)
    print("Terminé")

for fichier in Path(dossier).rglob("*.y*ml"):
    with fichier.open(encoding="utf-8") as f:
        data = yaml.load(f)

    if fichier.parent.name == "databases":
        data["uuid"] = BASE_UUID
        if BASE_NAME:
            data["database_name"] = BASE_NAME
        if SQLALCHEMY_URI:
            data["sqlalchemy_uri"] = SQLALCHEMY_URI
        data["cache_timeout"] = None
        data["extra"].pop("cost_estimate_enabled", None)
        data["extra"].pop("metadata_cache_timeout", None)
        with fichier.open("w", encoding="utf-8") as f:
            yaml.dump(data, f)

    elif fichier.parent.name == "dashboards":
        data["published"] = False
        with fichier.open("w", encoding="utf-8") as f:
            yaml.dump(data, f)

    elif fichier.parent.parent.name == "datasets":
        data["database_uuid"] = BASE_UUID
        with fichier.open("w", encoding="utf-8") as f:
            yaml.dump(data, f)

    elif fichier.parent.name == "charts":
        data["params"]["datasource"] = None
        data["query_context"] = None
        with fichier.open("w", encoding="utf-8") as f:
            yaml.dump(data, f)

racine = Path(dossier) / nom_racine
sortie = chemin_zip

with zipfile.ZipFile(sortie, "w", zipfile.ZIP_DEFLATED) as archive:
    print("compression...")
    for fichier in racine.rglob("*"):
        if fichier.is_file():
            archive.write(fichier, fichier.relative_to(dossier).as_posix())
    print(f"Terminé : {sortie}")






# ---------- Import sur URL_ARRIVEE ----------



# 1. Authentification (dataregion : connexion par jeton JWT)
print(f"Connexion à {URL_ARRIVEE}...")
s = requests.Session()
r = s.post(f"{URL_ARRIVEE}/api/v1/security/login", json={
    "username": CIBLE_LOGIN,
    "password": CIBLE_PASSWORD,
    "provider": "db",
    "refresh": True,
})
r.raise_for_status()
s.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
print("Connecté")

# 2. Jeton CSRF (obligatoire pour les POST)
r = s.get(f"{URL_ARRIVEE}/api/v1/security/csrf_token/")
r.raise_for_status()
s.headers["X-CSRFToken"] = r.json()["result"]
s.headers["Referer"] = URL_ARRIVEE


def zip_avec_type(racine, dossier, type_metadata):
    """Construit le ZIP en mémoire avec le type voulu dans metadata.yaml."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for fichier in racine.rglob("*"):
            if not fichier.is_file():
                continue
            arcname = fichier.relative_to(dossier).as_posix()
            if fichier.name == "metadata.yaml":
                with fichier.open(encoding="utf-8") as f:
                    meta = yaml.load(f)
                meta["type"] = type_metadata
                contenu = io.StringIO()
                yaml.dump(meta, contenu)
                archive.writestr(arcname, contenu.getvalue())
            else:
                archive.write(fichier, arcname)
    buffer.seek(0)
    return buffer

# 3. Import en trois temps : datasets, graphiques, dashboard
etapes = [
    ("dataset", "SqlaTable"),
    ("chart", "Slice"),
    ("dashboard", "Dashboard"),
]

for endpoint, type_metadata in etapes:
    print(f"import {endpoint}...")
    zip_bytes = zip_avec_type(racine, dossier, type_metadata)
    r = s.post(
        f"{URL_ARRIVEE}/api/v1/{endpoint}/import/",
        files={"formData": (f"{nom_racine}.zip", zip_bytes, "application/zip")},
        data={"overwrite": "true"},
    )
    if not r.ok:
        print(f"Échec ({r.status_code}) : {r.text}")
        break
    print("OK")

# Suppression du dossier temporaire (zip + fichiers extraits)
dossier_tmp.cleanup()
