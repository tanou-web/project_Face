# Déploiement sur PythonAnywhere

## À savoir avant de commencer

- **Compte payant obligatoire.** Les tâches « always-on » (le worker) et l'accès internet libre (téléchargement du modèle InsightFace, Cloudflare R2) ne sont pas disponibles en gratuit. Vérifiez RAM, CPU et disque sur la page tarifs avant de choisir.
- **Pas de Redis ni de Celery.** Ce projet utilise donc `TASK_BACKEND=db` : les tâches (indexation des visages, matching) sont stockées en base et exécutées par `python manage.py run_jobs`, lancé en tâche always-on. Il n'y a rien d'autre à installer.
- **Le modèle de reconnaissance est lourd** (InsightFace + onnxruntime, environ 300 Mo de modèle). Le scan d'un selfie s'exécute dans le processus web. **Testez la consommation mémoire et les temps de réponse** après le déploiement ; si PythonAnywhere ne suffit pas, passez à un VPS avec Redis et Celery (`TASK_BACKEND=celery`, voir `DEPLOIEMENT_RENDER.md` pour la configuration Celery).

## 1. Code et environnement (console Bash)

```bash
cd ~
git clone <URL_DU_DEPOT> project_Face
cd project_Face && git checkout feature/saas-abonnements-archivage   # ou main une fois fusionné
mkvirtualenv face --python=python3.10        # une version pour laquelle onnxruntime/insightface ont des paquets
pip install -r photo/requirements.txt        # long : insightface compile une extension
```

Si `insightface` échoue à l'installation, relevez l'erreur avant toute modification : c'est généralement la version de Python.

## 2. Configuration

```bash
cd ~/project_Face/photo
cp .env.example .env && nano .env
```

À renseigner dans `.env` :
- `DJANGO_SECRET_KEY` : `python -c "from django.core.management.utils import get_random_secret_key as g; print(g())"`
- `DJANGO_ALLOWED_HOSTS=VOTRE_USER.pythonanywhere.com` (votre propre domaine si vous en branchez un)
- `ARCHIVE_ENCRYPTION_KEY` : `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` — **à sauvegarder hors du serveur**, sans elle les archives sont illisibles.
- `FRONTEND_URL` et `CORS_ALLOWED_ORIGINS` : l'adresse de votre frontend.
- `TASK_BACKEND=db` (déjà dans l'exemple).

Le fichier `.env` est lu automatiquement par le site, le worker et les consoles. Il n'est jamais committé.

**Base de données** : SQLite (par défaut) suffit pour démarrer. Pour MySQL (onglet *Databases*), ajoutez `DATABASE_URL=mysql://...` dans `.env`.

**Photos** : par défaut sur le disque (dossier `media/`, attention au quota). Pour Cloudflare R2, ajoutez les variables `R2_*` (voir `RENDER_ENV_VARIABLES.md`).

## 3. Initialisation

```bash
cd ~/project_Face/photo
python manage.py migrate
python manage.py collectstatic --noinput
python manage.py createsuperuser
python download_insightface_model.py        # télécharge le modèle une fois pour toutes
```

## 4. Application web (onglet *Web*)

1. *Add a new web app* → *Manual configuration* → même version de Python que le virtualenv.
2. **Source code** et **Working directory** : `/home/VOTRE_USER/project_Face/photo`
3. **Virtualenv** : `/home/VOTRE_USER/.virtualenvs/face`
4. **Fichier WSGI** : remplacer tout son contenu par :

```python
import os, sys
path = '/home/VOTRE_USER/project_Face/photo'
if path not in sys.path:
    sys.path.insert(0, path)
os.environ['DJANGO_SETTINGS_MODULE'] = 'photo.settings'
from django.core.wsgi import get_wsgi_application
application = get_wsgi_application()
```

5. **Static files** :
   - `/static/` → `/home/VOTRE_USER/project_Face/photo/staticfiles`
   - `/media/` → `/home/VOTRE_USER/project_Face/photo/media` (seulement si les photos sont sur le disque)
6. Activer **Force HTTPS**, puis **Reload**.

## 5. Worker de tâches (onglet *Tasks*, « Always-on tasks »)

Commande :

```
cd /home/VOTRE_USER/project_Face/photo && /home/VOTRE_USER/.virtualenvs/face/bin/python manage.py run_jobs
```

Ce worker traite l'indexation et le matching, **et** lance l'archivage des événements terminés toutes les 6 heures. Surveillez-le dans les logs de la tâche. Si la tâche est redémarrée par PythonAnywhere, les tâches interrompues reprennent automatiquement.

## 6. Vérifications après déploiement

1. `https://VOTRE_USER.pythonanywhere.com/api/docs/` : le Swagger s'affiche.
2. `/django-admin/` : connexion avec le superutilisateur.
3. Créer une organisation avec des jours actifs (action « Prolonger de 30 jours »).
4. Envoyer une photo, puis ouvrir *Background jobs* dans l'admin : la tâche passe de « En attente » à « Terminée ». Un statut « Échec » affiche le message d'erreur.
5. Faire un scan complet depuis le frontend (défi de vivacité, selfie de face, selfie tourné) et mesurer le temps de réponse.

## Mises à jour

```bash
cd ~/project_Face && git pull
workon face && cd photo
pip install -r requirements.txt && python manage.py migrate && python manage.py collectstatic --noinput
```

Puis **Reload** (onglet *Web*) et redémarrer la tâche always-on.
