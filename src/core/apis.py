from pathlib import Path
from urllib.parse import urlencode

from django.http import FileResponse, Http404, HttpResponseRedirect
from django.urls import reverse
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.authentication import SessionAuthentication
from auth_users.authentication import SessionJWTAuthentication as JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError

from deploy.models import Deploy


class DeploymentDownloadAPIView(APIView):
    authentication_classes = [
        SessionAuthentication,
        JWTAuthentication,
    ]
    permission_classes = [
        IsAuthenticated,
    ]

    def get(self, request, pk):
        deploy = (
            Deploy.objects
            .select_related("service", "service__user")
            .filter(pk=pk)
            .first()
        )

        if not deploy:
            raise Http404("Deployment not found.")

        user = request.user
        is_admin = user.is_staff or user.is_superuser
        is_owner = (
            deploy.service_id
            and getattr(deploy.service, "user_id", None) == user.id
        )

        if not (is_admin or is_owner):
            raise Http404("Deployment not found.")

        if not deploy.zip_file:
            raise Http404("No ZIP file available for this deployment.")

        if not deploy.zip_file.storage.exists(deploy.zip_file.name):
            raise Http404("ZIP file not found on storage.")

        try:
            file_handle = deploy.zip_file.open("rb")
        except Exception:
            raise Http404("ZIP file not accessible.")

        filename = Path(deploy.zip_file.name).name

        response = FileResponse(
            file_handle,
            as_attachment=True,
            filename=filename,
            content_type="application/zip",
        )

        response["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response["Pragma"] = "no-cache"
        response["Expires"] = "0"

        return response


class ProtectedMediaView(APIView):
    # JWT header/query parsing is manual so an expired header cannot prevent a
    # valid query token from being tried. SessionAuthentication is retained as
    # an optional browser-cookie fallback for deployments that use Django sessions.
    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    """Serve media files from MEDIA_ROOT with session-bound JWT auth.

    Accepts Authorization: Bearer <token> header OR ?token=<token> query.
    Used for group avatars, user profile photos, ticket attachments and
    other media that <img> tags can't auth with headers.

    Mounted at multiple URLs (see core/urls.py):
      /media/messenger/<path:path>  → group avatars + message attachments
      /media/images/<path:path>     → user profile photos
      /media/tickets/<path:path>    → ticket attachments
    """

    # No authentication_classes / permission_classes: we authenticate manually
    # so we can accept ?token= query (which the standard DRF JWT auth doesn't).

    # Allowed path prefixes under MEDIA_ROOT. Anything outside these is 404.
    ALLOWED_PREFIXES = ("messenger/", "images/", "tickets/")

    def _authenticate(self, request):
        from auth_users.authentication import resolve_user_from_access_token
        # 1. Authorization header
        auth = request.META.get("HTTP_AUTHORIZATION", "")
        if auth.startswith("Bearer "):
            tok = auth[7:].strip()
            user = resolve_user_from_access_token(tok)
            if user:
                return user
        # 2. ?token= query. An invalid/stale header must not mask a valid
        # query credential used by browser media elements.
        tok = request.GET.get("token")
        if tok:
            return resolve_user_from_access_token(tok)
        # 3. Session auth (logged-in via browser)
        if request.user and request.user.is_authenticated:
            return request.user
        return None

    def _redirect_to_resource(self, request, route_name, **kwargs):
        """Delegate attachment downloads to their object-authorized API views."""
        target = reverse(route_name, kwargs=kwargs)
        query = {
            key: request.GET.get(key)
            for key in ("token", "once")
            if request.GET.get(key)
        }
        if query:
            target = f"{target}?{urlencode(query)}"
        response = HttpResponseRedirect(target)
        # Never cache a redirect that may carry a short-lived access credential.
        response["Cache-Control"] = "no-store"
        return response

    def _authorize_media_path(self, request, user, path):
        """Apply the owning domain's authorization before serving legacy media URLs.

        Ticket/message attachments are redirected to their canonical download
        endpoints, which own object membership, E2EE and view-once checks.
        Profile photos and group avatars remain inline media, but are checked
        against the corresponding database record and its visibility policy.
        """
        if path.startswith("images/"):
            from users.models import Profile
            from messenger.utils import can_see_profile_photo

            profile = (
                Profile.objects.select_related("user")
                .filter(image=path)
                .first()
            )
            return bool(
                profile and can_see_profile_photo(user, profile.user)
            ), None

        if path.startswith("tickets/"):
            from tickets.models import TicketAttachment
            from tickets.api.user_tickets import user_can_access_ticket

            attachment = (
                TicketAttachment.objects
                .select_related("ticket", "ticket__user", "ticket__department")
                .filter(file=path)
                .first()
            )
            if not attachment or not user_can_access_ticket(user, attachment.ticket):
                return False, None
            return True, self._redirect_to_resource(
                request,
                "ticket-attachment-download",
                pk=attachment.pk,
            )

        if path.startswith("messenger/"):
            from messenger.models import (
                Conversation,
                ConversationParticipant,
                MessageAttachment,
            )

            attachment = (
                MessageAttachment.objects
                .select_related("conversation")
                .filter(file=path)
                .first()
            )
            if attachment:
                is_participant = ConversationParticipant.objects.filter(
                    conversation_id=attachment.conversation_id,
                    user_id=user.pk,
                    left_at__isnull=True,
                ).exists()
                if not is_participant:
                    return False, None
                if (
                    attachment.conversation.security_mode
                    == Conversation.SecurityMode.MATRIX_E2EE
                ):
                    return False, None
                return True, self._redirect_to_resource(
                    request,
                    "messenger-attachment-download",
                    pk=attachment.pk,
                )

            # Group avatars use a separate media path from message attachments.
            conversation = (
                Conversation.objects.filter(avatar=path).first()
            )
            if not conversation:
                return False, None
            if (
                conversation.type == Conversation.Type.GROUP
                and conversation.is_public
            ):
                return True, None
            is_participant = ConversationParticipant.objects.filter(
                conversation_id=conversation.pk,
                user_id=user.pk,
                left_at__isnull=True,
            ).exists()
            return is_participant, None

        return False, None

    def get(self, request, path, media_prefix=""):
        from django.conf import settings

        user = self._authenticate(request)
        if not user:
            # Return JSON 404 so the frontend can detect the failure cleanly
            # (an <img> tag will fire onerror and the UI can show a fallback).
            from rest_framework.response import Response
            from rest_framework import status as drf_status
            return Response(
                {"detail": "Authentication required."},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        if media_prefix and not path.startswith(media_prefix):
            path = f"{media_prefix}{path}"

        # Allow only whitelisted prefixes (prevents serving arbitrary files
        # from MEDIA_ROOT — e.g. deployment zips, which have their own authed
        # download endpoint).
        if not any(path.startswith(p) for p in self.ALLOWED_PREFIXES):
            from rest_framework.response import Response
            from rest_framework import status as drf_status
            return Response(
                {"detail": "Not found."},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        # A valid JWT is not sufficient for private domain media. Enforce the
        # owning record's access policy before touching the filesystem.
        authorized, redirect_response = self._authorize_media_path(
            request, user, path
        )
        if not authorized:
            from rest_framework.response import Response
            from rest_framework import status as drf_status
            return Response(
                {"detail": "Not found."},
                status=drf_status.HTTP_404_NOT_FOUND,
            )
        if redirect_response is not None:
            return redirect_response

        media_root = Path(settings.MEDIA_ROOT).resolve()
        # Normalize and prevent directory traversal. We do NOT use
        # resolve(strict=True) because that raises if the file doesn't exist
        # — but we want to fall through to the is_file() check below so the
        # error path is uniform.
        try:
            full_path = (media_root / path).resolve()
        except Exception:
            from rest_framework.response import Response
            from rest_framework import status as drf_status
            return Response(
                {"detail": "Not found."},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        # Confirm the resolved path is still inside MEDIA_ROOT (prevents ../../).
        try:
            full_path.relative_to(media_root)
        except ValueError:
            from rest_framework.response import Response
            from rest_framework import status as drf_status
            return Response(
                {"detail": "Not found."},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        if not full_path.is_file():
            # File no longer exists on disk (e.g. deleted profile photo, stale
            # URL cached in the client). Return a clean 404 — the frontend
            # should detect this and show the fallback avatar (initial letter).
            from rest_framework.response import Response
            from rest_framework import status as drf_status
            return Response(
                {"detail": "File not found."},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        # Detect content type
        ext = full_path.suffix.lower()
        ct_map = {
            ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".gif": "image/gif",
            ".webp": "image/webp", ".bmp": "image/bmp",
            ".mp4": "video/mp4", ".webm": "video/webm",
            ".mov": "video/quicktime",
            ".mp3": "audio/mpeg", ".ogg": "audio/ogg",
            ".wav": "audio/wav", ".m4a": "audio/mp4", ".aac": "audio/aac",
            ".pdf": "application/pdf",
            ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
            ".json": "application/json",
        }
        content_type = ct_map.get(ext, "application/octet-stream")

        try:
            fh = open(str(full_path), "rb")
        except Exception:
            from rest_framework.response import Response
            from rest_framework import status as drf_status
            return Response(
                {"detail": "File not accessible."},
                status=drf_status.HTTP_404_NOT_FOUND,
            )

        # Content-Disposition: inline for inline viewing (images/videos/audio),
        # attachment for everything else (downloads).
        inline_exts = {
            ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
            ".mp4", ".webm", ".mov",
            ".mp3", ".ogg", ".wav", ".m4a", ".aac",
            ".pdf",
        }
        disposition = "inline" if ext in inline_exts else "attachment"

        resp = FileResponse(fh, content_type=content_type)
        # Cache for 1 hour on the client (URL contains a unique uuid so caching
        # is safe — a new avatar upload will produce a new URL).
        resp["Cache-Control"] = "private, max-age=3600"
        resp["Content-Disposition"] = f'{disposition}; filename="{full_path.name}"'
        # Support HTTP Range requests for media (seeking in video/audio)
        resp["Accept-Ranges"] = "bytes"
        # Cross-origin <img>/<video>/<audio>/wavesurfer need these exposed
        resp["Access-Control-Expose-Headers"] = "Content-Range, Accept-Ranges, Content-Length, Content-Type"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp
