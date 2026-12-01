"""
Modèles de données pour la gestion des Participants, de la Biométrie et de la Conformité RGPD.

Ce module structure les données des invités aux événements :
1. `Participant` : Fiche usager identifiée par son numéro WhatsApp avec machine à états de reconnaissance.
2. `FaceReference` : Empreinte faciale mathématique (Privacy-by-Design : zéro photo brute conservée).
3. `PhotoMatch` : Table de liaison établissant les correspondances entre photos d'événements et participants.
"""

import random
import secrets
from datetime import timedelta
from django.conf import settings
from django.db import models
from django.utils import timezone
from apps.events.models import Event
from apps.media.models import Photo


def generate_participant_token():
    """Génère un jeton secret cryptographiquement sûr pour le participant."""
    return secrets.token_urlsafe(32)


class Participant(models.Model):
    """
    Représente un invité ou participant à un ou plusieurs événements.

    L'unicité est portée par le numéro de téléphone au format E.164 (`+226...`),
    utilisé comme fiche contact (ex: pour WhatsApp par les organisateurs).
    L'accès aux photos et les actions RGPD sont protégés par un jeton secret `access_token`.
    """
    # Cycle de vie de la recherche faciale
    MATCH_STATUS = [
        ("no_reference", "Pas de photo de référence"), # Le participant n'a pas encore pris de selfie
        ("pending", "Matching en cours"),              # Selfie reçu, tâche Celery en cours d'exécution
        ("ready", "Matching terminé"),                 # Algorithme terminé, photos consultables
    ]
    first_name = models.CharField(max_length=100, help_text="Prénom de l'invité")
    last_name = models.CharField(max_length=100, help_text="Nom de famille de l'invité")
    phone = models.CharField(max_length=30, unique=True, db_index=True, help_text="Numéro WhatsApp normalisé E.164")
    access_token = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        help_text="Jeton de session secret pour accès aux photos et gestion RGPD"
    )
    match_status = models.CharField(max_length=20, choices=MATCH_STATUS, default="no_reference", db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Participant"
        verbose_name_plural = "Participants"
        indexes = [
            models.Index(fields=["phone"]),
            models.Index(fields=["access_token"]),
            models.Index(fields=["match_status"]),
        ]

    def save(self, *args, **kwargs):
        if not self.access_token:
            self.access_token = generate_participant_token()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.first_name} {self.last_name} ({self.phone})"


class FaceReference(models.Model):
    """
    Empreinte faciale de référence du participant.

    Principe de protection de la vie privée (Privacy by Design / RGPD) :
    Aucun fichier image brut (selfie original) n'est jamais conservé sur le serveur ou en base de données.
    Dès la réception du selfie, l'algorithme calcule immédiatement la projection mathématique
    (vecteur 512D) puis détruit l'image source. Ce vecteur unidirectionnel est irréversible
    (il est impossible de reconstituer le visage d'origine à partir des 512 nombres flottants).
    """
    participant = models.OneToOneField(Participant, on_delete=models.CASCADE, related_name="face_reference")
    # Liste de 512 nombres flottants (vecteur unitaire normalisé issu du modèle ArcFace)
    embedding = models.JSONField(help_text="Signature vectorielle 512D issue du selfie")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Référence faciale"
        verbose_name_plural = "Références faciales"

    def __str__(self):
        return f"FaceReference ({self.participant})"


class PhotoMatch(models.Model):
    """
    Table de correspondance indiquant qu'un participant a été identifié avec succès sur une photo.
    Assure une relation plusieurs-à-plusieurs (Many-to-Many) optimisée.
    """
    participant = models.ForeignKey(Participant, on_delete=models.CASCADE, related_name="matches")
    photo = models.ForeignKey(Photo, on_delete=models.CASCADE, related_name="matched_participants")

    class Meta:
        verbose_name = "Correspondance photo"
        verbose_name_plural = "Correspondances photos"
        # Empêche d'enregistrer deux fois le même match pour une paire (participant, photo)
        unique_together = ("participant", "photo")
        indexes = [
            models.Index(fields=["participant", "photo"]),
        ]

    def __str__(self):
        return f"Match P{self.participant_id} <-> Photo {self.photo_id}"


