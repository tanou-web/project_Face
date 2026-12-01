"""File d'attente de tâches en base de données (alternative à Celery/Redis, pour l'hébergement PythonAnywhere)."""
from django.db import models


class BackgroundJob(models.Model):
    """Tâche asynchrone en attente d'exécution par `manage.py run_jobs` (TASK_BACKEND=db)."""
    STATUS = [("pending", "En attente"), ("running", "En cours"), ("done", "Terminée"), ("failed", "Échec")]
    task = models.CharField(max_length=80, db_index=True)
    args = models.JSONField(default=list)
    status = models.CharField(max_length=10, choices=STATUS, default="pending", db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    run_after = models.DateTimeField(db_index=True)
    last_error = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["run_after", "id"]
        indexes = [models.Index(fields=["status", "run_after"])]

    def __str__(self):
        return f"{self.task}{tuple(self.args)} [{self.status}]"
