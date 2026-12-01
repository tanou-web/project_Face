"""
Configuration de l'interface d'administration Django pour le module Participants et RGPD.

Permet de superviser :
- Les profils des participants et l'état de leur reconnaissance biométrique
- Les métadonnées d'horodatage des références faciales (sans accès aux photos brutes)
- Les correspondances identifiées (PhotoMatch) entre clichés et participants.
"""

from django.contrib import admin
from .models import Participant, FaceReference, PhotoMatch, Consent, AuditLog, EventParticipation


@admin.register(Participant)
class ParticipantAdmin(admin.ModelAdmin):
    """Administration des comptes invités."""
    list_display = ("id", "first_name", "last_name", "phone", "match_status", "created_at")
    list_filter = ("match_status", "created_at")
    search_fields = ("first_name", "last_name", "phone")


@admin.register(FaceReference)
class FaceReferenceAdmin(admin.ModelAdmin):
    """Supervision des consentements et embeddings biométriques."""
    list_display = ("id", "participant", "created_at")
    search_fields = ("participant__first_name", "participant__last_name", "participant__phone")
    exclude = ("embedding",)  # l'empreinte n'est jamais affichée ni modifiable via l'admin


@admin.register(PhotoMatch)
class PhotoMatchAdmin(admin.ModelAdmin):
    """Audit des photos associées à chaque participant."""
    list_display = ("id", "participant", "photo")
    list_filter = ("photo__event",)
    search_fields = ("participant__first_name", "participant__phone", "photo__legend")


@admin.register(Consent)
class ConsentAdmin(admin.ModelAdmin):
    list_display = ("participant", "kind", "text_version", "granted_at", "withdrawn_at")
    list_filter = ("kind", "text_version")
    readonly_fields = ("participant", "kind", "text_version", "granted_at", "withdrawn_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "action", "participant_id", "event_id", "detail")
    list_filter = ("action",)
    readonly_fields = ("action", "participant_id", "event_id", "detail", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EventParticipation)
class EventParticipationAdmin(admin.ModelAdmin):
    list_display = ("participant", "event", "match_status", "created_at")
    list_filter = ("match_status",)
