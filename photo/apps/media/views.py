"""
Vues opérationnelles pour l'upload, le traitement et la suppression des médias d'événements.

Ce module orchestre le pipeline complet d'ingestion de photos :
1. `make_thumbnail` : Génération de miniatures avec redressement automatique de l'orientation EXIF.
2. `AdminMediaUploadView` : Réception de lots de photos, validation de sécurité, extraction biométrique
   et déclenchement de la réconciliation asynchrone Celery avec les participants.
3. `AdminMediaDeleteView` : Suppression étanche d'une photo et nettoyage effectif des fichiers sur disque.
"""

import os
import logging
from io import BytesIO
from PIL import Image, ImageOps
from django.core.files.base import ContentFile
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAdminUser
from rest_framework.parsers import MultiPartParser, FormParser
from drf_spectacular.utils import extend_schema, OpenApiTypes

from apps.events.models import Event
from apps.media.models import Photo
from apps.media.serializers import MultiFileUploadSerializer, PhotoPatchSerializer, AdminPhotoListSerializer
from apps.media.validators import validate_uploaded_image
from apps.faces.queue import enqueue
from apps.faces.tasks import index_event_photos
from apps.organizations.permissions import IsOrganizationMember, get_user_organization

logger = logging.getLogger(__name__)


def make_thumbnail(file_obj):
    """
    Génère une miniature allégée (max 400x400) au format JPEG.

    Traitement critique d'orientation :
    Les smartphones et reflex modernes enregistrent l'orientation de prise de vue
    dans les métadonnées EXIF (orientation 3, 6 ou 8). Si l'image n'est pas redressée
    via `ImageOps.exif_transpose`, la photo apparaît tournée de 90° ou 180° dans le navigateur.
    La conversion en mode 'RGB' évite toute exception lors de l'enregistrement en JPEG
    si la photo originale contient un canal alpha transparent (RGBA/PNG).
    """
    try:
        file_obj.seek(0)
        img = Image.open(file_obj)
        # Redressement automatique selon les métadonnées de rotation du capteur photo
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        # Rééchantillonnage de haute fidélité LANCZOS pour préserver le piqué des visages
        img.thumbnail((400, 400), Image.Resampling.LANCZOS)
        thumb_io = BytesIO()
        img.save(thumb_io, format="JPEG", quality=85)
        base_name = os.path.basename(file_obj.name)
        name, _ = os.path.splitext(base_name)
        return ContentFile(thumb_io.getvalue(), name=f"{name}_thumb.jpg")
    except Exception as e:
        logger.error(f"Erreur lors de la génération de la miniature: {e}")
        return None


