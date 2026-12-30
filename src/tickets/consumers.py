"""Ticket WebSockets with department-scoped staff delivery (JWT via ?token=)."""
from __future__ import annotations

import logging
import uuid
import urllib.parse
from collections import deque

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from channels.layers import get_channel_layer
from auth_users.authentication import get_session_id_from_access_token, resolve_user_from_access_token
from auth_users.session_auth import resolve_session
logger = logging.getLogger("tickets.ws")


def _ticket_staff_groups(user):
    """Return only the ticket event groups this staff member may observe."""
    if getattr(user, "is_superuser", False):
        return ["tickets_staff_all"]
    if not getattr(user, "is_staff", False):
        return []

    from .models import DepartmentMembership

    department_ids = DepartmentMembership.objects.filter(
        user_id=user.pk
    ).values_list("department_id", flat=True)
    groups = [f"tickets_department_{department_id}" for department_id in department_ids]
    groups.append(f"tickets_assignee_{user.pk}")
    return groups


def _remember_event_once(consumer, data) -> bool:
    """Drop duplicate deliveries when a staff member belongs to two routing groups."""
    event_id = str(data.get("event_id") or "").strip()
    if not event_id:
        return True
    if event_id in consumer._seen_event_ids:
        return False
    if len(consumer._seen_event_order) == consumer._seen_event_order.maxlen:
        consumer._seen_event_ids.discard(consumer._seen_event_order[0])
    consumer._seen_event_order.append(event_id)
    consumer._seen_event_ids.add(event_id)
    return True


def _user_can_access_ticket_id(user, ticket_id: int) -> bool:
    """Reuse the REST ticket object policy for websocket subscriptions/events."""
    if not user or not getattr(user, "is_authenticated", False):
        return False

    from .models import Ticket
    from .api.user_tickets import user_can_access_ticket

    ticket = (
        Ticket.objects.select_related("department")
        .filter(pk=ticket_id)
        .first()
    )
    return bool(ticket and user_can_access_ticket(user, ticket))


async def authenticate_from_scope(scope):
    query = scope.get("query_string", b"").decode("utf-8")
    params = urllib.parse.parse_qs(query)
    access_token = (params.get("token") or [None])[0]
    if not access_token:
        return None
    user = await database_sync_to_async(resolve_user_from_access_token)(access_token)
    if not user:
        return None
    session_id = get_session_id_from_access_token(access_token)
    if not session_id:
        return None
    return user, session_id


class TicketEventsConsumer(AsyncJsonWebsocketConsumer):
    """Staff feed scoped to ticket department and assignment (legacy path)."""

    @database_sync_to_async
    def _user_flags(self, user):
        return bool(user.is_staff), bool(user.is_superuser)

    async def connect(self):
        auth = await authenticate_from_scope(self.scope)
        if not auth:
            await self.close(code=4403)
            return
        user, self.auth_session_id = auth
        is_staff, is_superuser = await self._user_flags(user)
        if not (is_staff or is_superuser):
            await self.close(code=4403)
            return
        self.user = user
        self.groups_joined = []
        self._seen_event_ids = set()
        self._seen_event_order = deque(maxlen=256)
        staff_groups = await database_sync_to_async(_ticket_staff_groups)(user)
        for group in staff_groups:
            await self.channel_layer.group_add(group, self.channel_name)
            self.groups_joined.append(group)
        await self.accept()
        await self.send_json({"type": "connected", "channel": "staff"})

    async def disconnect(self, code):
        for g in getattr(self, "groups_joined", []):
            await self.channel_layer.group_discard(g, self.channel_name)

    async def receive_json(self, content, **kwargs):
        if isinstance(content, dict) and content.get("type") == "ping":
            try:
                await database_sync_to_async(resolve_session)(
                    self.auth_session_id,
                    user_id=self.user.id,
                )
            except Exception:
                await self.close(code=4401)
                return
            await self.send_json({"type": "pong"})

    @database_sync_to_async
    def _can_receive_ticket_event(self, ticket_id):
        return _user_can_access_ticket_id(self.user, ticket_id)

    async def ticket_event(self, event):
        data = event.get("data") or {}
        if not _remember_event_once(self, data):
            return
        if not await self._can_receive_ticket_event(data.get("ticket_id")):
            return
        await self.send_json(data)


