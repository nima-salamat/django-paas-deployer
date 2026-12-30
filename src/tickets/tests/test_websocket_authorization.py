from __future__ import annotations

from django.test import TestCase

from tickets.consumers import _ticket_staff_groups, _user_can_access_ticket_id
from tickets.models import Department, DepartmentMembership, Ticket
from users.models import User


class TicketWebsocketAuthorizationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="ticket-ws-owner",
            email="ticket-ws-owner@example.test",
            password="password123",
        )
        self.department_staff = User.objects.create_user(
            username="ticket-ws-dept",
            email="ticket-ws-dept@example.test",
            password="password123",
            is_staff=True,
        )
        self.assigned_staff = User.objects.create_user(
            username="ticket-ws-assigned",
            email="ticket-ws-assigned@example.test",
            password="password123",
            is_staff=True,
        )
        self.outsider_staff = User.objects.create_user(
            username="ticket-ws-outsider",
            email="ticket-ws-outsider@example.test",
            password="password123",
            is_staff=True,
        )
        self.superuser = User.objects.create_superuser(
            username="ticket-ws-root",
            email="ticket-ws-root@example.test",
            password="password123",
        )
        self.department = Department.objects.create(name="Ticket websocket scope")
        DepartmentMembership.objects.create(
            user=self.department_staff,
            department=self.department,
        )
        self.ticket = Ticket.objects.create(
            user=self.owner,
            assigned_to=self.assigned_staff,
            department=self.department,
            subject="Scoped websocket event",
        )

    def test_staff_channels_are_department_and_assignment_scoped(self):
        self.assertIn(
            f"tickets_department_{self.department.pk}",
            _ticket_staff_groups(self.department_staff),
        )
        self.assertIn(
            f"tickets_assignee_{self.assigned_staff.pk}",
            _ticket_staff_groups(self.assigned_staff),
        )
        self.assertNotIn("tickets_staff_all", _ticket_staff_groups(self.outsider_staff))
        self.assertEqual(_ticket_staff_groups(self.superuser), ["tickets_staff_all"])

    def test_websocket_event_access_matches_ticket_object_permissions(self):
        self.assertTrue(_user_can_access_ticket_id(self.owner, self.ticket.pk))
        self.assertTrue(_user_can_access_ticket_id(self.department_staff, self.ticket.pk))
        self.assertTrue(_user_can_access_ticket_id(self.assigned_staff, self.ticket.pk))
        self.assertFalse(_user_can_access_ticket_id(self.outsider_staff, self.ticket.pk))
        self.assertTrue(_user_can_access_ticket_id(self.superuser, self.ticket.pk))

    def test_department_membership_revocation_takes_effect_for_live_events(self):
        self.assertTrue(_user_can_access_ticket_id(self.department_staff, self.ticket.pk))

        DepartmentMembership.objects.filter(
            user=self.department_staff,
            department=self.department,
        ).delete()

        self.assertFalse(_user_can_access_ticket_id(self.department_staff, self.ticket.pk))
