web: cd photo && gunicorn photo.wsgi:application --config gunicorn.conf.py
worker: cd photo && celery -A photo.celery:app worker --loglevel=INFO --concurrency=1 -B
