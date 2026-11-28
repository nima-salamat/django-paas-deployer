from rest_framework.permissions import AllowAny
from rest_framework_simplejwt.views import TokenRefreshView, TokenVerifyView

from .token_serializers import (
    SessionTokenRefreshSerializer,
    SessionTokenVerifySerializer,
)


class SessionTokenRefreshView(TokenRefreshView):
    permission_classes = [AllowAny]
    serializer_class = SessionTokenRefreshSerializer


class SessionTokenVerifyView(TokenVerifyView):
    permission_classes = [AllowAny]
    serializer_class = SessionTokenVerifySerializer