class EventParticipation(models.Model):
    """
    Inscription d'un participant à UN événement précis (scan effectué pour cet événement).

    C'est la clé de l'étanchéité multi-organisations : la comparaison faciale n'est jamais lancée
    entre un participant et les photos d'un événement pour lequel il ne s'est pas inscrit lui-même.
    Le statut de recherche est porté ici (et non plus globalement sur le participant).
    """
    participant = models.ForeignKey(Participant, on_delete=models.CASCADE, related_name="participations")
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="participations")
    match_status = models.CharField(max_length=20, choices=Participant.MATCH_STATUS, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Participation à un événement"
        verbose_name_plural = "Participations aux événements"
        unique_together = ("participant", "event")

    def __str__(self):
        return f"P{self.participant_id} @ {self.event_id} ({self.match_status})"


class Consent(models.Model):
    """
    Consentement d'un participant (journal historisé : on n'écrase jamais, on retire avec `withdrawn_at`).

    Trois consentements distincts (RGPD / loi burkinabè sur les données personnelles) :
    - `image`      : droit à l'image (être photographié lors de l'événement)
    - `gallery`    : publication dans la galerie
    - `biometric`  : traitement du visage (empreinte faciale) — obligatoire pour toute recherche par selfie
    Chaque ligne conserve la version du texte accepté pour pouvoir prouver ce qui a été accepté.
    """
    KINDS = [("image", "Droit à l'image"), ("gallery", "Publication en galerie"), ("biometric", "Traitement du visage")]
    participant = models.ForeignKey(Participant, on_delete=models.CASCADE, related_name="consents")
    kind = models.CharField(max_length=20, choices=KINDS, db_index=True)
    text_version = models.CharField(max_length=20)
    granted_at = models.DateTimeField(auto_now_add=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-granted_at"]
        indexes = [models.Index(fields=["participant", "kind", "withdrawn_at"])]

    @property
    def is_active(self):
        return self.withdrawn_at is None


class AuditLog(models.Model):
    """
    Journal d'audit des opérations biométriques (jamais de donnée biométrique ni de numéro en clair).
    Lecture seule dans l'admin ; seule l'application y écrit.
    """
    action = models.CharField(max_length=40, db_index=True)  # scan, consent_withdrawn, token_recovered, purge...
    participant_id = models.IntegerField(null=True, blank=True, db_index=True)  # pas de FK : survit à l'oubli
    event_id = models.IntegerField(null=True, blank=True)
    detail = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.action} p={self.participant_id} e={self.event_id}"


def audit(action, participant_id=None, event_id=None, detail=""):
    AuditLog.objects.create(action=action, participant_id=participant_id, event_id=event_id, detail=detail[:300])


class LivenessChallenge(models.Model):
    """
    Défi de vivacité à usage unique : « tournez la tête vers la gauche/droite ».
    La direction est tirée au hasard côté serveur, le défi expire vite et ne peut être consommé qu'une fois :
    une vidéo ou des photos préparées à l'avance ne peuvent donc pas le réussir.
    """
    DIRECTIONS = [("left", "Gauche"), ("right", "Droite")]
    token = models.CharField(max_length=64, unique=True, db_index=True)
    direction = models.CharField(max_length=5, choices=DIRECTIONS)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def issue(cls):
        ttl = getattr(settings, "LIVENESS_CHALLENGE_TTL_SECONDS", 120)
        return cls.objects.create(
            token=secrets.token_urlsafe(24),
            direction=random.SystemRandom().choice(["left", "right"]),
            expires_at=timezone.now() + timedelta(seconds=ttl),
        )

    @classmethod
    def consume(cls, token):
        """Consomme atomiquement le défi. Retourne sa direction, ou None s'il est inconnu, expiré ou déjà utilisé."""
        if not token:
            return None
        updated = cls.objects.filter(token=token, used=False, expires_at__gt=timezone.now()).update(used=True)
        if not updated:
            return None
        return cls.objects.get(token=token).direction
