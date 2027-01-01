from datetime import date, datetime, time

from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import CustomUser
from kaibaru.models import (
    Club,
    ClubManager,
    Lesson,
    Member,
    MembershipPlan,
    Reservation,
    TicketGrant,
    TicketPackage,
    TicketType,
    TicketUsage,
)
from kaibaru.signals import club_created_signal


class TicketLeftoverTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(
            lambda: post_save.connect(club_created_signal, sender=Club)
        )

        self.owner = CustomUser.objects.create_user(
            username="leftoverowner",
            email="leftover@example.com",
            password="pass123",
        )
        self.other = CustomUser.objects.create_user(
            username="leftoverother",
            email="leftover-other@example.com",
            password="pass123",
        )
        self.club = Club.objects.create(
            owner=self.owner,
            subdomain="leftoverclub",
        )
        self.member = Member.objects.create(
            owner=self.owner,
            club=self.club,
            full_name="会員",
        )
        self.ticket_type = TicketType.objects.create(
            club=self.club,
            name="yoga",
            active=False,
        )
        self.grant = TicketGrant.objects.create(
            member=self.member,
            ticket_type=self.ticket_type,
            source=TicketGrant.Source.PURCHASE,
            quantity=3,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def listed(self):
        return self.client.get(
            "/api/ticket-types/leftover-grants/?club_subdomain=leftoverclub"
        )

    def mark(self, grant, handling):
        return self.client.post(
            f"/api/ticket-types/leftover-grants/{grant.id}/handling/",
            {"handling": handling},
            format="json",
        )

    def test_lists_only_stopped_types_with_tickets_left(self):
        active_type = TicketType.objects.create(club=self.club, name="active")
        TicketGrant.objects.create(
            member=self.member,
            ticket_type=active_type,
            source=TicketGrant.Source.PURCHASE,
            quantity=5,
        )

        response = self.listed()

        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.data], [self.grant.id])
        self.assertEqual(response.data[0]["remaining_quantity"], 3)
        self.assertEqual(response.data[0]["handling"], "")

    def test_owner_marks_and_unmarks(self):
        for handling in ("refunded", "not_refunded", ""):
            response = self.mark(self.grant, handling)
            self.assertEqual(response.status_code, 200)
            self.grant.refresh_from_db()
            self.assertEqual(self.grant.refund_handling, handling)

        self.assertEqual(self.mark(self.grant, "other").status_code, 400)

    def test_deleted_member_grant_follows_the_choice(self):
        self.grant.member = None
        self.grant.member_name = "退会者"
        self.grant.save(update_fields=["member", "member_name"])

        row = self.mark(self.grant, "not_refunded").data

        self.assertEqual(row["member_name"], "退会者")
        self.assertTrue(row["member_deleted"])
        self.grant.refresh_from_db()
        self.assertTrue(self.grant.dealt_with)

        self.mark(self.grant, "")
        self.grant.refresh_from_db()
        self.assertFalse(self.grant.dealt_with)

    def test_someone_else_cannot_see_or_mark(self):
        self.client.force_authenticate(self.other)

        self.assertEqual(self.listed().status_code, 403)
        self.assertEqual(self.mark(self.grant, "refunded").status_code, 403)

    def make_manager(self, plans):
        user = CustomUser.objects.create_user(
            username=f"leftovermanager{int(plans)}",
            email=f"leftover-manager-{int(plans)}@example.com",
            password="pass123",
        )
        member = Member.objects.create(
            user=user,
            owner=user,
            club=self.club,
            full_name="管理人",
            is_manager=True,
        )
        ClubManager.objects.create(member=member, plans=plans)
        return user

    def test_plan_manager_can_manage_tickets(self):
        active_type = TicketType.objects.create(club=self.club, name="active")
        TicketPackage.objects.create(
            club=self.club,
            ticket_type=active_type,
            name="4回",
            quantity=4,
            price=0,
        )
        orphan = TicketGrant.objects.create(
            member=None,
            member_name="退会者",
            ticket_type=active_type,
            source=TicketGrant.Source.PURCHASE,
            quantity=2,
        )
        self.client.force_authenticate(self.make_manager(plans=True))

        types = self.client.get("/api/ticket-types/?club_subdomain=leftoverclub")
        packages = self.client.get("/api/ticket-packages/?club_subdomain=leftoverclub")
        leftovers = self.listed()
        marked = self.mark(self.grant, "refunded")
        orphaned = self.client.get(
            "/api/members/orphaned-ticket-grants/?club_subdomain=leftoverclub"
        )
        resolved = self.client.post(
            f"/api/members/orphaned-ticket-grants/{orphan.id}/resolve/"
        )

        self.assertEqual(types.status_code, 200)
        self.assertEqual(
            sorted(row["name"] for row in types.data),
            ["active", "yoga"],
        )
        self.assertEqual(packages.status_code, 200)
        self.assertEqual([row["name"] for row in packages.data], ["4回"])
        self.assertEqual(leftovers.status_code, 200)
        self.assertEqual([row["id"] for row in leftovers.data], [self.grant.id])
        self.assertEqual(marked.status_code, 200)
        self.assertEqual(orphaned.status_code, 200)
        self.assertEqual([row["id"] for row in orphaned.data], [orphan.id])
        self.assertEqual(resolved.status_code, 200)

    def test_manager_without_plans_cannot_manage_tickets(self):
        self.client.force_authenticate(self.make_manager(plans=False))

        types = self.client.get("/api/ticket-types/?club_subdomain=leftoverclub")
        packages = self.client.get("/api/ticket-packages/?club_subdomain=leftoverclub")

        self.assertEqual(types.status_code, 200)
        self.assertEqual(types.data, [])
        self.assertEqual(packages.status_code, 200)
        self.assertEqual(packages.data, [])
        self.assertEqual(self.listed().status_code, 403)
        self.assertEqual(self.mark(self.grant, "refunded").status_code, 403)
        self.assertEqual(
            self.client.get(
                "/api/members/orphaned-ticket-grants/?club_subdomain=leftoverclub"
            ).status_code,
            403,
        )

    def test_type_used_by_a_ticket_plan_cannot_be_stopped(self):
        ticket_type = TicketType.objects.create(club=self.club, name="monthly")
        plan = MembershipPlan.objects.create(
            club=self.club,
            name="Monthly tickets",
            plan_type=MembershipPlan.PlanType.TICKET_PLAN,
            ticket_type=ticket_type,
            ticket_quantity=4,
            price=6000,
            interval="month",
            stripe_price_id="price_leftover",
        )
        url = f"/api/ticket-types/{ticket_type.id}/?club_subdomain=leftoverclub"

        blocked = self.client.delete(url)

        self.assertEqual(blocked.status_code, 400)
        ticket_type.refresh_from_db()
        self.assertTrue(ticket_type.active)

        plan.is_deleted = True
        plan.save(update_fields=["is_deleted"])
        allowed = self.client.delete(url)

        self.assertEqual(allowed.status_code, 204)
        ticket_type.refresh_from_db()
        self.assertFalse(ticket_type.active)
        self.assertIsNotNone(ticket_type.deleted_at)

    def test_hides_tickets_that_expired_a_day_before_deletion(self):
        self.ticket_type.deleted_at = timezone.make_aware(datetime(2027, 1, 2, 10, 0))
        self.ticket_type.save(update_fields=["deleted_at"])
        expired_earlier = TicketGrant.objects.create(
            member=self.member,
            ticket_type=self.ticket_type,
            source=TicketGrant.Source.PURCHASE,
            quantity=1,
            expires_at=timezone.make_aware(datetime(2027, 1, 1, 23, 59, 59)),
        )
        expired_same_day = TicketGrant.objects.create(
            member=self.member,
            ticket_type=self.ticket_type,
            source=TicketGrant.Source.PURCHASE,
            quantity=1,
            expires_at=timezone.make_aware(datetime(2027, 1, 2, 9, 0)),
        )

        ids = [row["id"] for row in self.listed().data]

        self.assertNotIn(expired_earlier.id, ids)
        self.assertIn(expired_same_day.id, ids)
        self.assertIn(self.grant.id, ids)

    def test_returned_ticket_goes_back_to_not_handled(self):
        lesson = Lesson.objects.create(
            club=self.club,
            title="Yoga",
            weekday=1,
            start_time=time(10, 0),
            end_time=time(11, 0),
        )
        reservation = Reservation.objects.create(
            lesson=lesson,
            club=self.club,
            member=self.member,
            reservation_type=Reservation.ReservationType.MEMBER,
            status=Reservation.Status.PAID,
            payment_method=Reservation.PaymentMethod.TICKET,
            full_name="会員",
            email="member@example.com",
            amount=0,
            reservation_date=date(2026, 9, 29),
            reservation_key="leftover-ticket",
        )
        TicketUsage.objects.create(
            grant=self.grant,
            reservation=reservation,
            quantity=1,
        )
        self.mark(self.grant, "refunded")

        response = self.client.post(
            f"/api/reservations/refund/{reservation.id}/"
        )

        self.assertEqual(response.status_code, 200)
        row = self.listed().data[0]
        self.assertEqual(row["remaining_quantity"], 3)
        self.assertEqual(row["handling"], "")
