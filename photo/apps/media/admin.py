"""
Configuration de l'interface d'administration Django pour le module Médias.

Permet de superviser :
- Les photos téléversées et leur statut de visibilité publique
- Les indexations faciales (boîtes englobantes des visages détectés)
- Les vidéos associées aux événements.
"""

from django.contrib import admin
from .models import Photo, FaceIndex, Video


@admin.register(Photo)
class PhotoAdmin(admin.ModelAdmin):
    """Administration des clichés photographiques."""
    list_display = ("id", "event", "legend", "is_public", "created_at")
    list_filter = ("event", "is_public", "created_at")
    search_fields = ("legend", "event__name")


@admin.register(FaceIndex)
class FaceIndexAdmin(admin.ModelAdmin):
    """Surveillance des visages extraits par le modèle d'intelligence artificielle."""
    list_display = ("id", "photo", "bbox")
    list_filter = ("photo__event",)


@admin.register(Video)
class VideoAdmin(admin.ModelAdmin):
    """Administration des vidéos officielles d'événements."""
    list_display = ("title", "event", "duration", "size_label")


from django.contrib import messages
from django.utils import timezone
from apps.media.models import EventArchive
from apps.faces import archive as archive_service


@admin.register(EventArchive)
class EventArchiveAdmin(admin.ModelAdmin):
    """
    Décisions sur les archives d'événements : prolonger (conservation payée), mettre en attente,
    restaurer, exporter (téléchargement du fichier chiffré) ou supprimer — la suppression est refusée
    tant que l'organisation a un abonnement actif, que la conservation est payée ou qu'un hold est posé.
    """
    list_display = ("event", "organization", "status", "face_count", "size_ko", "archived_at", "review_at", "decision", "paid_until", "hold")
    list_filter = ("status", "hold")
    search_fields = ("event__slug", "event__name", "event__organization__name")
    readonly_fields = ("event", "status", "file", "sha256", "face_count", "raw_size_bytes", "size_bytes", "archived_at", "review_at", "review_flagged_at")
    actions = ["paid_90", "paid_365", "hold_on", "hold_off", "restore", "delete_definitively"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False  # la suppression passe uniquement par l'action contrôlée

    @admin.display(description="Organisation")
    def organization(self, obj):
        return obj.event.organization

    @admin.display(description="Taille (Ko)")
    def size_ko(self, obj):
        return round(obj.size_bytes / 1024, 1)

    @admin.display(description="Décision")
    def decision(self, obj):
        if obj.status == "deleted":
            return "supprimée"
        reason = obj.delete_block_reason()
        return "suppression possible" if reason is None else f"bloquée : {reason}"

    @admin.action(description="Conservation payée : +90 jours")
    def paid_90(self, request, queryset):
        for a in queryset:
            archive_service.extend_paid_retention(a, 90)

    @admin.action(description="Conservation payée : +365 jours")
    def paid_365(self, request, queryset):
        for a in queryset:
            archive_service.extend_paid_retention(a, 365)

    @admin.action(description="Mettre en attente (interdit la suppression)")
    def hold_on(self, request, queryset):
        for a in queryset:
            archive_service.set_hold(a, True)

    @admin.action(description="Lever la mise en attente")
    def hold_off(self, request, queryset):
        for a in queryset:
            archive_service.set_hold(a, False)

    @admin.action(description="Restaurer les empreintes en base active")
    def restore(self, request, queryset):
        for a in queryset:
            try:
                n = archive_service.restore_event(a)
                self.message_user(request, f"{a.event.slug} : {n} empreintes restaurées.")
            except archive_service.ArchiveError as exc:
                self.message_user(request, f"{a.event.slug} : {exc}", level=messages.ERROR)

    @admin.action(description="Supprimer définitivement (si autorisé)")
    def delete_definitively(self, request, queryset):
        for a in queryset:
            try:
                archive_service.delete_archive(a)
                self.message_user(request, f"{a.event.slug} : supprimée.")
            except archive_service.ArchiveError as exc:
                self.message_user(request, f"{a.event.slug} : refusée — {exc}", level=messages.ERROR)
