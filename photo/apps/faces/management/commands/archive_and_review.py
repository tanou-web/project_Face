from django.core.management.base import BaseCommand

from apps.faces.tasks import archive_and_review_task


class Command(BaseCommand):
    help = "Archive les événements terminés et signale les décisions à prendre (à lancer à la main ou en tâche planifiée)."

    def handle(self, *args, **opts):
        self.stdout.write(str(archive_and_review_task()))