class TicketNotifyConsumer(AsyncJsonWebsocketConsumer):
    """
    Personal + department/assignment-scoped staff notification channel.
    Path: /ws/tickets/notify/?token=<jwt>
    """

    @database_sync_to_async
    def _user_flags(self, user):
        return bool(user.is_staff), bool(user.is_superuser)

    async def connect(self):
        auth = await authenticate_from_scope(self.scope)
        if not auth:
            await self.close(code=4401)
            return
        user, self.auth_session_id = auth
        self.user = user
        self.groups_joined = []
        self._seen_event_ids = set()
        self._seen_event_order = deque(maxlen=256)
        is_staff, is_superuser = await self._user_flags(user)

        # Personal inbox
        g = f"tickets_user_{user.id}"
        await self.channel_layer.group_add(g, self.channel_name)
        self.groups_joined.append(g)

        # Staff only join department/assignee channels they are authorized to see.
        if is_staff or is_superuser:
            staff_groups = await database_sync_to_async(_ticket_staff_groups)(user)
            for group in staff_groups:
                await self.channel_layer.group_add(group, self.channel_name)
                self.groups_joined.append(group)

        await self.accept()
        await self.send_json({
            "type": "connected",
            "channel": "notify",
            "user_id": user.id,
            "is_staff": bool(is_staff or is_superuser),
        })
        logger.info("tickets.ws notify connected user=%s staff=%s", user.id, is_staff)

    async def disconnect(self, code):
        for g in getattr(self, "groups_joined", []):
            await self.channel_layer.group_discard(g, self.channel_name)

    async def receive_json(self, content, **kwargs):
        if not isinstance(content, dict):
            return
        t = content.get("type")
        if t == "ping":
            try:
                await database_sync_to_async(resolve_session)(
                    self.auth_session_id,
                    user_id=self.user.id,
                )
            except Exception:
                await self.close(code=4401)
                return
            await self.send_json({"type": "pong"})
            return
        if t == "subscribe_ticket":
            try:
                tid = int(content.get("ticket_id"))
            except (TypeError, ValueError):
                return
            allowed = await database_sync_to_async(self._can_subscribe)(tid)
            if not allowed:
                await self.send_json({"type": "error", "detail": "forbidden"})
                return
            g = f"tickets_ticket_{tid}"
            if g not in self.groups_joined:
                await self.channel_layer.group_add(g, self.channel_name)
                self.groups_joined.append(g)
            await self.send_json({"type": "subscribed", "ticket_id": tid})
            return
        if t == "unsubscribe_ticket":
            try:
                tid = int(content.get("ticket_id"))
            except (TypeError, ValueError):
                return
            g = f"tickets_ticket_{tid}"
            if g in self.groups_joined:
                await self.channel_layer.group_discard(g, self.channel_name)
                self.groups_joined.remove(g)

    def _can_subscribe(self, ticket_id: int) -> bool:
        return _user_can_access_ticket_id(self.user, ticket_id)

    async def ticket_event(self, event):
        data = event.get("data") or {}
        if not _remember_event_once(self, data):
            return
        if not await database_sync_to_async(_user_can_access_ticket_id)(
            self.user,
            data.get("ticket_id"),
        ):
            return
        await self.send_json(data)


def broadcast_ticket_event(event_type: str, ticket, extra=None):
    """Fan-out minimal event to staff, owner, and ticket room."""
    layer = get_channel_layer()
    if layer is None:
        logger.warning("tickets.ws no channel layer")
        return

    payload = {
        "type": event_type,
        "event_id": uuid.uuid4().hex,
        "ticket_id": ticket.id,
        "public_id": getattr(ticket, "public_id", None),
        "subject": (getattr(ticket, "subject", None) or "")[:120],
        "status": getattr(ticket, "status", None),
        "priority": getattr(ticket, "priority", None),
        "department_id": getattr(ticket, "department_id", None),
        "user_id": getattr(ticket, "user_id", None),
    }
    if extra:
        for k in (
            "message_id", "message_ids", "is_staff_reply", "author_id",
            "reader_id", "marked", "is_staff", "preview", "username",
        ):
            if k in extra:
                payload[k] = extra[k]

    message = {"type": "ticket.event", "data": payload}

    def _send(group):
        try:
            async_to_sync(layer.group_send)(group, message)
        except Exception as exc:
            logger.exception("tickets.ws group_send %s failed: %s", group, exc)

    # Department and assignee groups mirror IsTicketOwnerOrStaff. The
    # global staff stream is reserved for superusers; ordinary staff never
    # receive cross-department ticket metadata.
    department_id = getattr(ticket, "department_id", None)
    if department_id:
        _send(f"tickets_department_{department_id}")
    assigned_to_id = getattr(ticket, "assigned_to_id", None)
    if assigned_to_id:
        _send(f"tickets_assignee_{assigned_to_id}")
    _send("tickets_staff_all")
    uid = getattr(ticket, "user_id", None)
    if uid:
        _send(f"tickets_user_{uid}")
    _send(f"tickets_ticket_{ticket.id}")
    logger.info("tickets.ws broadcast %s ticket=%s", event_type, ticket.id)
