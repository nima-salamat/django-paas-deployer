from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from users.admin_apis import AdminUserBalanceAPIView, AdminUserDetailAPIView
from users.models import AccountBalanceAdjustment, Rule, User


class AdminUserBalanceAPIViewTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.admin = User.objects.create_user(
            username="credit-admin",
            password="test-password",
            is_staff=True,
        )
        Rule.objects.create(user=self.admin, rules=["users.manage"])
        self.customer = User.objects.create_user(
            username="credit-customer",
            password="test-password",
        )

    def test_balance_change_is_audited_and_reports_signed_delta(self):
        request = self.factory.post(
            "/admin/users/1/balance/",
            {"balance": "125.500", "reason": "Support credit correction"},
            format="json",
        )
        force_authenticate(request, user=self.admin)

        response = AdminUserBalanceAPIView.as_view()(request, pk=self.customer.pk)

        self.assertEqual(response.status_code, 200)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.balance, Decimal("125.500"))
        adjustment = AccountBalanceAdjustment.objects.get(user=self.customer)
        self.assertEqual(adjustment.actor_id, self.admin.pk)
        self.assertEqual(adjustment.delta, Decimal("125.500"))
        self.assertEqual(adjustment.balance_before, Decimal("0.000"))
        self.assertEqual(adjustment.balance_after, Decimal("125.500"))
        self.assertEqual(adjustment.reason, "Support credit correction")

    def test_balance_decrease_is_supported(self):
        self.customer.balance = Decimal("80.000")
        self.customer.save(update_fields=["balance"])
        request = self.factory.post(
            "/admin/users/1/balance/",
            {"balance": "25.000", "reason": "Refund reversal"},
            format="json",
        )
        force_authenticate(request, user=self.admin)

        response = AdminUserBalanceAPIView.as_view()(request, pk=self.customer.pk)

        self.assertEqual(response.status_code, 200)
        adjustment = AccountBalanceAdjustment.objects.get(user=self.customer)
        self.assertEqual(adjustment.delta, Decimal("-55.000"))

    def test_adjustment_requires_a_reason(self):
        request = self.factory.post(
            "/admin/users/1/balance/",
            {"balance": "10.000", "reason": ""},
            format="json",
        )
        force_authenticate(request, user=self.admin)

        response = AdminUserBalanceAPIView.as_view()(request, pk=self.customer.pk)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(AccountBalanceAdjustment.objects.exists())

    def test_non_manager_cannot_adjust_credit(self):
        self.admin.rule.rules = []
        self.admin.rule.save(update_fields=["rules"])
        request = self.factory.post(
            "/admin/users/1/balance/",
            {"balance": "10.000", "reason": "Not allowed"},
            format="json",
        )
        force_authenticate(request, user=self.admin)

        response = AdminUserBalanceAPIView.as_view()(request, pk=self.customer.pk)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(AccountBalanceAdjustment.objects.count(), 0)


    def test_users_manage_can_change_username(self):
        request = self.factory.patch(
            f"/admin/users/{self.customer.pk}/",
            {"username": "renamed-customer"},
            format="json",
        )
        force_authenticate(request, user=self.admin)

        response = AdminUserDetailAPIView.as_view()(request, pk=self.customer.pk)

        self.assertEqual(response.status_code, 200)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.username, "renamed-customer")

    def test_users_manage_cannot_assign_an_existing_username(self):
        other = User.objects.create_user(
            username="existing-customer",
            password="test-password",
        )
        request = self.factory.patch(
            f"/admin/users/{self.customer.pk}/",
            {"username": other.username},
            format="json",
        )
        force_authenticate(request, user=self.admin)

        response = AdminUserDetailAPIView.as_view()(request, pk=self.customer.pk)

        self.assertEqual(response.status_code, 400)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.username, "credit-customer")
