from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from services.api.billing_usage import BillingUsageAPIView
from services.models import ServiceBillingTransaction

User = get_user_model()


class BillingUsageAPIViewTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="usage-owner",
            password="test-password",
        )
        self.other = User.objects.create_user(
            username="usage-other",
            password="test-password",
        )
        self.owner.balance = Decimal("75.250")
        self.owner.save(update_fields=["balance"])
        self.factory = APIRequestFactory()

    def _transaction(self, user, amount, key, *, ended_at=None):
        ended_at = ended_at or timezone.now()
        ServiceBillingTransaction.objects.create(
            user=user,
            user_id_snapshot=str(user.pk),
            service=None,
            service_id_snapshot=f"service-{key}",
            session=None,
            amount=Decimal(amount),
            balance_before=Decimal("100.000"),
            balance_after=Decimal("100.000") - Decimal(amount),
            hourly_rate=Decimal("12.000"),
            usage_started_at=ended_at - timedelta(minutes=30),
            usage_ended_at=ended_at,
            usage_seconds=Decimal("1800.000000"),
            idempotency_key=key,
        )

    def test_report_aggregates_own_transactions_and_excludes_other_users(self):
        now = timezone.now()
        self._transaction(self.owner, "3.250", "usage-owner-a", ended_at=now)
        self._transaction(self.owner, "4.500", "usage-owner-b", ended_at=now)
        self._transaction(self.other, "99.000", "usage-other-a", ended_at=now)

        request = self.factory.get("/services/billing/usage/?days=7")
        force_authenticate(request, user=self.owner)
        response = BillingUsageAPIView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        report = response.data["data"]
        self.assertEqual(report["balance"], "75.250")
        self.assertEqual(report["period_total"], "7.750")
        self.assertEqual(report["transaction_count"], 2)
        self.assertEqual(report["today"], "7.750")
        today_date = timezone.localdate().isoformat()
        today_usage = next(item for item in report["daily"] if item["date"] == today_date)
        self.assertEqual(today_usage["amount"], "7.750")
        self.assertEqual(today_usage["transactions"], 2)
        self.assertEqual(len(report["daily"]), 7)
        self.assertEqual(len(report["recent"]), 2)

    def test_days_range_is_validated(self):
        request = self.factory.get("/services/billing/usage/?days=120")
        force_authenticate(request, user=self.owner)

        response = BillingUsageAPIView.as_view()(request)

        self.assertEqual(response.status_code, 400)
