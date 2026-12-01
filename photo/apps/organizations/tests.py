"""Tests SaaS : abonnement par jours, quotas, étanchéité entre organisations, accès participant."""
import tempfile
from datetime import timedelta
from unittest.mock import patch

import numpy as np
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.events.models import Event
from apps.faces.tasks import index_event_photos, match_participant_to_event
from apps.media.models import FaceIndex, Photo
from apps.organizations.models import Organization
from apps.organizations.permissions import get_user_organization
from apps.faces import archive as arch
from apps.faces.tasks import archive_and_review_task
from apps.media.models import EventArchive
from apps.participants.models import LivenessChallenge, AuditLog, Consent, EventParticipation, FaceReference, Participant, PhotoMatch

User = get_user_model()


def make_event(slug, org, status="en_ligne"):
    return Event.objects.create(
        slug=slug, name=slug, tagline="t", description="d", city="Ouaga", date="2026-07-18",
        status=status, organizer_name="o", organization=org,
    )


def unit_vec(*head):
    v = np.zeros(512, dtype=np.float32)
    v[: len(head)] = head
    return (v / np.linalg.norm(v)).tolist()


class SubscriptionTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("own", "own@x.bf", "pw12345678")
        self.org = Organization.objects.create(name="Studio A", owner=self.owner)

    def test_unlimited_by_default_for_legacy_accounts(self):
        self.assertTrue(self.org.has_access)
        self.assertIsNone(self.org.days_remaining)

    def test_activate_days_and_expiry(self):
        self.org.activate_days(10)
        self.assertEqual(self.org.days_remaining, 10)
        self.assertEqual(get_user_organization(self.owner), self.org)
        # prolongation : les jours s'ajoutent
        self.org.activate_days(5)
        self.assertEqual(self.org.days_remaining, 15)
        # expiration : perte de l'accès de gestion
        self.org.subscription_ends_at = timezone.now() - timedelta(days=1)
        self.org.save()
        self.assertFalse(self.org.has_access)
        self.assertIsNone(get_user_organization(self.owner))
        # réactivation depuis maintenant, pas depuis l'ancienne date
        self.org.activate_days(7)
        self.assertEqual(self.org.days_remaining, 7)

    def test_public_grace_period(self):
        self.org.subscription_ends_at = timezone.now() - timedelta(days=5)
        self.org.save()
        self.assertFalse(self.org.has_access)
        self.assertTrue(self.org.has_public_access)  # grâce de 30 jours
        self.org.subscription_ends_at = timezone.now() - timedelta(days=40)
        self.org.save()
        self.assertFalse(self.org.has_public_access)

    def test_expired_org_cannot_create_events_but_expired_gallery_hidden_after_grace(self):
        client = APIClient()
        client.force_authenticate(self.owner)
        self.org.subscription_ends_at = timezone.now() - timedelta(days=1)
        self.org.save()
        res = client.post("/admin/events/", {"name": "x"}, format="json")
        self.assertEqual(res.status_code, 403)

        make_event("ev-a", self.org)
        self.assertEqual(len(APIClient().get("/events/").json()), 1)
        self.org.subscription_ends_at = timezone.now() - timedelta(days=60)
        self.org.save()
        self.assertEqual(len(APIClient().get("/events/").json()), 0)
        self.assertEqual(APIClient().get("/events/ev-a/").status_code, 404)

    def test_platform_admin_can_extend_and_suspend(self):
        admin = User.objects.create_superuser("root", "root@x.bf", "pw12345678")
        client = APIClient()
        client.force_authenticate(admin)
        res = client.post(f"/admin/organizations/{self.org.id}/subscription/", {"addDays": 30, "maxEvents": 2}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["daysRemaining"], 30)
        self.assertEqual(res.json()["maxEvents"], 2)
        res = client.post(f"/admin/organizations/{self.org.id}/subscription/", {"isActive": False}, format="json")
        self.assertFalse(res.json()["hasAccess"])
        # un client ne peut pas utiliser ces endpoints
        client.force_authenticate(self.owner)
        self.assertEqual(client.get("/admin/organizations/").status_code, 403)

    def test_event_quota(self):
        self.org.max_events = 1
        self.org.save()
        make_event("ev-1", self.org)
        client = APIClient()
        client.force_authenticate(self.owner)
        res = client.post("/admin/events/", {"name": "Deuxième"}, format="json")
        self.assertEqual(res.status_code, 402)


