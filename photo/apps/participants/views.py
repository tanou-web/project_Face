"""
Vues pour l'enregistrement des participants, l'ingestion biométrique et la conformité RGPD.

Ce module gère le cycle de vie complet des invités :
1. `_check_participant_ownership` : Authentification allégée sans mot de passe via jeton cryptographique SHA-256.
2. `ParticipantView` : Identification ou inscription (Upsert) basée sur le numéro WhatsApp.
3. `FaceReferenceView` : Ingestion sécurisée du selfie, extraction de l'embedding 512D et destruction de l'image source.
4. `ParticipantDeleteView` : Droit à l'oubli intégral (effacement complet des données personnelles).
"""

import logging
import secrets
from django.conf import settings
from django.utils import timezone
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes

from apps.participants.models import generate_participant_token, Participant, FaceReference, EventParticipation, PhotoMatch, Consent, LivenessChallenge, audit
from apps.participants.serializers import ParticipantSerializer
from apps.participants.utils import normalize_phone, validate_phone
from apps.media.serializers import SingleFileUploadSerializer, FaceReferenceUploadSerializer, RecoverTokenSerializer
from apps.media.validators import validate_uploaded_image
from apps.events.models import Event
from apps.faces.utils import validate_selfie, extract_single_embedding, cosine_similarity, RECOVERY_THRESHOLD, verify_liveness
from apps.faces.queue import enqueue
from apps.faces.tasks import match_participant_to_event

logger = logging.getLogger(__name__)


def _check_participant_ownership(request, participant: Participant) -> bool:
    """
    Vérifie la légitimité de l'usager à modifier ou supprimer ses données personnelles.

    Mécanisme d'autorisation RGPD :
    Le participant s'authentifie grâce à son jeton secret 'access_token' généré aléatoirement
    (transmis dans l'en-tête HTTP 'X-Participant-Token', 'Authorization: Bearer <token>', ou '?token=').
    Les administrateurs système (is_staff) sont également autorisés à effectuer ces opérations.
    """
    if request.user and request.user.is_authenticated and request.user.is_staff:
        return True

    token = (
        request.headers.get("X-Participant-Token")
        or request.query_params.get("token")
    )
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()

    if not token or not participant.access_token:
        return False

    return secrets.compare_digest(token, participant.access_token)


