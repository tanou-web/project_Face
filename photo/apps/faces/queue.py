"""
Envoi de tâches asynchrones, indépendant du moteur :
- TASK_BACKEND=celery (défaut) : Celery + Redis (Render, VPS...)
- TASK_BACKEND=db              : table BackgroundJob lue par `manage.py run_jobs` (PythonAnywhere : pas de Redis)
- TASK_BACKEND=eager           : exécution immédiate, DEBUG uniquement (poste de développement)
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
STALE_RUNNING_MINUTES = 30


def _registry():
    from . import tasks
    return {
        "match_participant_to_event": tasks.match_participant_to_event,
        "index_event_photos": tasks.index_event_photos,
        "archive_and_review_task": tasks.archive_and_review_task,
    }


def enqueue(task, *args):
    """Planifie `task(*args)`. `task` est une tâche de apps.faces.tasks."""
    backend = getattr(settings, "TASK_BACKEND", "celery")
    if backend == "eager":
        # Développement local : exécution immédiate dans la requête (aucun Redis ni worker à lancer).
        return task(*args)
    if backend != "db":
        return task.delay(*args)
    from .models import BackgroundJob
    name = task.__name__
    if name == "match_participant_to_event" and BackgroundJob.objects.filter(
        task=name, args=list(args), status="pending"
    ).exists():
        return None  # déjà planifié : inutile de recalculer deux fois
    return BackgroundJob.objects.create(task=name, args=list(args), run_after=timezone.now())


def recover_stale_jobs():
    """Remet en attente les tâches « en cours » depuis trop longtemps (worker interrompu)."""
    from .models import BackgroundJob
    limit = timezone.now() - timedelta(minutes=STALE_RUNNING_MINUTES)
    return BackgroundJob.objects.filter(status="running", started_at__lt=limit).update(status="pending")


def run_next_job():
    """Exécute la prochaine tâche due. Retourne le job traité, ou None s'il n'y en a pas."""
    from .models import BackgroundJob
    now = timezone.now()
    for job in BackgroundJob.objects.filter(status="pending", run_after__lte=now)[:5]:
        # Réservation atomique (fonctionne aussi avec SQLite) : un seul worker obtient la tâche
        if not BackgroundJob.objects.filter(pk=job.pk, status="pending").update(status="running", started_at=now):
            continue
        job.refresh_from_db()
        try:
            _registry()[job.task](*job.args)
            job.status, job.last_error = "done", ""
        except Exception as exc:  # noqa: BLE001 - toute erreur doit être journalisée et rejouée
            logger.exception("Tâche %s en échec", job)
            job.attempts += 1
            job.last_error = f"{type(exc).__name__}: {exc}"[:500]
            if job.attempts >= MAX_ATTEMPTS:
                job.status = "failed"
            else:
                job.status = "pending"
                job.run_after = timezone.now() + timedelta(seconds=30 * 2 ** job.attempts)
        job.finished_at = timezone.now()
        job.save()
        return job
    return None
