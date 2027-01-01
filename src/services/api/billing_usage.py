from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from auth_users.authentication import SessionJWTAuthentication as JWTAuthentication
from services.models import ServiceBillingTransaction


def _money(value):
    return str((value or Decimal("0")).quantize(Decimal("0.001")))


class BillingUsageAPIView(APIView):
    """Return a tenant-scoped daily spend report and recent metering debits."""

    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        raw_days = request.query_params.get("days", "30")
        try:
            days = int(raw_days)
        except (TypeError, ValueError):
            return Response(
                {"success": False, "message": "days must be an integer between 1 and 90"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if days < 1 or days > 90:
            return Response(
                {"success": False, "message": "days must be between 1 and 90"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_limit = request.query_params.get("limit", "10")
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return Response(
                {"success": False, "message": "limit must be an integer between 1 and 50"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if limit < 1 or limit > 50:
            return Response(
                {"success": False, "message": "limit must be between 1 and 50"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.localtime()
        today = now.date()
        first_day = today - timedelta(days=days - 1)
        tz = timezone.get_current_timezone()
        start_at = timezone.make_aware(datetime.combine(first_day, time.min), tz)
        end_at = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min), tz)

        queryset = ServiceBillingTransaction.objects.filter(
            user_id=request.user.pk,
            usage_ended_at__gte=start_at,
            usage_ended_at__lt=end_at,
        )
        totals = queryset.aggregate(
            total=Sum("amount"),
            transactions=Count("id"),
        )
        grouped = (
            queryset.annotate(day=TruncDate("usage_ended_at", tzinfo=tz))
            .values("day")
            .annotate(amount=Sum("amount"), transactions=Count("id"))
            .order_by("day")
        )
        by_day = {
            row["day"]: {
                "amount": row["amount"] or Decimal("0"),
                "transactions": row["transactions"],
            }
            for row in grouped
        }
        daily = [
            {
                "date": (first_day + timedelta(days=index)).isoformat(),
                "amount": _money(by_day.get(first_day + timedelta(days=index), {}).get("amount", Decimal("0"))),
                "transactions": by_day.get(first_day + timedelta(days=index), {}).get("transactions", 0),
            }
            for index in range(days)
        ]

        service_rows = (
            queryset.values("service_id_snapshot", "service__name")
            .annotate(amount=Sum("amount"), transactions=Count("id"))
            .order_by("-amount", "service_id_snapshot")
        )
        by_service = [
            {
                "service_id": row["service_id_snapshot"],
                "service": row["service__name"] or row["service_id_snapshot"],
                "amount": _money(row["amount"]),
                "transactions": row["transactions"],
            }
            for row in service_rows
        ]

        total = totals["total"] or Decimal("0")
        today_row = by_day.get(today, {})
        average = (total / Decimal(days)).quantize(Decimal("0.001"))
        recent_total = min(int(totals["transactions"] or 0), 50)
        recent_rows = queryset.select_related("service").order_by("-usage_ended_at", "-id")[:limit]
        recent = []
        for row in recent_rows:
            service_name = getattr(row.service, "name", None) if row.service_id else None
            seconds = Decimal(str(row.usage_seconds or 0))
            recent.append({
                "id": row.id,
                "date": row.usage_ended_at.isoformat(),
                "service": service_name or row.service_id_snapshot,
                "service_id": row.service_id_snapshot,
                "amount": _money(row.amount),
                "balance_before": _money(row.balance_before),
                "balance_after": _money(row.balance_after),
                "hourly_rate": _money(row.hourly_rate),
                "usage_hours": str((seconds / Decimal("3600")).quantize(Decimal("0.01"))),
                "usage_started_at": row.usage_started_at.isoformat(),
                "usage_ended_at": row.usage_ended_at.isoformat(),
            })

        payload = {
            "currency": "Toman",
            "days": days,
            "from": first_day.isoformat(),
            "to": today.isoformat(),
            "balance": _money(request.user.balance),
            "today": _money(today_row.get("amount", Decimal("0"))),
            "period_total": _money(total),
            "average_daily": _money(average),
            "transaction_count": totals["transactions"] or 0,
            "daily": daily,
            "by_service": by_service,
            "recent": recent,
            "recent_total": recent_total,
            "recent_has_more": len(recent) < recent_total,
            "recent_limit": limit,
        }
        return Response({"success": True, "data": payload}, status=status.HTTP_200_OK)
