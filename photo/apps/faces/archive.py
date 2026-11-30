"""
Archivage des empreintes faciales d'un événement terminé (compression + chiffrement), restauration et suppression encadrée.

Principe de sécurité : le fichier d'archive est écrit et RELU (somme de contrôle) AVANT que la moindre empreinte
ne soit retirée de la base. En cas d'échec, rien n'est supprimé.
"""
import base64
import hashlib
import io
import logging
from datetime import timedelta

import numpy as np
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from apps.media.models import EventArchive, FaceIndex, Photo
from apps.participants.models import EventParticipation, PhotoMatch, audit

logger = logging.getLogger(__name__)


class ArchiveError(Exception):
    pass


class ArchiveBlocked(ArchiveError):
    """Action refusée par une règle métier (abonnement actif, conservation payée, hold, délai de revue)."""


def _fernet():
    key = getattr(settings, "ARCHIVE_ENCRYPTION_KEY", "")
    if not key:
        if not settings.DEBUG:
            raise ArchiveError("ARCHIVE_ENCRYPTION_KEY non définie : archivage biométrique refusé (données non chiffrées).")
        key = base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest()).decode()
    return Fernet(key.encode() if isinstance(key, str) else key)


def _pack(face_rows):
    """face_rows: liste de (photo_id, embedding, bbox) -> bytes npz compressé."""
    photo_ids = np.array([r[0] for r in face_rows], dtype=np.int64)
    embeddings = np.array([r[1] for r in face_rows], dtype=np.float32)
    bboxes = np.array([r[2] if r[2] else [np.nan] * 4 for r in face_rows], dtype=np.float32)
    buffer = io.BytesIO()
    np.savez_compressed(buffer, photo_ids=photo_ids, embeddings=embeddings, bboxes=bboxes)
    return buffer.getvalue()


def _unpack(blob):
    data = np.load(io.BytesIO(blob), allow_pickle=False)
    return data["photo_ids"], data["embeddings"], data["bboxes"]


def archive_event(event, review_days=None):
    """
    Archive les empreintes d'un événement. Retourne l'EventArchive, ou None s'il n'y a rien à archiver.
    """
    review_days = settings.ARCHIVE_REVIEW_DAYS if review_days is None else review_days
    existing = EventArchive.objects.filter(event=event).first()
    if existing and existing.status == "archived":
        return existing

    rows = list(FaceIndex.objects.filter(photo__event=event).values_list("photo_id", "embedding", "bbox"))
    if not rows:
        return None

    raw_size = sum(len(str(r[1])) + len(str(r[2])) for r in rows)
    encrypted = _fernet().encrypt(_pack(rows))
    checksum = hashlib.sha256(encrypted).hexdigest()

    archive = existing or EventArchive(event=event)
    old_file = archive.file.name if archive.pk and archive.file else None
    archive.status = "archived"
    archive.face_count = len(rows)
    archive.raw_size_bytes = raw_size
    archive.size_bytes = len(encrypted)
    archive.sha256 = checksum
    archive.archived_at = timezone.now()
    archive.review_at = archive.archived_at + timedelta(days=review_days)
    archive.review_flagged_at = None
    archive.file.save("archive.npz.enc", ContentFile(encrypted), save=False)

    # Relecture de contrôle AVANT toute suppression
    with archive.file.open("rb") as stored:
        if hashlib.sha256(stored.read()).hexdigest() != checksum:
            archive.file.delete(save=False)
            raise ArchiveError("Vérification de l'archive échouée : aucune empreinte supprimée.")

    with transaction.atomic():
        archive.save()
        FaceIndex.objects.filter(photo__event=event).delete()
    if old_file and old_file != archive.file.name:
        archive.file.storage.delete(old_file)
    audit("archive_created", event_id=event.pk, detail=f"{len(rows)} empreintes, {len(encrypted)} octets")
    return archive