class AdminMediaUploadView(APIView):
    """
    Point d'entrée principal pour l'envoi de photos de reportage par les photographes.
    Accepte soit un champ unique 'file', soit un envoi multiple 'files'.
    Gère la chaîne complète : Sécurité -> Miniature -> Sauvegarde -> IA faciale -> Celery.
    """
    permission_classes = [IsOrganizationMember]
    parser_classes = [MultiPartParser, FormParser]
    throttle_scope = 'admin_media'

    @extend_schema(
        tags=["Administration"],
        summary="Upload multiple de photos avec indexation faciale",
        description=(
            "Téléversement d'une ou plusieurs photos pour un événement (champ `files`).\n"
            "Pour chaque fichier :\n"
            "1. Enregistre le média original.\n"
            "2. Crée la miniature Pillow (400x400 max) avec correction EXIF.\n"
            "3. Met en file l'extraction des visages et des embeddings 512D (`FaceIndex`).\n"
            "4. Actualise le matching en tâche de fond pour les participants déjà inscrits."
        ),
        request=MultiFileUploadSerializer,
        responses={
            201: OpenApiTypes.OBJECT,
            400: OpenApiTypes.OBJECT,
            503: OpenApiTypes.OBJECT,
        }
    )
    def post(self, request, slug):
        event = get_object_or_404(Event, slug=slug)
        user_org = get_user_organization(request.user)

        # Contrôle multi-tenant : L'utilisateur doit appartenir à l'organisation de l'événement
        # (les rôles owner, manager et photographer sont tous autorisés à uploader des médias)
        if not (request.user.is_superuser or (event.organization and event.organization == user_org)):
            return Response(
                {"detail": "Vous n'avez pas l'autorisation d'ajouter des photos à cet événement."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Récupération tolérante des fichiers envoyés sous le nom 'files' ou 'file'
        files = request.FILES.getlist("files")
        if not files:
            single_file = request.FILES.get("file")
            if single_file:
                files = [single_file]

        if not files:
            return Response({"error": "Aucun fichier reçu (champ 'files' attendu)."}, status=status.HTTP_400_BAD_REQUEST)

        # Option : définir si le lot de photos est public dans la galerie (par défaut True)
        is_public_param = request.data.get("isPublic")
        if is_public_param is None:
            is_public_param = request.data.get("is_public")
        if is_public_param is not None:
            if isinstance(is_public_param, str):
                default_is_public = is_public_param.lower() in ("true", "1", "yes")
            else:
                default_is_public = bool(is_public_param)
        else:
            default_is_public = True

        # Quota de photos du forfait
        org = event.organization
        if org and org.max_photos is not None:
            used = Photo.objects.filter(event__organization=org).count()
            if used + len(files) > org.max_photos:
                return Response(
                    {"detail": f"Quota de photos dépassé ({used}/{org.max_photos}). Contactez le support pour changer de forfait."},
                    status=status.HTTP_402_PAYMENT_REQUIRED,
                )

        processed_count = 0
        processed_photo_ids = []
        upload_errors = []
        server_errors = []
        indexing_errors = []
        for uploaded_file in files:
            try:
                # 0. Validation stricte de sécurité (taille, extension, type MIME, intégrité Pillow)
                validate_uploaded_image(uploaded_file, max_mb=25)

                # 1. Génération de la miniature avec redressement EXIF
                thumb_content = make_thumbnail(uploaded_file)
                uploaded_file.seek(0)

                # 2. Sauvegarde de la Photo rattachée à l'événement
                photo = Photo(
                    event=event,
                    file=uploaded_file,
                    is_public=default_is_public,
                )
                if thumb_content:
                    photo.thumbnail = thumb_content
                photo.save()
                processed_photo_ids.append(photo.pk)
                processed_count += 1
            except ValidationError as exc:
                upload_errors.append({
                    "file": uploaded_file.name,
                    "error": str(exc.detail),
                })
            except Exception:
                logger.exception("Erreur lors du traitement du fichier %s.", uploaded_file.name)
                server_errors.append(uploaded_file.name)
                upload_errors.append({
                    "file": uploaded_file.name,
                    "error": "Le fichier n'a pas pu être enregistré.",
                })

        if processed_photo_ids:
            try:
                enqueue(index_event_photos, event.slug, processed_photo_ids)
            except Exception:
                logger.exception(
                    "Photos %s enregistrées, mais impossible de mettre leur indexation en file.",
                    processed_photo_ids,
                )
                indexing_errors.append({
                    "photoIds": processed_photo_ids,
                    "error": "Photos enregistrées, mais indexation non planifiée. Vérifiez le worker Celery et Redis.",
                })

        response_data = {"received": processed_count}
        if processed_count:
            response_data["indexing"] = "queued"
        if indexing_errors:
            response_data["indexing"] = "unavailable"
            response_data["indexingErrors"] = indexing_errors
        if upload_errors:
            response_data["uploadErrors"] = upload_errors
        if processed_count:
            return Response(response_data, status=status.HTTP_201_CREATED)
        if server_errors:
            return Response(response_data, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response(response_data, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(
        tags=["Administration"],
        summary="Lister toutes les photos d'un événement (publiques + privées)",
        description=(
            "Retourne la liste intégrale des photos d'un événement, qu'elles soient publiques ou privées.\n"
            "Indispensable pour l'organisateur qui souhaite retrouver et réactiver une photo passée en privé.\n"
            "Chaque photo est représentée par : `id`, `thumbnail`, `isPublic`, `legend`, `createdAt`."
        ),
        responses={200: AdminPhotoListSerializer(many=True)}
    )
    def get(self, request, slug):
        event = get_object_or_404(Event, slug=slug)
        user_org = get_user_organization(request.user)

        # Contrôle multi-tenant
        if not (request.user.is_superuser or (event.organization and event.organization == user_org)):
            return Response(
                {"detail": "Vous n'avez pas l'autorisation de consulter les médias de cet événement."},
                status=status.HTTP_403_FORBIDDEN
            )

        photos = (
            Photo.objects
            .filter(event=event)
            .order_by("-created_at")
            .only("id", "thumbnail", "file", "is_public", "legend", "created_at")
        )
        serializer = AdminPhotoListSerializer(photos, many=True, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)


class AdminMediaDeleteView(APIView):
    """
    Gestion individuelle d'une photo : modification (visibilité publique / légende) ou suppression.
    """
    permission_classes = [IsOrganizationMember]

    @extend_schema(
        tags=["Administration"],
        summary="Modifier la visibilité ou la légende d'une photo",
        description="Permet à l'organisateur de choisir si une photo est exposée dans la galerie publique (`isPublic: true/false`) et d'éditer sa légende.",
        request=PhotoPatchSerializer,
        responses={200: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT}
    )
    def patch(self, request, pk):
        photo = get_object_or_404(Photo, pk=pk)
        user_org = get_user_organization(request.user)
        is_member = request.user.is_superuser or (photo.event.organization and photo.event.organization == user_org)
        if not is_member:
            return Response(
                {"detail": "Vous n'avez pas l'autorisation de modifier cette photo."},
                status=status.HTTP_403_FORBIDDEN
            )

        is_public_param = request.data.get("isPublic")
        if is_public_param is None:
            is_public_param = request.data.get("is_public")
        if is_public_param is not None:
            if isinstance(is_public_param, str):
                photo.is_public = is_public_param.lower() in ("true", "1", "yes")
            else:
                photo.is_public = bool(is_public_param)

        if "legend" in request.data:
            photo.legend = request.data["legend"]

        photo.save()
        return Response({
            "id": photo.id,
            "isPublic": photo.is_public,
            "legend": photo.legend,
            "message": "Photo mise à jour avec succès."
        }, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Administration"],
        summary="Suppression d'une photo",
        description="Supprime la photo et tous ses index faciaux associés.",
        responses={200: OpenApiTypes.OBJECT}
    )
    def delete(self, request, pk):
        photo = get_object_or_404(Photo, pk=pk)
        # Vérification Multi-Tenant : seuls les membres de l'organisation hôte peuvent supprimer
        user_org = get_user_organization(request.user)
        is_owner = request.user.is_superuser or (photo.event.organization and photo.event.organization == user_org)
        if not is_owner:
            return Response(
                {"detail": "Vous n'avez pas l'autorisation de supprimer cette photo."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Suppression des fichiers physiques sur le disque pour libérer l'espace de stockage
        if photo.file:
            photo.file.delete(save=False)
        if photo.thumbnail:
            photo.thumbnail.delete(save=False)
        # Suppression en base (entraîne en cascade la suppression des FaceIndex et PhotoMatch)
        photo.delete()
        return Response({"message": "Photo supprimée avec succès."}, status=status.HTTP_200_OK)


# ==============================================================================
# ARCHIVES (administrateur plateforme)
# ==============================================================================
from django.http import FileResponse
from rest_framework.permissions import IsAdminUser
from apps.media.models import EventArchive
from apps.faces import archive as archive_service


def _archive_payload(a):
    org = a.event.organization
    return {
        "id": a.id,
        "event": a.event.slug,
        "organization": org.name if org else None,
        "organizationHasAccess": org.has_access if org else False,
        "status": a.status,
        "faceCount": a.face_count,
        "sizeBytes": a.size_bytes,
        "rawSizeBytes": a.raw_size_bytes,
        "archivedAt": a.archived_at,
        "reviewAt": a.review_at,
        "reviewDue": a.review_due,
        "paidUntil": a.paid_until,
        "hold": a.hold,
        "deleteBlockedReason": a.delete_block_reason(),
    }


class AdminArchiveListView(APIView):
    """Liste des archives avec leur état de décision (filtres : ?status=archived&due=1)."""
    permission_classes = [IsAdminUser]

    @extend_schema(tags=["Plateforme Admin"], summary="Lister les archives d'événements", responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        qs = EventArchive.objects.select_related("event__organization")
        if request.query_params.get("status"):
            qs = qs.filter(status=request.query_params["status"])
        archives = [_archive_payload(a) for a in qs]
        if request.query_params.get("due"):
            archives = [a for a in archives if a["reviewDue"]]
        return Response(archives)


class AdminArchiveActionView(APIView):
    """
    Décision sur une archive. Corps : `{"action": "extend|hold|release|restore|delete", "days": 90}`.
    `delete` répond 409 si l'organisation a un abonnement actif, a payé la conservation, ou si le délai de revue n'est pas atteint.
    """
    permission_classes = [IsAdminUser]

    @extend_schema(tags=["Plateforme Admin"], summary="Décider du sort d'une archive", request=OpenApiTypes.OBJECT, responses={200: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT})
    def post(self, request, pk):
        archive = get_object_or_404(EventArchive.objects.select_related("event__organization"), pk=pk)
        action = request.data.get("action")
        try:
            if action == "extend":
                days = int(request.data.get("days", 0))
                if days < 1:
                    return Response({"detail": "`days` doit être >= 1."}, status=status.HTTP_400_BAD_REQUEST)
                archive_service.extend_paid_retention(archive, days)
            elif action == "hold":
                archive_service.set_hold(archive, True)
            elif action == "release":
                archive_service.set_hold(archive, False)
            elif action == "restore":
                archive_service.restore_event(archive)
            elif action == "delete":
                archive_service.delete_archive(archive)
            else:
                return Response({"detail": "Action inconnue."}, status=status.HTTP_400_BAD_REQUEST)
        except archive_service.ArchiveBlocked as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except archive_service.ArchiveError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        archive.refresh_from_db()
        return Response(_archive_payload(archive))


class AdminArchiveExportView(APIView):
    """Export du fichier d'archive CHIFFRÉ (pour le déplacer vers un autre stockage). Illisible sans ARCHIVE_ENCRYPTION_KEY."""
    permission_classes = [IsAdminUser]

    @extend_schema(tags=["Plateforme Admin"], summary="Exporter le fichier d'archive chiffré", responses={200: OpenApiTypes.BINARY})
    def get(self, request, pk):
        archive = get_object_or_404(EventArchive, pk=pk)
        if archive.status == "deleted" or not archive.file:
            return Response({"detail": "Aucun fichier à exporter."}, status=status.HTTP_404_NOT_FOUND)
        from apps.participants.models import audit
        audit("archive_exported", event_id=archive.event_id, detail=f"par {request.user.pk}")
        return FileResponse(archive.file.open("rb"), as_attachment=True, filename=f"archive-{archive.event.slug}.npz.enc")
