"""
Modèles de données pour le stockage et l'indexation des Médias (Photos, Visages, Vidéos).

Ce module structure la conservation des contenus audiovisuels des événements :
1. `Photo` : Fichier haute résolution avec partitionnement mensuel et indexation optimisée.
2. `FaceIndex` : Vecteurs d'empreintes faciales (embeddings 512D) et boîtes englobantes (bounding boxes).
3. `Video` : Vidéo récapitulative (aftermovie) associée à un événement.
"""

import os
import uuid
from django.db import models
from django.utils import timezone
from apps.events.models import Event


def _tenant_path(folder, instance, filename):
    """
    Chemin de stockage imprévisible et cloisonné par organisation :
    `<dossier>/org-<id>/event-<id>/<uuid>.<ext>` (le nom d'origine du client n'est jamais conservé).
    """
    ext = os.path.splitext(filename)[1].lower() or ".jpg"
    event = instance.event
    return f"{folder}/org-{event.organization_id or 0}/event-{event.pk}/{uuid.uuid4().hex}{ext}"


def archive_upload_path(instance, filename):
    event = instance.event
    return f"archives/org-{event.organization_id or 0}/event-{event.pk}/{uuid.uuid4().hex}.npz.enc"


def video_upload_path(instance, filename):
    return _tenant_path("videos", instance, filename)


def validate_video_file(file_obj):
    """Contrôle de l'aftermovie : extension MP4/WebM uniquement et taille plafonnée (VIDEO_MAX_MB)."""
    from django.conf import settings
    from django.core.exceptions import ValidationError
    ext = os.path.splitext(file_obj.name)[1].lower()
    if ext not in (".mp4", ".webm"):
        raise ValidationError("Format vidéo non supporté : MP4 ou WebM uniquement.")
    max_mb = getattr(settings, "VIDEO_MAX_MB", 300)
    if file_obj.size > max_mb * 1024 * 1024:
        raise ValidationError(f"Vidéo trop volumineuse (maximum {max_mb} Mo).")


def photo_upload_path(instance, filename):
    return _tenant_path("photos", instance, filename)


def thumbnail_upload_path(instance, filename):
    return _tenant_path("thumbs", instance, filename)


class Photo(models.Model):
    """
    Représente une prise de vue officielle d'un événement.

    Organisation sur le stockage :
    L'attribut `upload_to=photo_upload_path` organise automatiquement les fichiers
    dans des sous-dossiers par année et mois. Cette pratique évite d'engorger un répertoire unique
    avec des dizaines de milliers de fichiers, ce qui dégraderait les performances du système de fichiers (inode lookups).
    """
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="photos")
    file = models.ImageField(upload_to=photo_upload_path, help_text="Image source en haute définition")
    thumbnail = models.ImageField(upload_to=thumbnail_upload_path, null=True, blank=True, help_text="Miniature allégée pour affichage rapide")
    legend = models.CharField(max_length=200, blank=True, help_text="Légende ou description optionnelle")
    is_public = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Visible dans la galerie publique de l'événement"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Photo"
        verbose_name_plural = "Photos"
        # Index composite couvrant la requête principale de consultation de galerie :
        # WHERE event_id = X AND is_public = TRUE ORDER BY created_at DESC
        indexes = [
            models.Index(fields=["event", "is_public", "-created_at"]),
        ]

    def __str__(self):
        return f"Photo {self.id} ({self.event.slug})"


class FaceIndex(models.Model):
    """
    Indexation vectorielle des visages présents sur une photo.

    Principe de granularité :
    Il existe une relation 1-à-plusieurs entre une photo et ses visages.
    Si une photo de groupe met en scène 6 convives, le moteur de détection créera 6 instances distinctes de `FaceIndex`.
    """
    photo = models.ForeignKey(Photo, on_delete=models.CASCADE, related_name="face_indexes")
    # Vecteur numérique dense de 512 flottants représentant la signature biométrique mathématique du visage (ArcFace)
    embedding = models.JSONField(help_text="Signature vectorielle 512D du visage")
    # Coordonnées du rectangle encadrant le visage dans l'image [x1, y1, x2, y2]
    bbox = models.JSONField(null=True, blank=True, help_text="Boîte englobante [x1, y1, x2, y2]")

    class Meta:
        verbose_name = "Index facial"
        verbose_name_plural = "Index faciaux"
        indexes = [
            models.Index(fields=["photo"]),
        ]

    def __str__(self):
        return f"FaceIndex {self.id} (Photo {self.photo_id})"


