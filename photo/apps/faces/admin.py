from django.contrib import admin
from .models import BackgroundJob


@admin.register(BackgroundJob)
class BackgroundJobAdmin(admin.ModelAdmin):
    """Suivi de la file de tâches (indexation, matching) : voir les échecs et leur message d'erreur."""
    list_display = ("id", "task", "args", "status", "attempts", "run_after", "finished_at", "last_error")
    list_filter = ("status", "task")
    readonly_fields = ("task", "args", "attempts", "last_error", "created_at", "started_at", "finished_at")
