# 🔧 Variables d'Environnement Render

## Variables Obligatoires

Ajoutez ces variables dans **Render Dashboard** → Votre Service → **Environment** :

```env
# Django Core
DJANGO_SECRET_KEY=changez-cette-cle-par-une-valeur-secrete-longue-et-aleatoire
DJANGO_DEBUG=False
DJANGO_ALLOWED_HOSTS=photo-scan-api-9o78.onrender.com

# Base de Données (Automatique sur Render PostgreSQL)
DATABASE_URL=postgresql://user:password@host:5432/dbname

# Frontend URL
FRONTEND_URL=https://platforme-photo-scan.vercel.app

# CORS (Optionnel si CORS_ALLOW_ALL_ORIGINS=True)
CORS_ALLOWED_ORIGINS=https://votre-frontend.onrender.com,https://autre-domaine.com

# Médias permanents (Cloudflare R2)
R2_ACCESS_KEY_ID=...
R2_SECRET_ACCESS_KEY=...
R2_BUCKET_NAME=photo-scan-media
R2_ENDPOINT_URL=https://<account-id>.r2.cloudflarestorage.com
R2_PUBLIC_DOMAIN=<domaine-public-du-bucket>

# Celery / Redis (requis pour l'indexation faciale en arrière-plan)
CELERY_BROKER_URL=rediss://...
```

---

## Variables Optionnelles (SMS/Email/WhatsApp)

```env
# SMS Aqilas (Burkina Faso)
AQILAS_API_TOKEN=votre-token-aqilas
AQUILAS_SENDER_ID=VOTREAPP

# Email SMTP
EMAIL_HOST=smtp.gmail.com
EMAIL_HOST_USER=votre-email@gmail.com
EMAIL_HOST_PASSWORD=votre-mot-de-passe-application
DEFAULT_FROM_EMAIL=Votre App <noreply@votre-app.com>

# WhatsApp Twilio (Optionnel)
TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxx
TWILIO_AUTH_TOKEN=xxxxxxxxxxxxxx
TWILIO_WHATSAPP_NUMBER=+14155238886
```

---

## Commande de Démarrage Render

Dans **Render Dashboard** → **Settings** → **Start Command** :

```bash
cd photo && gunicorn photo.wsgi:application
```

---

## Build Command

```bash
./photo/build.sh
```

Ou si le script est à la racine :

```bash
./build.sh
```

---

## 🔐 Générer une SECRET_KEY Sécurisée

```python
python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

Copiez la clé générée et utilisez-la comme `DJANGO_SECRET_KEY`.

---

## ✅ Vérification

Après configuration, vos endpoints doivent :

1. ✅ Retourner des URLs en `https://` (pas `http://`)
2. ✅ Servir les médias depuis `/media/`
3. ✅ Permettre les connexions CORS depuis votre frontend
4. ✅ Générer des liens d'invitation pointant vers `FRONTEND_URL`

---

## 🐛 Dépannage

### **Erreur : "DisallowedHost"**
→ Vérifiez `DJANGO_ALLOWED_HOSTS=photo-scan-api-9o78.onrender.com`

### **Erreur : "CSRF verification failed"**
→ Ajoutez `CSRF_TRUSTED_ORIGINS=https://photo-scan-api-9o78.onrender.com`

### **Les médias ne s'affichent pas (404)**
→ Vérifiez que le dossier `media/` est créé et que les corrections dans `urls.py` sont appliquées

### **Les liens sont en http:// au lieu de https://**
→ Vérifiez que `SECURE_PROXY_SSL_HEADER` est dans `settings.py`

## Variables SaaS / conformité (ajoutées)

| Variable | Défaut | Rôle |
|---|---|---|
| `DJANGO_SECRET_KEY` | — | **Obligatoire** si `DJANGO_DEBUG=False` (le serveur refuse de démarrer sinon) |
| `DJANGO_ALLOWED_HOSTS` | — | **Obligatoire** en production, sans `*` |
| `DJANGO_DEBUG` | `False` | Mettre `True` uniquement en local |
| `SUBSCRIPTION_PUBLIC_GRACE_DAYS` | 30 | Jours de consultation publique après expiration d'un abonnement |
| `BIOMETRIC_RETENTION_DAYS` | 30 | Archivage (compression + chiffrement) des empreintes N jours après la date de l'événement |
| `ARCHIVE_REVIEW_DAYS` | 150 | Délai (~5 mois) avant qu'une décision soit possible sur une archive |
| `ARCHIVE_ENCRYPTION_KEY` | — | **Obligatoire pour archiver.** `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` — à sauvegarder hors du serveur, sans elle les archives sont illisibles |
| `CONSENT_TEXT_VERSION` | v1 | Version du texte de consentement (à incrémenter à chaque changement) |
| `FACE_MATCH_THRESHOLD` / `FACE_RECOVERY_THRESHOLD` | 0.40 / 0.55 | Seuils de similarité (à calibrer) |

Le worker Celery doit tourner avec `-B` (planificateur) pour l'archivage automatique : voir `Procfile`.