class Video(models.Model):
    """
    Fichier vidéo ou aftermovie associé à un événement.
    Relation 1-à-1 avec l'événement pour garantir une vidéo maîtresse unique par manifestation.
    """
    event = models.OneToOneField(Event, on_delete=models.CASCADE, related_name="video")
    file = models.FileField(upload_to=video_upload_path, validators=[validate_video_file], help_text="Fichier vidéo MP4/WebM")
    title = models.CharField(max_length=200, help_text="Titre de la vidéo")
    duration = models.CharField(max_length=20, help_text="Durée lisible (ex: '3:45')")
    size_label = models.CharField(max_length=20, help_text="Taille lisible (ex: '45 Mo')")

    class Meta:
        verbose_name = "Vidéo"
        verbose_name_plural = "Vidéos"

    def __str__(self):
        return f"Video {self.title} ({self.event.slug})"


class EventArchive(models.Model):
    """
    Archive compressée et chiffrée des empreintes faciales d'un événement terminé.

    Cycle de vie :
      archived  -> les empreintes (FaceIndex) sont retirées de la base active et stockées ici (npz compressé + chiffré)
      restored  -> les empreintes ont été remises en base (l'archive reste en stockage)
      deleted   -> suppression définitive (fichier, correspondances et inscriptions)

    Suppression interdite tant que : l'organisation a un abonnement actif, la conservation est payée
    (`paid_until`), une mise en attente manuelle est posée (`hold`), ou le délai de revue n'est pas atteint.
    """
    STATUS = [("archived", "Archivée"), ("restored", "Restaurée"), ("deleted", "Supprimée")]
    event = models.OneToOneField(Event, on_delete=models.CASCADE, related_name="archive")
    status = models.CharField(max_length=10, choices=STATUS, default="archived", db_index=True)
    file = models.FileField(upload_to=archive_upload_path, null=True, blank=True, max_length=300)
    sha256 = models.CharField(max_length=64, blank=True)
    face_count = models.PositiveIntegerField(default=0)
    raw_size_bytes = models.PositiveBigIntegerField(default=0, help_text="Taille avant compression (JSON en base)")
    size_bytes = models.PositiveBigIntegerField(default=0, help_text="Taille de l'archive stockée")
    archived_at = models.DateTimeField(default=timezone.now)
    review_at = models.DateTimeField(help_text="Date à partir de laquelle une décision (supprimer / exporter / prolonger) est possible")
    review_flagged_at = models.DateTimeField(null=True, blank=True)
    paid_until = models.DateTimeField(null=True, blank=True, help_text="Conservation payée par le client jusqu'à cette date")
    hold = models.BooleanField(default=False, help_text="Mise en attente manuelle : suppression interdite")
    note = models.CharField(max_length=300, blank=True)

    class Meta:
        verbose_name = "Archive d'événement"
        verbose_name_plural = "Archives d'événements"
        ordering = ["review_at"]

    def __str__(self):
        return f"Archive {self.event.slug} ({self.status})"

    @property
    def review_due(self):
        return self.status in ("archived", "restored") and self.review_at <= timezone.now()

    def delete_block_reason(self):
        """Retourne la raison qui interdit la suppression, ou None si elle est autorisée."""
        if self.status == "deleted":
            return "Archive déjà supprimée."
        now = timezone.now()
        if self.review_at > now:
            return f"Délai de revue non atteint (jusqu'au {self.review_at:%d/%m/%Y})."
        if self.hold:
            return "Mise en attente manuelle (hold)."
        if self.paid_until and self.paid_until > now:
            return f"Conservation payée jusqu'au {self.paid_until:%d/%m/%Y}."
        org = self.event.organization
        if org is not None and org.has_access:
            return "L'organisation a un abonnement actif."
        return None
