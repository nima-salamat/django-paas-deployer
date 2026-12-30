from __future__ import annotations

from tempfile import TemporaryDirectory

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIRequestFactory, force_authenticate

from core.apis import ProtectedMediaView
from messenger.api.media import AttachmentDownloadAPIView as MessengerAttachmentDownloadAPIView
from messenger.models import Conversation, ConversationParticipant, MessageAttachment, ProfilePhotoPrivacy
from tickets.api.user_tickets import AttachmentDownloadAPIView as TicketAttachmentDownloadAPIView
from tickets.models import Department, Ticket, TicketAttachment
from users.models import Profile, User


PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010804000000"
    "b51c0c020000000b4944415478da6364f80f00010501012718e3660000"
    "000049454e44ae426082"
)


class ProtectedMediaAuthorizationTests(TestCase):
    def setUp(self):
        self.media_dir = TemporaryDirectory()
        self.addCleanup(self.media_dir.cleanup)
        settings_override = override_settings(MEDIA_ROOT=self.media_dir.name)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.factory = APIRequestFactory()
        self.owner = User.objects.create_user(username="media-owner", email="media-owner@example.test", password="password123")
        self.other = User.objects.create_user(username="media-other", email="media-other@example.test", password="password123")

    def request_media(self, user, stored_path):
        prefix, relative_path = stored_path.split("/", 1)
        prefix += "/"
        request = self.factory.get(f"/media/{stored_path}")
        force_authenticate(request, user=user)
        return ProtectedMediaView.as_view()(request, path=relative_path, media_prefix=prefix)

    def test_invalid_authorization_header_falls_back_to_valid_query_token(self):
        from auth_users.services import issue_tokens_for_user

        profile = Profile.objects.create(
            user=self.owner,
            image=SimpleUploadedFile("query-token-avatar.png", PNG_BYTES),
        )
        tokens = issue_tokens_for_user(self.owner)
        request = self.factory.get(
            f"/media/{profile.image.name}?token={tokens['access']}",
            HTTP_AUTHORIZATION="Bearer expired-or-malformed-token",
        )
        response = ProtectedMediaView.as_view()(
            request,
            path=profile.image.name.split("/", 1)[1],
            media_prefix="images/",
        )
        self.assertEqual(response.status_code, 200)

    def test_profile_photo_respects_profile_privacy(self):
        ProfilePhotoPrivacy.objects.create(user=self.owner, scope=ProfilePhotoPrivacy.Scope.NOBODY)
        profile = Profile.objects.create(
            user=self.owner,
            image=SimpleUploadedFile("private-avatar.png", PNG_BYTES),
        )
        self.assertEqual(self.request_media(self.other, profile.image.name).status_code, 404)
        owner_response = self.request_media(self.owner, profile.image.name)
        self.assertEqual(owner_response.status_code, 200)
        self.assertEqual(owner_response["Cache-Control"], "private, no-store")

    def test_ticket_media_uses_canonical_object_authorized_download(self):
        department = Department.objects.create(name="Media authorization")
        ticket = Ticket.objects.create(user=self.owner, department=department, subject="Private attachment")
        attachment = TicketAttachment.objects.create(
            ticket=ticket,
            uploaded_by=self.owner,
            file=SimpleUploadedFile("evidence.txt", b"private-ticket-file"),
            original_filename="evidence.txt",
        )
        denied = self.request_media(self.other, attachment.file.name)
        allowed = self.request_media(self.owner, attachment.file.name)
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(allowed.status_code, 302)
        self.assertEqual(allowed["Location"], reverse("ticket-attachment-download", kwargs={"pk": attachment.pk}))
        self.assertEqual(allowed["Cache-Control"], "no-store")

    def test_messenger_media_requires_membership_and_redirects_to_canonical_download(self):
        conversation = Conversation.objects.create(
            type=Conversation.Type.GROUP,
            title="Private media group",
            created_by=self.owner,
        )
        ConversationParticipant.objects.create(
            conversation=conversation,
            user=self.owner,
            role=ConversationParticipant.Role.OWNER,
        )
        attachment = MessageAttachment.objects.create(
            conversation=conversation,
            uploaded_by=self.owner,
            file=SimpleUploadedFile("private.txt", b"private-message-file"),
            original_filename="private.txt",
        )
        denied = self.request_media(self.other, attachment.file.name)
        allowed = self.request_media(self.owner, attachment.file.name)
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(allowed.status_code, 302)
        self.assertEqual(allowed["Location"], reverse("messenger-attachment-download", kwargs={"pk": attachment.pk}))

    def test_canonical_ticket_and_messenger_downloads_are_not_cacheable(self):
        from auth_users.services import issue_tokens_for_user

        tokens = issue_tokens_for_user(self.owner)
        department = Department.objects.create(name="No-store attachments")
        ticket = Ticket.objects.create(
            user=self.owner,
            department=department,
            subject="No-store ticket attachment",
        )
        ticket_attachment = TicketAttachment.objects.create(
            ticket=ticket,
            uploaded_by=self.owner,
            file=SimpleUploadedFile("private-ticket.txt", b"ticket-content"),
            original_filename="private-ticket.txt",
        )
        ticket_request = self.factory.get(
            f"/tickets/{ticket_attachment.pk}/download/?token={tokens['access']}"
        )
        ticket_response = TicketAttachmentDownloadAPIView.as_view()(
            ticket_request,
            pk=ticket_attachment.pk,
        )
        self.assertEqual(ticket_response.status_code, 200)
        self.assertEqual(ticket_response["Cache-Control"], "private, no-store")

        conversation = Conversation.objects.create(
            type=Conversation.Type.GROUP,
            title="No-store attachment group",
            created_by=self.owner,
        )
        ConversationParticipant.objects.create(
            conversation=conversation,
            user=self.owner,
            role=ConversationParticipant.Role.OWNER,
        )
        message_attachment = MessageAttachment.objects.create(
            conversation=conversation,
            uploaded_by=self.owner,
            file=SimpleUploadedFile("private-message.txt", b"message-content"),
            original_filename="private-message.txt",
        )
        messenger_request = self.factory.get(
            f"/api/messenger/attachments/{message_attachment.pk}/?token={tokens['access']}"
        )
        messenger_response = MessengerAttachmentDownloadAPIView.as_view()(
            messenger_request,
            pk=message_attachment.pk,
        )
        self.assertEqual(messenger_response.status_code, 200)
        self.assertEqual(messenger_response["Cache-Control"], "private, no-store")

    def test_group_avatar_is_visible_only_to_members_or_public_group_viewers(self):
        conversation = Conversation.objects.create(
            type=Conversation.Type.GROUP,
            title="Private avatar group",
            created_by=self.owner,
            avatar=SimpleUploadedFile("group-avatar.png", b"group-avatar"),
        )
        self.assertEqual(self.request_media(self.other, conversation.avatar.name).status_code, 404)
        ConversationParticipant.objects.create(
            conversation=conversation,
            user=self.owner,
            role=ConversationParticipant.Role.OWNER,
        )
        self.assertEqual(self.request_media(self.owner, conversation.avatar.name).status_code, 200)
        conversation.is_public = True
        conversation.save(update_fields=["is_public"])
        self.assertEqual(self.request_media(self.other, conversation.avatar.name).status_code, 200)
