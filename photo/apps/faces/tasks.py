import logging
import numpy as np
from celery import shared_task
from django.db import transaction
from apps.participants.models import Participant, FaceReference, PhotoMatch, EventParticipation
from apps.media.models import FaceIndex, Photo
from .queue import enqueue
from .utils import MATCH_THRESHOLD, extract_embeddings_from_bytes

logger = logging.getLogger(__name__)

@shared_task(autoretry_for=(Exception,), retry_backoff=True, retry_kwargs={"max_retries": 3})
def index_event_photos(event_slug: str, photo_ids: list[int]):
    """Indexe un lot de photos puis recalcule une fois les correspondances de l'événement."""
    photos = Photo.objects.filter(
        event__slug=event_slug,
        pk__in=photo_ids,
    ).select_related("event")
    for photo in photos.iterator():
        with photo.file.open("rb") as image_file:
            face_results = extract_embeddings_from_bytes(image_file.read())

        with transaction.atomic():
            FaceIndex.objects.filter(photo=photo).delete()
            FaceIndex.objects.bulk_create([
                FaceIndex(
                    photo=photo,
                    embedding=face["embedding"],
                    bbox=face.get("bbox"),
                )
                for face in face_results
            ])

    # Étanchéité : seuls les participants inscrits à CET événement sont recalculés
    # (jamais les participants d'autres événements ou d'autres organisations).
    participant_ids = EventParticipation.objects.filter(
        event__slug=event_slug,
        participant__face_reference__isnull=False,
    ).values_list("participant_id", flat=True)
    for participant_id in participant_ids:
        enqueue(match_participant_to_event, participant_id, event_slug)

    logger.info(
        "Indexation faciale terminée: événement=%s photos=%s",
        event_slug,
        len(photo_ids),
    )
    return {"event_slug": event_slug, "indexed_photos": len(photo_ids)}


@shared_task
def match_participant_to_event(participant_id: int, event_slug: str):
    """
    Tâche de matching facial : compare l'embedding de référence (512D)
    avec tous les FaceIndex des photos publiques de l'événement.
    Optimisé par calcul matriciel NumPy ultra-rapide.
    """
    logger.info(f"Début du matching facial: participant={participant_id}, event={event_slug}")

    # Événement archivé : les empreintes ne sont plus en base. Ne rien recalculer (sinon les correspondances seraient effacées).
    from apps.media.models import EventArchive
    if EventArchive.objects.filter(event__slug=event_slug, status="archived").exists():
        return {"matched": 0, "status": "archived"}

    def _set_ready():
        Participant.objects.filter(pk=participant_id).update(match_status="ready")
        EventParticipation.objects.filter(
            participant_id=participant_id, event__slug=event_slug
        ).update(match_status="ready")

    if not EventParticipation.objects.filter(participant_id=participant_id, event__slug=event_slug).exists():
        logger.warning("Participant %s non inscrit à l'événement %s : matching ignoré.", participant_id, event_slug)
        return {"matched": 0, "status": "not_registered"}
    try:
        ref = FaceReference.objects.get(participant_id=participant_id)
    except FaceReference.DoesNotExist:
        logger.warning(f"FaceReference introuvable pour participant {participant_id}")
        return {"matched": 0, "status": "no_reference"}

    ref_embedding = np.array(ref.embedding, dtype=np.float32)

    # Récupère tous les FaceIndex de TOUTES les photos de cet événement (publiques et privées)
    face_indexes_qs = FaceIndex.objects.filter(
        photo__event__slug=event_slug
    ).values_list("photo_id", "embedding")

    # Matérialiser en mémoire en une seule passe (évite le double-hit DB de .exists() + itération)
    face_indexes = list(face_indexes_qs)
    if not face_indexes:
        PhotoMatch.objects.filter(participant_id=participant_id, photo__event__slug=event_slug).delete()
        _set_ready()
        return {"matched": 0, "status": "ready"}

    photo_ids = []
    embeddings_list = []
    for photo_id, emb in face_indexes:
        photo_ids.append(photo_id)
        embeddings_list.append(emb)

    matrix = np.array(embeddings_list, dtype=np.float32)

    # Normalisation L2
    ref_norm = ref_embedding / (np.linalg.norm(ref_embedding) + 1e-10)
    matrix_norms = np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-10
    normalized_matrix = matrix / matrix_norms

    # Similarité cosinus vectorisée pour l'ensemble des visages en une opération
    scores = np.dot(normalized_matrix, ref_norm)

    matched_indices = np.where(scores >= MATCH_THRESHOLD)[0]
    matched_photo_ids = {photo_ids[idx] for idx in matched_indices}

    with transaction.atomic():
        # Retire les correspondances devenues obsolètes (photo ré-indexée, seuil changé...)
        PhotoMatch.objects.filter(
            participant_id=participant_id, photo__event__slug=event_slug
        ).exclude(photo_id__in=matched_photo_ids).delete()
        for p_id in matched_photo_ids:
            PhotoMatch.objects.get_or_create(
                participant_id=participant_id,
                photo_id=p_id,
            )

    _set_ready()
    logger.info(f"Matching terminé pour participant {participant_id}: {len(matched_photo_ids)} photos matchées.")
    return {"matched": len(matched_photo_ids), "status": "ready"}


@shared_task
def archive_and_review_task():
    """
    Tâche planifiée : archive les événements terminés (compression + chiffrement, rien n'est supprimé),
    signale les archives arrivées à échéance de décision, et nettoie les empreintes de référence orphelines.
    """
    from datetime import timedelta
    from django.utils import timezone
    from apps.participants.models import audit
    from .archive import archive_due_events, flag_reviews_due

    result = archive_due_events()
    result["reviews_due"] = flag_reviews_due()

    orphan_refs = FaceReference.objects.filter(
        participant__participations__isnull=True,
        created_at__lt=timezone.now() - timedelta(days=1),
    )
    deleted_refs, _ = orphan_refs.delete()
    if deleted_refs:
        audit("purge_references", detail=f"{deleted_refs} empreintes de référence orphelines supprimées")
    result["orphan_references"] = deleted_refs
    logger.info("Archivage planifié: %s", result)
    return result