class TenantIsolationTests(TestCase):
    def setUp(self):
        o1 = User.objects.create_user("o1", "o1@x.bf", "pw12345678")
        o2 = User.objects.create_user("o2", "o2@x.bf", "pw12345678")
        self.org_a = Organization.objects.create(name="Org A", owner=o1)
        self.org_b = Organization.objects.create(name="Org B", owner=o2)
        self.ev_a = make_event("ev-a", self.org_a)
        self.ev_b = make_event("ev-b", self.org_b)
        self.face = unit_vec(1, 0.1)
        self.photo_a = Photo.objects.create(event=self.ev_a, file="photos/a.jpg", is_public=True)
        self.photo_a_private = Photo.objects.create(event=self.ev_a, file="photos/a2.jpg", is_public=False)
        self.photo_b = Photo.objects.create(event=self.ev_b, file="photos/b.jpg", is_public=True)
        for ph in (self.photo_a, self.photo_a_private, self.photo_b):
            FaceIndex.objects.create(photo=ph, embedding=self.face)
        self.person = Participant.objects.create(first_name="P", last_name="Q", phone="+22670000001")
        FaceReference.objects.create(participant=self.person, embedding=self.face)

    def test_matching_never_crosses_events_or_orgs(self):
        EventParticipation.objects.create(participant=self.person, event=self.ev_a)
        match_participant_to_event(self.person.pk, "ev-b")  # non inscrit à ev-b
        self.assertFalse(PhotoMatch.objects.filter(photo=self.photo_b).exists())
        match_participant_to_event(self.person.pk, "ev-a")
        self.assertTrue(PhotoMatch.objects.filter(photo=self.photo_a).exists())
        self.assertFalse(PhotoMatch.objects.filter(photo=self.photo_b).exists())

    def test_new_upload_only_rematches_participants_of_that_event(self):
        EventParticipation.objects.create(participant=self.person, event=self.ev_a)
        with patch("apps.faces.tasks.match_participant_to_event.delay") as delayed:
            index_event_photos("ev-b", [])  # ev-b n'a aucun inscrit : le participant de ev-a n'est pas recalculé
            delayed.assert_not_called()
            index_event_photos("ev-a", [])
            delayed.assert_called_once_with(self.person.pk, "ev-a")

    def test_stale_matches_are_removed(self):
        EventParticipation.objects.create(participant=self.person, event=self.ev_a)
        match_participant_to_event(self.person.pk, "ev-a")
        self.assertEqual(PhotoMatch.objects.filter(participant=self.person).count(), 2)
        FaceIndex.objects.filter(photo=self.photo_a_private).update(embedding=unit_vec(0, 0, 1))
        match_participant_to_event(self.person.pk, "ev-a")
        self.assertEqual(PhotoMatch.objects.filter(participant=self.person).count(), 1)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_my_photos_public_only_and_authenticated_download(self):
        EventParticipation.objects.create(participant=self.person, event=self.ev_a, match_status="ready")
        match_participant_to_event(self.person.pk, "ev-a")
        self.photo_a.file.save("x.jpg", ContentFile(b"jpegdata"), save=True)
        client = APIClient()
        res = client.get("/events/ev-a/my-photos/", HTTP_X_PARTICIPANT_TOKEN=self.person.access_token).json()
        self.assertEqual(res["status"], "ready")
        self.assertEqual([p["id"] for p in res["photos"]], [str(self.photo_a.id)])  # la photo privée est exclue
        self.assertIn("/download/", res["photos"][0]["downloadUrl"])
        # téléchargement : jeton obligatoire
        url = f"/events/ev-a/my-photos/{self.photo_a.id}/download/"
        self.assertEqual(client.get(url).status_code, 403)
        ok = client.get(url, HTTP_X_PARTICIPANT_TOKEN=self.person.access_token)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(b"".join(ok.streaming_content), b"jpegdata")
        # photo privée ou d'un autre événement : introuvable
        self.assertEqual(
            client.get(f"/events/ev-a/my-photos/{self.photo_a_private.id}/download/", HTTP_X_PARTICIPANT_TOKEN=self.person.access_token).status_code, 404)
        self.assertEqual(
            client.get(f"/events/ev-b/my-photos/{self.photo_b.id}/download/", HTTP_X_PARTICIPANT_TOKEN=self.person.access_token).status_code, 404)

    def test_phone_alone_does_not_reveal_token_of_enrolled_participant(self):
        res = APIClient().post("/participants/", {"firstName": "x", "lastName": "y", "phone": "+22670000001"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json()["accessToken"])
        self.assertTrue(res.json()["requiresRecovery"])
        # un nouveau participant reçoit bien son jeton
        res = APIClient().post("/participants/", {"firstName": "n", "lastName": "m", "phone": "+22670000002"}, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertTrue(res.json()["accessToken"])

    def test_scan_requires_an_event(self):
        res = APIClient().post(
            f"/participants/{self.person.id}/face-reference/", {}, format="multipart",
            HTTP_X_PARTICIPANT_TOKEN=self.person.access_token)
        self.assertEqual(res.status_code, 400)
        res = APIClient().post(
            f"/participants/{self.person.id}/face-reference/?event=inconnu", {}, format="multipart",
            HTTP_X_PARTICIPANT_TOKEN=self.person.access_token)
        self.assertEqual(res.status_code, 404)

    def test_uploaded_file_paths_are_unguessable_and_tenant_scoped(self):
        ph = Photo(event=self.ev_a)
        from apps.media.models import photo_upload_path
        path = photo_upload_path(ph, "Mariage Jean.JPG")
        self.assertTrue(path.startswith(f"photos/org-{self.org_a.id}/event-{self.ev_a.id}/"))
        self.assertNotIn("Mariage", path)


from cryptography.fernet import Fernet

TEST_KEY = Fernet.generate_key().decode()


@override_settings(ARCHIVE_ENCRYPTION_KEY=TEST_KEY)
class ConsentAndPurgeTests(TestCase):
    def setUp(self):
        owner = User.objects.create_user("o", "o@x.bf", "pw12345678")
        self.org = Organization.objects.create(name="Org", owner=owner)
        self.event = make_event("ev", self.org)
        self.person = Participant.objects.create(first_name="P", last_name="Q", phone="+22670000009")
        self.token = {"HTTP_X_PARTICIPANT_TOKEN": self.person.access_token}

    def test_scan_refused_without_biometric_consent(self):
        res = APIClient().post(
            f"/participants/{self.person.id}/face-reference/?event=ev", {}, format="multipart", **self.token)
        self.assertEqual(res.status_code, 400)
        self.assertIn("consentement", res.json()["error"].lower())
        self.assertEqual(Consent.objects.count(), 0)

    def test_consent_history_and_withdrawal_erases_everything(self):
        FaceReference.objects.create(participant=self.person, embedding=unit_vec(1))
        EventParticipation.objects.create(participant=self.person, event=self.event)
        Consent.objects.create(participant=self.person, kind="biometric", text_version="v1")
        client = APIClient()
        hist = client.get(f"/participants/{self.person.id}/consents/", **self.token).json()
        self.assertEqual(hist["consents"][0]["kind"], "biometric")
        self.assertEqual(client.get(f"/participants/{self.person.id}/consents/").status_code, 403)

        res = client.delete(f"/participants/{self.person.id}/face-reference/", **self.token)
        self.assertEqual(res.status_code, 200)
        self.assertFalse(FaceReference.objects.exists())
        self.assertFalse(EventParticipation.objects.exists())
        self.assertIsNotNone(Consent.objects.get().withdrawn_at)  # la ligne reste : historique non modifiable
        self.assertTrue(AuditLog.objects.filter(action="consent_withdrawn").exists())

    def _old_event_with_faces(self):
        old = make_event("old", self.org)
        Event.objects.filter(pk=old.pk).update(date=timezone.localdate() - timedelta(days=31))
        old.refresh_from_db()
        photo = Photo.objects.create(event=old, file="photos/o.jpg")
        FaceIndex.objects.create(photo=photo, embedding=unit_vec(1, 0.5), bbox=[1, 2, 3, 4])
        FaceIndex.objects.create(photo=photo, embedding=unit_vec(0, 1), bbox=None)
        return old, photo

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_scheduled_task_archives_instead_of_deleting_and_restore_is_lossless(self):
        old, photo = self._old_event_with_faces()
        recent = make_event("recent", self.org)
        Event.objects.filter(pk=recent.pk).update(date=timezone.localdate() - timedelta(days=5))
        p_recent = Photo.objects.create(event=recent, file="photos/r.jpg")
        FaceIndex.objects.create(photo=p_recent, embedding=unit_vec(1))
        EventParticipation.objects.create(participant=self.person, event=old)
        PhotoMatch.objects.create(participant=self.person, photo=photo)

        result = archive_and_review_task()
        self.assertEqual(result["archived"], 1)
        archive = EventArchive.objects.get(event=old)
        self.assertEqual(archive.status, "archived")
        self.assertEqual(archive.face_count, 2)
        self.assertTrue(archive.file)
        self.assertFalse(FaceIndex.objects.filter(photo=photo).exists())   # retirées de la base active...
        self.assertTrue(PhotoMatch.objects.filter(photo=photo).exists())   # ...mais les correspondances restent (téléchargements)
        self.assertTrue(FaceIndex.objects.filter(photo=p_recent).exists())  # événement récent intact
        self.assertFalse(EventArchive.objects.filter(event=recent).exists())
        self.assertGreater(archive.review_at, timezone.now() + timedelta(days=140))

        # le fichier stocké est chiffré : l'empreinte n'y apparaît pas en clair
        with archive.file.open("rb") as f:
            self.assertNotIn(b"PK\x03\x04", f.read(4))
        # le matching ne doit pas effacer les correspondances d'un événement archivé
        EventParticipation.objects.filter(event=old).update(match_status="pending")
        FaceReference.objects.create(participant=self.person, embedding=unit_vec(1))
        match_participant_to_event(self.person.pk, "old")
        self.assertTrue(PhotoMatch.objects.filter(photo=photo).exists())

        # restauration sans perte
        self.assertEqual(arch.restore_event(archive), 2)
        restored = list(FaceIndex.objects.filter(photo=photo).order_by("id"))
        np.testing.assert_allclose(restored[0].embedding, unit_vec(1, 0.5), atol=1e-6)
        self.assertEqual(restored[0].bbox, [1.0, 2.0, 3.0, 4.0])
        self.assertIsNone(restored[1].bbox)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_corrupted_archive_is_detected_and_nothing_lost_before_check(self):
        old, photo = self._old_event_with_faces()
        archive = arch.archive_event(old)
        with archive.file.open("wb") as f:
            f.write(b"corrompu")
        with self.assertRaises(arch.ArchiveError):
            arch.restore_event(archive)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_deletion_rules(self):
        old, photo = self._old_event_with_faces()
        EventParticipation.objects.create(participant=self.person, event=old)
        PhotoMatch.objects.create(participant=self.person, photo=photo)
        archive = arch.archive_event(old)

        # 1. avant 5 mois : refusé
        with self.assertRaises(arch.ArchiveBlocked):
            arch.delete_archive(archive)
        EventArchive.objects.filter(pk=archive.pk).update(review_at=timezone.now() - timedelta(days=1))
        archive.refresh_from_db()
        self.assertEqual(arch.flag_reviews_due(), 1)
        self.assertEqual(arch.flag_reviews_due(), 0)  # signalé une seule fois

        # 2. abonnement actif : refusé
        self.org.activate_days(30)
        with self.assertRaises(arch.ArchiveBlocked):
            arch.delete_archive(archive)
        # 3. abonnement expiré mais conservation payée : refusé
        Organization.objects.filter(pk=self.org.pk).update(subscription_ends_at=timezone.now() - timedelta(days=1))
        archive.event.refresh_from_db()
        arch.extend_paid_retention(archive, 90)
        with self.assertRaises(arch.ArchiveBlocked):
            arch.delete_archive(archive)
        # 4. hold manuel : refusé
        EventArchive.objects.filter(pk=archive.pk).update(paid_until=None)
        archive.refresh_from_db()
        arch.set_hold(archive, True)
        with self.assertRaises(arch.ArchiveBlocked):
            arch.delete_archive(archive)
        # 5. plus rien ne bloque : suppression effective
        arch.set_hold(archive, False)
        archive.event.refresh_from_db()
        self.assertIsNone(archive.delete_block_reason())
        arch.delete_archive(archive)
        archive.refresh_from_db()
        self.assertEqual(archive.status, "deleted")
        self.assertFalse(archive.file)
        self.assertFalse(PhotoMatch.objects.filter(photo=photo).exists())
        self.assertFalse(EventParticipation.objects.filter(event=old).exists())

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_platform_admin_api_and_no_scan_on_archived_event(self):
        old, photo = self._old_event_with_faces()
        Event.objects.filter(pk=old.pk).update(status="en_ligne")
        archive = arch.archive_event(old)
        admin = User.objects.create_superuser("root2", "root2@x.bf", "pw12345678")
        client = APIClient()
        client.force_authenticate(admin)
        listing = client.get("/admin/archives/").json()
        self.assertEqual(listing[0]["event"], "old")
        self.assertIn("Délai de revue", listing[0]["deleteBlockedReason"])
        res = client.post(f"/admin/archives/{archive.id}/", {"action": "delete"}, format="json")
        self.assertEqual(res.status_code, 409)
        res = client.post(f"/admin/archives/{archive.id}/", {"action": "extend", "days": 90}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertIsNotNone(res.json()["paidUntil"])
        self.assertEqual(client.get(f"/admin/archives/{archive.id}/export/").status_code, 200)
        # un client ne peut pas décider
        client.force_authenticate(self.org.owner)
        self.assertEqual(client.post(f"/admin/archives/{archive.id}/", {"action": "delete"}, format="json").status_code, 403)
        # scan refusé sur événement archivé
        res = APIClient().post(
            f"/participants/{self.person.id}/face-reference/?event=old", {"consentBiometric": "true"},
            format="multipart", **self.token)
        self.assertEqual(res.status_code, 409)

    @override_settings(ARCHIVE_ENCRYPTION_KEY="")
    def test_archiving_refused_without_encryption_key_and_nothing_deleted(self):
        old, photo = self._old_event_with_faces()
        with self.assertRaises(arch.ArchiveError):
            arch.archive_event(old)
        self.assertEqual(FaceIndex.objects.filter(photo=photo).count(), 2)
        self.assertFalse(EventArchive.objects.exists())

    def test_wrong_key_cannot_decrypt(self):
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            old, photo = self._old_event_with_faces()
            archive = arch.archive_event(old)
            with override_settings(ARCHIVE_ENCRYPTION_KEY=Fernet.generate_key().decode()):
                with self.assertRaises(arch.ArchiveError):
                    arch.restore_event(archive)


class LivenessTests(TestCase):
    """La vivacité repose sur un défi à usage unique + un changement d'orientation du visage."""
    def setUp(self):
        from apps.faces import utils
        self.utils = utils
        owner = User.objects.create_user("lo", "lo@x.bf", "pw12345678")
        self.org = Organization.objects.create(name="Org L", owner=owner)
        self.event = make_event("ev-l", self.org)
        self.person = Participant.objects.create(first_name="L", last_name="V", phone="+22670000077")
        self.token = {"HTTP_X_PARTICIPANT_TOKEN": self.person.access_token}

    def _frames(self, front_yaw, turn_yaw, same=True):
        emb = np.array(unit_vec(1, 0.2), dtype=np.float32)
        other = np.array(unit_vec(0, 0, 1), dtype=np.float32)
        frames = {b"front": {"embedding": emb, "yaw": front_yaw},
                  b"turned": {"embedding": emb if same else other, "yaw": turn_yaw}}
        return patch.object(self.utils, "_analyze_frame", side_effect=lambda b: frames.get(b))

    def test_yaw_ratio_from_keypoints(self):
        frontal = [(30, 40), (70, 40), (50, 55), (35, 70), (65, 70)]
        turned_left = [(30, 40), (70, 40), (38, 55), (35, 70), (65, 70)]
        self.assertAlmostEqual(self.utils.yaw_ratio(frontal), 0.0)
        self.assertLess(self.utils.yaw_ratio(turned_left), -0.25)

    def test_real_turn_passes_in_requested_direction_only(self):
        with self._frames(0.02, -0.40):
            self.assertTrue(self.utils.verify_liveness(b"front", b"turned", "left")["valid"])
            self.assertFalse(self.utils.verify_liveness(b"front", b"turned", "right")["valid"])  # mauvaise direction

    def test_flat_photo_fails(self):
        with self._frames(0.02, 0.05):  # une photo ne change quasiment pas d'orientation
            self.assertFalse(self.utils.verify_liveness(b"front", b"turned", "left")["valid"])
        with self._frames(0.02, 0.05):
            self.assertFalse(self.utils.verify_liveness(b"front", b"front", "left")["valid"])  # images identiques

    def test_non_frontal_first_frame_and_different_person_fail(self):
        with self._frames(0.35, -0.40):
            self.assertFalse(self.utils.verify_liveness(b"front", b"turned", "left")["valid"])
        with self._frames(0.02, -0.40, same=False):
            self.assertFalse(self.utils.verify_liveness(b"front", b"turned", "left")["valid"])

    def test_challenge_is_single_use_and_expires(self):
        res = APIClient().post("/participants/liveness/challenge/")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn(data["direction"], ("left", "right"))
        self.assertEqual(LivenessChallenge.consume(data["challengeId"]), data["direction"])
        self.assertIsNone(LivenessChallenge.consume(data["challengeId"]))  # déjà utilisé
        expired = LivenessChallenge.issue()
        LivenessChallenge.objects.filter(pk=expired.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNone(LivenessChallenge.consume(expired.token))
        self.assertIsNone(LivenessChallenge.consume("inconnu"))

    def _post_scan(self, challenge="x", with_turn=True, url=None):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image
        import io
        def img(color):
            buf = io.BytesIO(); Image.new("RGB", (300, 300), color).save(buf, "JPEG"); return buf.getvalue()
        data = {"file": SimpleUploadedFile("a.jpg", img("red"), content_type="image/jpeg"),
                "consentBiometric": "true", "challengeId": challenge}
        if with_turn:
            data["turnFile"] = SimpleUploadedFile("b.jpg", img("blue"), content_type="image/jpeg")
        return APIClient().post(url or f"/participants/{self.person.id}/face-reference/?event=ev-l", data, format="multipart", **self.token)

    def test_scan_refuses_without_valid_challenge_or_turn_frame_or_when_liveness_fails(self):
        base = {"apps.participants.views.validate_selfie": {"valid": True, "error": None}}
        with patch("apps.participants.views.validate_selfie", return_value={"valid": True, "error": None}):
            res = self._post_scan(challenge="inexistant")
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.json()["code"], "liveness_challenge_invalid")

            ch = LivenessChallenge.issue()
            res = self._post_scan(challenge=ch.token, with_turn=False)
            self.assertEqual(res.json()["code"], "liveness_missing_frame")

            ch = LivenessChallenge.issue()
            with patch("apps.participants.views.verify_liveness", return_value={"valid": False, "error": "non"}):
                res = self._post_scan(challenge=ch.token)
            self.assertEqual(res.json()["code"], "liveness_failed")
            self.assertFalse(FaceReference.objects.exists())
            # le défi est consommé même en cas d'échec : pas de nouvel essai avec le même défi
            self.assertEqual(self._post_scan(challenge=ch.token).json()["code"], "liveness_challenge_invalid")

    def test_scan_succeeds_with_valid_liveness(self):
        ch = LivenessChallenge.issue()
        with patch("apps.participants.views.validate_selfie", return_value={"valid": True, "error": None}), \
             patch("apps.participants.views.verify_liveness", return_value={"valid": True, "error": None}) as live, \
             patch("apps.participants.views.extract_single_embedding", return_value=np.array(unit_vec(1), dtype=np.float32)), \
             patch("apps.participants.views.match_participant_to_event.delay"):
            res = self._post_scan(challenge=ch.token)
        self.assertEqual(res.status_code, 202)
        self.assertEqual(live.call_args.args[2], ch.direction)  # la direction vient du serveur, pas du client
        self.assertTrue(FaceReference.objects.filter(participant=self.person).exists())

    def test_token_recovery_requires_liveness(self):
        FaceReference.objects.create(participant=self.person, embedding=unit_vec(1))
        old_token = self.person.access_token
        # sans défi valide : refusé AVANT toute comparaison faciale
        res = self._post_scan(challenge="faux", url="/participants/recover/")
        self.assertEqual(res.status_code, 400)
        data = {"phone": "+22670000077"}
        from django.core.files.uploadedfile import SimpleUploadedFile
        import io
        from PIL import Image
        buf = io.BytesIO(); Image.new("RGB", (300, 300), "red").save(buf, "JPEG")
        ch = LivenessChallenge.issue()
        payload = {"phone": "+22670000077", "challengeId": ch.token,
                   "file": SimpleUploadedFile("a.jpg", buf.getvalue(), content_type="image/jpeg"),
                   "turnFile": SimpleUploadedFile("b.jpg", buf.getvalue() + b"x", content_type="image/jpeg")}
        with patch("apps.participants.views.verify_liveness", return_value={"valid": True, "error": None}), \
             patch("apps.participants.views.extract_single_embedding", return_value=np.array(unit_vec(1), dtype=np.float32)):
            res = APIClient().post("/participants/recover/", payload, format="multipart")
        self.assertEqual(res.status_code, 200)
        self.person.refresh_from_db()
        self.assertNotEqual(self.person.access_token, old_token)
        self.assertEqual(res.json()["accessToken"], self.person.access_token)


class VideoTests(TestCase):
    def test_video_path_is_tenant_scoped_and_validated(self):
        from django.core.exceptions import ValidationError
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.media.models import Video, video_upload_path, validate_video_file
        owner = User.objects.create_user("vo", "vo@x.bf", "pw12345678")
        org = Organization.objects.create(name="Org V", owner=owner)
        event = make_event("ev-v", org)
        path = video_upload_path(Video(event=event), "Mon Film.MP4")
        self.assertTrue(path.startswith(f"videos/org-{org.id}/event-{event.pk}/"))
        self.assertNotIn("Film", path)
        validate_video_file(SimpleUploadedFile("a.mp4", b"x"))
        with self.assertRaises(ValidationError):
            validate_video_file(SimpleUploadedFile("a.exe", b"x"))
        with override_settings(VIDEO_MAX_MB=0):
            with self.assertRaises(ValidationError):
                validate_video_file(SimpleUploadedFile("a.webm", b"x"))


class DatabaseJobQueueTests(TestCase):
    """File de tâches en base (TASK_BACKEND=db) : alternative à Celery pour PythonAnywhere."""
    def test_enqueue_dedupes_and_worker_runs_jobs(self):
        from apps.faces import queue
        from apps.faces.models import BackgroundJob
        from apps.faces.tasks import match_participant_to_event
        calls = []
        with override_settings(TASK_BACKEND="db"):
            queue.enqueue(match_participant_to_event, 1, "ev")
            queue.enqueue(match_participant_to_event, 1, "ev")  # doublon ignoré
            self.assertEqual(BackgroundJob.objects.count(), 1)
            registry = {"match_participant_to_event": lambda *args: calls.append(args)}
            with patch.object(queue, "_registry", return_value=registry):
                job = queue.run_next_job()
                self.assertEqual(job.status, "done")
                self.assertEqual(calls, [(1, "ev")])
                self.assertIsNone(queue.run_next_job())

    def test_failure_is_retried_then_marked_failed(self):
        from apps.faces import queue
        from apps.faces.models import BackgroundJob
        job = BackgroundJob.objects.create(task="boom", args=[], run_after=timezone.now())
        def boom(*a):
            raise RuntimeError("panne")
        with patch.object(queue, "_registry", return_value={"boom": boom}):
            queue.run_next_job()
            job.refresh_from_db()
            self.assertEqual((job.status, job.attempts), ("pending", 1))
            self.assertGreater(job.run_after, timezone.now())  # reporté (backoff)
            for _ in range(2):
                BackgroundJob.objects.filter(pk=job.pk).update(run_after=timezone.now())
                queue.run_next_job()
        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertIn("panne", job.last_error)

    def test_stale_running_jobs_are_recovered(self):
        from apps.faces import queue
        from apps.faces.models import BackgroundJob
        job = BackgroundJob.objects.create(
            task="x", run_after=timezone.now(), status="running", started_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(queue.recover_stale_jobs(), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, "pending")

    def test_upload_path_uses_db_queue_without_redis(self):
        from apps.faces.models import BackgroundJob
        owner = User.objects.create_user("q", "q@x.bf", "pw12345678")
        org = Organization.objects.create(name="Org Q", owner=owner)
        person = Participant.objects.create(first_name="a", last_name="b", phone="+22670000055")
        event = make_event("ev-q", org)
        EventParticipation.objects.create(participant=person, event=event)
        FaceReference.objects.create(participant=person, embedding=unit_vec(1))
        from apps.faces.tasks import index_event_photos
        with override_settings(TASK_BACKEND="db"):
            index_event_photos("ev-q", [])
        job = BackgroundJob.objects.get()
        self.assertEqual((job.task, job.args), ("match_participant_to_event", [person.pk, "ev-q"]))


class DevToolingTests(TestCase):
    def test_seed_data_refuses_outside_debug(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        with override_settings(DEBUG=False):
            with self.assertRaises(CommandError):
                call_command("seed_data")
        self.assertFalse(User.objects.exists())

    def test_seed_data_uses_env_password_in_debug(self):
        from django.core.management import call_command
        import io, os
        with override_settings(DEBUG=True), patch.dict(os.environ, {"SEED_ADMIN_PASSWORD": "pw-test-123"}):
            call_command("seed_data", stdout=io.StringIO())
        admin = User.objects.get(email="admin@example.com")
        self.assertTrue(admin.check_password("pw-test-123"))
        self.assertTrue(admin.is_superuser)

    def test_eager_backend_runs_task_immediately(self):
        from apps.faces import queue
        calls = []
        def fake_task(*args):
            calls.append(args)
        with override_settings(TASK_BACKEND="eager"):
            queue.enqueue(fake_task, 1, "ev")
        self.assertEqual(calls, [(1, "ev")])
