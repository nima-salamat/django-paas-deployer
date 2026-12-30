from __future__ import annotations

from django.test import TestCase
from rest_framework.test import APIClient

from auth_users.models import AuthCode, InviteLink, InviteUsage
from users.admin_tables_api import TABLE_REGISTRY, _serialize_row
from users.models import Rule, User


class AdminTableSecretExposureTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.staff = User.objects.create_user(
            username="tables-operator",
            email="tables-operator@example.test",
            password="password123",
            is_staff=True,
        )
        Rule.objects.create(user=self.staff, rules=["tables.view"])
        self.owner = User.objects.create_user(
            username="otp-owner",
            email="otp-owner@example.test",
            password="password123",
        )
        self.test_code = "test-value-only"
        self.auth_code = AuthCode.objects.create(
            user=self.owner,
            code=self.test_code,
            purpose=AuthCode.PURPOSE_LOGIN,
        )
        self.client.force_authenticate(user=self.staff)

    def test_auth_code_table_rows_mask_otp_values(self):
        response = self.client.get("/api/users/admin/tables/auth_users.AuthCode/")
        self.assertEqual(response.status_code, 200)
        row = next(
            row for row in response.data["data"]["rows"]
            if row["id"] == self.auth_code.pk
        )
        self.assertEqual(row["code"], "***REDACTED***")
        code_schema = next(
            field for field in response.data["data"]["fields"]
            if field["name"] == "code"
        )
        self.assertTrue(code_schema["sensitive"])

    def test_fk_search_never_uses_model_str_for_auth_codes(self):
        response = self.client.get(
            "/api/users/admin/tables/auth_users.AuthCode/fk-search/",
            {"q": "otp-owner"},
        )
        self.assertEqual(response.status_code, 200)
        results = response.data["data"]["results"]
        matching = next(item for item in results if item["pk"] == self.auth_code.pk)
        self.assertEqual(matching["str"], "otp-owner")
        self.assertNotIn(self.test_code, matching["str"])

    def test_sensitive_field_cannot_be_used_as_fk_search_filter(self):
        response = self.client.get(
            "/api/users/admin/tables/auth_users.AuthCode/fk-search/",
            {"q": self.test_code, "field": "code"},
        )
        self.assertEqual(response.status_code, 400)

    def test_invalid_page_size_is_a_client_error_not_a_server_error(self):
        response = self.client.get(
            "/api/users/admin/tables/auth_users.AuthCode/",
            {"page_size": "not-a-number"},
        )
        self.assertEqual(response.status_code, 400)

    def test_related_invite_label_never_uses_token_bearing_model_str(self):
        invite = InviteLink.objects.create(
            created_by=self.owner,
            label="Beta testers batch 3",
        )
        usage = InviteUsage.objects.create(invite=invite, user=self.owner)

        serialized = _serialize_row(usage, {})
        invite_value = serialized["invite"]

        self.assertEqual(invite_value, {
            "pk": invite.pk,
            "str": "Beta testers batch 3",
        })
        self.assertNotIn(invite.token, invite_value["str"])

        invite_row = _serialize_row(
            invite,
            TABLE_REGISTRY["auth_users.InviteLink"],
        )
        self.assertEqual(len(invite_row["usages"]), 1)
        self.assertNotIn(invite.token, str(invite_row["usages"]))