def read_archive(archive):
    """Lit, vérifie et déchiffre une archive -> (photo_ids, embeddings, bboxes)."""
    if not archive.file:
        raise ArchiveError("Aucun fichier d'archive.")
    with archive.file.open("rb") as stored:
        encrypted = stored.read()
    if hashlib.sha256(encrypted).hexdigest() != archive.sha256:
        raise ArchiveError("Somme de contrôle invalide : archive corrompue.")
    try:
        return _unpack(_fernet().decrypt(encrypted))
    except InvalidToken as exc:
        raise ArchiveError("Déchiffrement impossible (clé ARCHIVE_ENCRYPTION_KEY incorrecte).") from exc


def restore_event(archive):
    """Remet les empreintes en base active (ex. client qui souscrit à nouveau ou litige)."""
    if archive.status == "deleted":
        raise ArchiveError("Archive supprimée : restauration impossible.")
    photo_ids, embeddings, bboxes = read_archive(archive)
    valid = set(Photo.objects.filter(event=archive.event, pk__in=photo_ids.tolist()).values_list("pk", flat=True))
    objs = [
        FaceIndex(
            photo_id=int(pid),
            embedding=emb.tolist(),
            bbox=None if np.isnan(box).any() else box.tolist(),
        )
        for pid, emb, box in zip(photo_ids, embeddings, bboxes)
        if int(pid) in valid
    ]
    with transaction.atomic():
        FaceIndex.objects.filter(photo__event=archive.event).delete()
        FaceIndex.objects.bulk_create(objs, batch_size=500)
        archive.status = "restored"
        archive.save(update_fields=["status"])
    audit("archive_restored", event_id=archive.event_id, detail=f"{len(objs)} empreintes")
    return len(objs)


def extend_paid_retention(archive, days):
    """Le client a payé la conservation : suppression interdite pendant `days` jours de plus."""
    now = timezone.now()
    base = archive.paid_until if archive.paid_until and archive.paid_until > now else now
    archive.paid_until = base + timedelta(days=int(days))
    archive.save(update_fields=["paid_until"])
    audit("archive_paid_extended", event_id=archive.event_id, detail=f"jusqu'au {archive.paid_until:%Y-%m-%d}")
    return archive


def set_hold(archive, hold):
    archive.hold = bool(hold)
    archive.save(update_fields=["hold"])
    audit("archive_hold" if hold else "archive_hold_released", event_id=archive.event_id)
    return archive


def delete_archive(archive):
    """
    Suppression définitive : fichier d'archive, correspondances et inscriptions de l'événement.
    Refusée tant qu'une règle métier l'interdit (abonnement actif, conservation payée, hold, délai de revue).
    """
    reason = archive.delete_block_reason()
    if reason:
        raise ArchiveBlocked(reason)
    event = archive.event
    with transaction.atomic():
        FaceIndex.objects.filter(photo__event=event).delete()
        PhotoMatch.objects.filter(photo__event=event).delete()
        EventParticipation.objects.filter(event=event).delete()
        if archive.file:
            archive.file.delete(save=False)
        archive.file = None
        archive.status = "deleted"
        archive.save()
    audit("archive_deleted", event_id=event.pk)


def archive_due_events():
    """Archive les événements terminés depuis BIOMETRIC_RETENTION_DAYS jours."""
    from apps.events.models import Event

    limit = timezone.localdate() - timedelta(days=settings.BIOMETRIC_RETENTION_DAYS)
    stats = {"archived": 0, "errors": 0}
    for event in Event.objects.filter(date__lt=limit).select_related("organization"):
        try:
            if archive_event(event):
                stats["archived"] += 1
        except ArchiveError:
            logger.exception("Archivage impossible pour l'événement %s", event.slug)
            stats["errors"] += 1
    return stats


def flag_reviews_due():
    """Marque (une seule fois) les archives dont le délai de revue est atteint : décision à prendre par l'administrateur."""
    qs = EventArchive.objects.filter(status__in=["archived", "restored"], review_at__lte=timezone.now(), review_flagged_at__isnull=True)
    count = 0
    for archive in qs:
        archive.review_flagged_at = timezone.now()
        archive.save(update_fields=["review_flagged_at"])
        audit("archive_review_due", event_id=archive.event_id, detail=archive.delete_block_reason() or "suppression possible")
        count += 1
    return count