def _check_liveness(request, front_bytes):
    """
    Contrôle de vivacité obligatoire (settings.LIVENESS_REQUIRED). Retourne une Response d'erreur, ou None si OK.
    Attend `challengeId` (défi à usage unique) et `turnFile` (image tournée dans la direction demandée).
    Le défi est consommé même en cas d'échec : chaque tentative demande un nouveau défi.
    """
    if not settings.LIVENESS_REQUIRED:
        return None
    direction = LivenessChallenge.consume(request.data.get("challengeId"))
    if direction is None:
        return Response(
            {"error": "Défi de vivacité invalide ou expiré. Demandez-en un nouveau.", "code": "liveness_challenge_invalid"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    turn_file = request.FILES.get("turnFile")
    if not turn_file:
        return Response({"error": "Image 'turnFile' manquante (visage tourné).", "code": "liveness_missing_frame"},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        validate_uploaded_image(turn_file, max_mb=10)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
    result = verify_liveness(front_bytes, turn_file.read(), direction)
    if not result["valid"]:
        return Response({"error": result["error"], "code": "liveness_failed", "direction": direction},
                        status=status.HTTP_400_BAD_REQUEST)
    return None


class LivenessChallengeView(APIView):
    """Émet un défi de vivacité à usage unique (direction aléatoire, expire en 2 minutes)."""
    permission_classes = [AllowAny]
    throttle_scope = "liveness_challenge"

    @extend_schema(
        tags=["Participants"],
        summary="Obtenir un défi de vivacité",
        request=None,
        description=(
            "À appeler avant un scan ou une récupération de jeton. Retourne `challengeId` et `direction` "
            "(`left` ou `right`). L'application demande une image de face (`file`) puis une image où la personne "
            "a tourné la tête dans cette direction (`turnFile`), toutes deux NON miroitées. "
            "Le défi est à usage unique et expire (`expiresIn` secondes)."
        ),
        responses={200: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        challenge = LivenessChallenge.issue()
        return Response({
            "challengeId": challenge.token,
            "direction": challenge.direction,
            "expiresIn": settings.LIVENESS_CHALLENGE_TTL_SECONDS,
            "instruction": "Prenez un selfie de face, puis tournez franchement la tête vers votre "
                           + ("gauche" if challenge.direction == "left" else "droite")
                           + " (côté gauche/droite de l'image non miroitée) et prenez une 2e photo.",
        })


def _truthy(value):
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def _record_consents(participant, data):
    """Enregistre les consentements acceptés (un seul actif par type) avec la version du texte."""
    version = settings.CONSENT_TEXT_VERSION
    accepted = {"biometric": True, "image": _truthy(data.get("consentImage")), "gallery": _truthy(data.get("consentGallery"))}
    for kind, ok in accepted.items():
        if not ok:
            continue
        if not Consent.objects.filter(participant=participant, kind=kind, text_version=version, withdrawn_at__isnull=True).exists():
            Consent.objects.create(participant=participant, kind=kind, text_version=version)


class ParticipantConsentsView(APIView):
    """Historique des consentements du participant (lecture avec son jeton)."""
    permission_classes = [AllowAny]

    @extend_schema(tags=["Participants"], summary="Historique de mes consentements", responses={200: OpenApiTypes.OBJECT})
    def get(self, request, pk):
        participant = get_object_or_404(Participant, pk=pk)
        if not _check_participant_ownership(request, participant):
            return Response({"error": "Accès refusé."}, status=status.HTTP_403_FORBIDDEN)
        return Response({
            "currentTextVersion": settings.CONSENT_TEXT_VERSION,
            "consents": [
                {"kind": c.kind, "textVersion": c.text_version, "grantedAt": c.granted_at, "withdrawnAt": c.withdrawn_at}
                for c in participant.consents.all()
            ],
        })


class ParticipantView(APIView):
    """
    Point d'entrée pour l'identification ou l'inscription (Upsert) des participants.
    Si le numéro existe déjà, les coordonnées sont mises à jour sans créer de doublon.
    """
    permission_classes = [AllowAny]
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    @extend_schema(
        tags=["Participants"],
        summary="Identifier ou enregistrer un participant (Login / Upsert)",
        description=(
            "Enregistre un participant ou retourne son profil s'il existe déjà grâce à son numéro WhatsApp (`phone`).\n"
            "Le numéro est automatiquement normalisé au format E.164 (+226XXXXXXXXX).\n"
            "Si aucun indicatif n'est fourni, +226 (Burkina Faso) est ajouté par défaut.\n"
            "Retourne l'ID unique requis pour les interactions suivantes."
        ),
        request=ParticipantSerializer,
        responses={
            201: ParticipantSerializer,
            200: ParticipantSerializer,
            400: OpenApiTypes.OBJECT,
        }
    )
    def post(self, request):
        first_name = (request.data.get("firstName") or "").strip()
        last_name = (request.data.get("lastName") or "").strip()
        phone_raw = (request.data.get("phone") or "").strip()

        if not phone_raw:
            return Response(
                {"error": "Le numéro de téléphone WhatsApp est obligatoire."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Normalisation automatique au format international E.164 (+226...)
        phone_result = validate_phone(phone_raw)
        if not phone_result["valid"]:
            return Response(
                {"error": phone_result["error"]},
                status=status.HTTP_400_BAD_REQUEST
            )
        phone = phone_result["phone"]

        # Création ou récupération idempotente (Upsert)
        participant, created = Participant.objects.get_or_create(
            phone=phone,
            defaults={
                "first_name": first_name,
                "last_name": last_name,
            }
        )

        # Participant déjà équipé d'une empreinte faciale : le numéro seul ne prouve pas l'identité.
        # Ni jeton, ni modification : la personne doit utiliser son jeton déjà stocké, ou /participants/recover/.
        if not created and FaceReference.objects.filter(participant=participant).exists():
            return Response(
                ParticipantSerializer(participant, context={"hide_token": True}).data,
                status=status.HTTP_200_OK,
            )

        # Si le participant existait déjà (sans empreinte), mise à jour des noms si modifiés
        if not created:
            updated = False
            if first_name and participant.first_name != first_name:
                participant.first_name = first_name
                updated = True
            if last_name and participant.last_name != last_name:
                participant.last_name = last_name
                updated = True
            if not participant.access_token:
                updated = True
            if updated:
                participant.save()

        serializer = ParticipantSerializer(participant)
        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )


class FaceReferenceView(APIView):
    """
    Ingestion du selfie biométrique de référence et gestion du consentement.
    - POST : Réception du selfie, validation qualité, extraction vectorielle 512D et destruction du fichier source.
    - DELETE : Révocation du consentement biométrique (suppression de l'empreinte faciale).
    """
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser, FormParser]
    throttle_scope = 'face_upload'

    @extend_schema(
        tags=["Participants"],
        summary="Uploader le selfie de référence",
        description=(
            "Reçoit le selfie de référence du participant (JPEG ou PNG via champ `file`).\n"
            "**Requiert** le jeton participant dans le header `X-Participant-Token` "
            "(ou `Authorization: Bearer <token>`) — même jeton que pour les opérations RGPD.\n"
            "1. Vérifie la qualité (taille >= 200x200, netteté >= 50, 1 seul visage centré).\n"
            "2. Extrait l'embedding 512 dimensions InsightFace.\n"
            "3. **Supprime immédiatement l'image brute (conformité RGPD)**.\n"
            "4. Déclenche le matching asynchrone sur l'événement (`?event={slug}`)."
        ),
        request=FaceReferenceUploadSerializer,
        parameters=[
            OpenApiParameter(
                name="X-Participant-Token",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.HEADER,
                required=True,
                description="Jeton d'accès confidentiel du participant (`access_token`)"
            ),
            OpenApiParameter(
                name="event",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Slug de l'événement (obligatoire) : le selfie n'est comparé qu'aux photos de cet événement"
            )
        ],
        responses={
            202: OpenApiTypes.OBJECT,
            400: OpenApiTypes.OBJECT,
            403: OpenApiTypes.OBJECT,
            404: OpenApiTypes.OBJECT,
            409: OpenApiTypes.OBJECT,
        }
    )
    def post(self, request, pk):
        participant = get_object_or_404(Participant, pk=pk)

        # Vérification du jeton participant (obligatoire pour POST, conformité RGPD)
        if not _check_participant_ownership(request, participant):
            return Response(
                {"error": "Accès refusé. Token RGPD ou authentification admin requis."},
                status=status.HTTP_403_FORBIDDEN
            )
        # L'événement est obligatoire : un selfie n'est jamais comparé à tous les événements de la plateforme.
        event_slug = request.query_params.get("event") or request.data.get("event")
        if not event_slug:
            return Response({"error": "Paramètre 'event' (slug de l'événement) obligatoire."}, status=status.HTTP_400_BAD_REQUEST)
        event = Event.objects.filter(slug=event_slug, status="en_ligne").select_related("organization").first()
        if not event or (event.organization and not event.organization.has_public_access):
            return Response({"error": "Événement introuvable ou indisponible."}, status=status.HTTP_404_NOT_FOUND)

        if hasattr(event, "archive") and event.archive.status == "archived":
            return Response(
                {"error": "Cet événement est archivé : la recherche par selfie n'est plus disponible."},
                status=status.HTTP_409_CONFLICT,
            )

        # Consentement biométrique explicite et distinct : aucun scan sans lui (RG-09.2).
        if not _truthy(request.data.get("consentBiometric")):
            return Response(
                {"error": "Le consentement au traitement du visage est obligatoire (consentBiometric=true).",
                 "consentTextVersion": settings.CONSENT_TEXT_VERSION},
                status=status.HTTP_400_BAD_REQUEST,
            )

        file = request.FILES.get("file")
        if not file:
            return Response({"error": "Aucun fichier image fourni (champ 'file')."}, status=status.HTTP_400_BAD_REQUEST)

        # 0. Validation défensive du fichier (taille max 10 Mo, en-têtes valides)
        try:
            validate_uploaded_image(file, max_mb=10)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        content = file.read()

        # 1. Validation qualité du selfie (visage unique, netteté, dimensions minimales)
        validation = validate_selfie(content)
        if not validation["valid"]:
            return Response({"error": validation["error"]}, status=status.HTTP_400_BAD_REQUEST)

        # 1b. Vivacité : défi à usage unique (une photo de quelqu'un d'autre ne passe pas)
        liveness_error = _check_liveness(request, content)
        if liveness_error is not None:
            return liveness_error

        # 2. Extraction du vecteur biométrique 512D par le modèle IA
        embedding = extract_single_embedding(content)
        if embedding is None:
            return Response({"error": "Impossible d'extraire un visage unique."}, status=status.HTTP_400_BAD_REQUEST)

        # 3. Sauvegarde de la projection vectorielle (Privacy-by-Design : zéro photo brute en base)
        FaceReference.objects.update_or_create(
            participant=participant,
            defaults={"embedding": embedding.tolist() if hasattr(embedding, "tolist") else list(embedding)},
        )

        # 4. Suppression immédiate de l'image brute en mémoire vive
        del content

        # 5. Transition d'état : le matching est désormais en attente
        participant.match_status = "pending"
        participant.save()

        _record_consents(participant, request.data)
        audit("scan", participant.pk, event.pk)

        # 6. Inscription à l'événement puis comparaison asynchrone via Celery
        EventParticipation.objects.update_or_create(
            participant=participant, event=event, defaults={"match_status": "pending"}
        )
        try:
            enqueue(match_participant_to_event, participant.pk, event.slug)
        except Exception as e:
            # Pas de worker/broker : on ne bloque PAS la requête web avec le calcul IA. Le statut reste
            # 'pending' et sera réconcilié par le prochain worker (voir /my-photos/).
            logger.error(f"Celery indisponible, matching différé: {e}")

        return Response({"status": "processing"}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        tags=["Participants"],
        summary="Supprimer la référence faciale (RGPD)",
        description=(
            "Supprime l'embedding facial du participant et réinitialise son statut à 'no_reference'.\n"
            "Accessible par l'admin (JWT) ou le participant lui-même via header `X-Participant-Token` "
            "(jeton confidentiel `access_token` généré aléatoirement lors de l'enregistrement)."
        ),
        responses={200: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT}
    )
    def delete(self, request, pk):
        """Supprime l'empreinte biométrique tout en conservant le profil du participant."""
        participant = get_object_or_404(Participant, pk=pk)
        if not _check_participant_ownership(request, participant):
            return Response(
                {"error": "Accès refusé. Token RGPD ou authentification admin requis."},
                status=status.HTTP_403_FORBIDDEN
            )
        FaceReference.objects.filter(participant=participant).delete()
        Consent.objects.filter(participant=participant, kind="biometric", withdrawn_at__isnull=True).update(withdrawn_at=timezone.now())
        audit("consent_withdrawn", participant.pk, detail="biometric: empreinte et correspondances supprimées")
        # Retrait du consentement biométrique : on retire aussi les correspondances et les inscriptions
        PhotoMatch.objects.filter(participant=participant).delete()
        EventParticipation.objects.filter(participant=participant).delete()
        participant.match_status = "no_reference"
        participant.save()
        return Response({"message": "Référence faciale supprimée avec succès."}, status=status.HTTP_200_OK)


class ParticipantDeleteView(APIView):
    """
    Mise en œuvre du Droit à l'oubli intégral (Article 17 du RGPD).
    Supprime définitivement le compte usager, son empreinte faciale et l'ensemble de ses correspondances.
    """
    permission_classes = [AllowAny]

    @extend_schema(
        tags=["Participants"],
        summary="Droit à l'oubli intégral (RGPD)",
        description=(
            "Supprime définitivement le participant ainsi que toutes ses données et associations.\n"
            "Accessible par l'admin (JWT) ou le participant lui-même via header `X-Participant-Token` "
            "(jeton confidentiel `access_token` généré aléatoirement lors de l'enregistrement)."
        ),
        responses={200: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT}
    )
    def delete(self, request, pk):
        participant = get_object_or_404(Participant, pk=pk)
        if not _check_participant_ownership(request, participant):
            return Response(
                {"error": "Accès refusé. Token RGPD ou authentification admin requis."},
                status=status.HTTP_403_FORBIDDEN
            )
        # La suppression en cascade efface également FaceReference et PhotoMatch
        audit("participant_deleted", participant.pk)
        participant.delete()
        return Response({"message": "Participant et données associées supprimés avec succès."}, status=status.HTTP_200_OK)


class ParticipantRecoverView(APIView):
    """
    Récupération du jeton d'accès par selfie (sans SMS ni mot de passe).

    Cas d'usage : le participant a changé de téléphone ou vidé son navigateur. Il envoie son numéro et
    un selfie ; si le visage correspond à l'empreinte enregistrée (seuil strict), un NOUVEAU jeton est émis
    et l'ancien est invalidé. Limite connue : une photo imprimée ou affichée de la personne pourrait tromper
    ce contrôle tant que la détection de vivacité n'est pas en place — à ajouter avant l'ouverture publique.
    """
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser, FormParser]
    throttle_scope = 'participant_recover'

    @extend_schema(
        tags=["Participants"],
        summary="Récupérer son jeton d'accès par selfie",
        description="Pour un participant déjà scanné : `POST /participants/` ne renvoie plus son jeton. Il envoie son numéro et un selfie ; si le visage correspond (seuil strict), un nouveau jeton est émis et l'ancien est invalidé. Limité à 5 essais par minute.",
        request=RecoverTokenSerializer,
        responses={200: ParticipantSerializer, 403: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        phone_result = validate_phone((request.data.get("phone") or "").strip())
        file = request.FILES.get("file")
        generic_error = Response({"error": "Vérification impossible."}, status=status.HTTP_403_FORBIDDEN)
        if not phone_result["valid"] or not file:
            return Response({"error": "Numéro et selfie (champ 'file') requis."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            validate_uploaded_image(file, max_mb=10)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        participant = Participant.objects.filter(phone=phone_result["phone"]).first()
        reference = FaceReference.objects.filter(participant=participant).first() if participant else None
        content = file.read()
        liveness_error = _check_liveness(request, content)
        if liveness_error is not None:
            return liveness_error
        embedding = extract_single_embedding(content)
        del content
        # Même réponse que le numéro soit inconnu ou le visage différent : pas d'énumération des numéros.
        if reference is None or embedding is None:
            return generic_error
        import numpy as np
        score = cosine_similarity(np.array(reference.embedding, dtype=np.float32), embedding)
        if score < RECOVERY_THRESHOLD:
            logger.warning("Récupération refusée pour participant=%s score=%.2f", participant.pk, score)
            return generic_error

        audit("token_recovered", participant.pk, detail=f"score={score:.2f}")
        participant.access_token = generate_participant_token()
        participant.save(update_fields=["access_token"])
        return Response(ParticipantSerializer(participant).data, status=status.HTTP_200_OK)
