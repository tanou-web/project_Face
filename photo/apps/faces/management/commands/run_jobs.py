"""Worker de tâches pour PythonAnywhere (tâche « always-on ») : `python manage.py run_jobs`."""
import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.faces.queue import enqueue, recover_stale_jobs, run_next_job


class Command(BaseCommand):
    help = "Exécute en boucle les tâches de la table BackgroundJob (indexation, matching) et l'archivage planifié."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Traite les tâches dues puis s'arrête (utile pour tester).")
        parser.add_argument("--sleep", type=float, default=3.0, help="Secondes d'attente quand la file est vide.")
        parser.add_argument("--archive-every-hours", type=float, default=6.0)

    def handle(self, *args, **opts):
        from apps.faces.tasks import archive_and_review_task

        next_archive = timezone.now()
        self.stdout.write("Worker de tâches démarré.")
        while True:
            recover_stale_jobs()
            if timezone.now() >= next_archive:
                enqueue(archive_and_review_task)
                next_archive = timezone.now() + timedelta(hours=opts["archive_every_hours"])
            job = run_next_job()
            if job is not None:
                self.stdout.write(f"{job.task} -> {job.status}")
                continue
            if opts["once"]:
                return
            time.sleep(opts["sleep"])
