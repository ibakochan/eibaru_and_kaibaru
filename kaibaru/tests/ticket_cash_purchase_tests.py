from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models import CustomUser
from kaibaru.models import (
    Club,
    Member,
    MembershipPlan,
    TicketGrant,
    TicketPackage,
    TicketPurchase,
    TicketType,
)
from kaibaru.service_cash_platform_fee import (
    _cash_reservation_rows_for_month,
    apply_cash_platform_fees_for_month,
    estimate_cash_platform_fees_for_clubs,
)
from kaibaru.service_member_income import member_income_month
from kaibaru.service_paid_reservations import (
    paid_reservations_for_clubs,
    reservation_application_fee_yen,
)
from kaibaru.serializers import MemberSerializer
from kaibaru.service_ticket_purchase import (
    TicketPurchaseService,
    mark_cash_purchase,
)
from kaibaru.signals import club_created_signal


class TicketCashPurchaseTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(
            lambda: post_save.connect(club_created_signal, sender=Club)
        )

        self.owner = CustomUser.objects.create_user(
            username="cashticketowner",
            email="cashticket@example.com",
            password="pass123",
        )
        self.buyer = CustomUser.objects.create_user(
            username="cashticketbuyer",
            email="cashticket-buyer@example.com",
            password="pass123",
        )
        self.club = Club.objects.create(
            owner=self.owner,
            subdomain="cashticketclub",
        )
        self.member = Member.objects.create(
            owner=self.buyer,
            user=self.buyer,
            club=self.club,
            full_name="会員",
        )
        plan = MembershipPlan.objects.create(
            club=self.club,
            name="基本",
            price=1000,
        )
        self.ticket_type = TicketType.objects.create(club=self.club, name="yoga")
        self.ticket_type.eligible_plans.add(plan)
        self.package = TicketPackage.objects.create(
            club=self.club,
            ticket_type=self.ticket_type,
            name="10回券",
            quantity=10,
            price=5000,
            payment_options="cash",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def request_tickets(self):
        result = TicketPurchaseService.create_purchase(
            club=self.club,
            package=self.package,
            member=self.member,
        )
        return TicketPurchase.objects.get(pk=result["purchase_id"])

    def mark(self, purchase, action):
        return self.client.post(
            f"/api/ticket-types/unpaid-purchases/{purchase.id}/mark/",
            {"action": action},
            format="json",
        )

    def listed(self):
        return self.client.get(
            "/api/ticket-types/unpaid-purchases/?club_subdomain=cashticketclub"
        )

    def test_request_waits_without_tickets(self):
        purchase = self.request_tickets()

        self.assertEqual(purchase.status, "pending")
        self.assertEqual(purchase.payment_method, "cash")
        self.assertIsNone(purchase.paid_at)
        self.assertFalse(TicketGrant.objects.exists())
        self.assertEqual([row["id"] for row in self.listed().data], [purchase.id])
        with self.assertRaises(ValueError):
            self.request_tickets()

    def test_paid_grants_once_and_stays_paid(self):
        purchase = self.request_tickets()
        # The pack is edited while the request waits.
        self.package.quantity = 3
        self.package.ticket_expiration_mode = "never"
        self.package.save()
        before = timezone.now()

        self.assertEqual(self.mark(purchase, "paid").status_code, 200)

        purchase.refresh_from_db()
        grant = TicketGrant.objects.get()
        self.assertEqual(purchase.status, "paid")
        self.assertGreaterEqual(purchase.paid_at, before)
        self.assertEqual(grant.quantity, 10)
        self.assertIsNotNone(grant.expires_at)
        self.assertEqual(self.mark(purchase, "paid").status_code, 400)
        self.assertEqual(self.mark(purchase, "canceled").status_code, 400)
        self.assertEqual(TicketGrant.objects.count(), 1)
        self.assertEqual(self.listed().data, [])

    def test_canceled_gives_nothing_and_stays_canceled(self):
        purchase = self.request_tickets()

        self.assertEqual(self.mark(purchase, "canceled").status_code, 200)
        self.assertEqual(self.mark(purchase, "paid").status_code, 400)

        purchase.refresh_from_db()
        self.assertEqual(purchase.status, "canceled")
        self.assertIsNone(purchase.paid_at)
        self.assertFalse(TicketGrant.objects.exists())

    def test_member_sees_unpaid_cash_request_until_paid(self):
        purchase = self.request_tickets()
        TicketPurchase.objects.create(
            member=self.member,
            package=self.package,
            quantity=5,
            amount=3000,
            payment_method="stripe",
            status="pending",
        )
        self.client.force_authenticate(self.buyer)

        response = self.client.get("/api/clubs/by-subdomain/cashticketclub/")
        self.assertEqual(response.status_code, 200)
        member = next(
            row for row in response.data["members"] if row["id"] == self.member.id
        )
        pending = member["pending_ticket_purchases"]
        self.assertEqual([row["id"] for row in pending], [purchase.id])
        self.assertEqual(pending[0]["package_name"], "10回券")
        self.assertEqual(pending[0]["quantity"], 10)
        self.assertEqual(member["tickets"], [])

        mark_cash_purchase(purchase_id=purchase.id, action="paid", user=self.owner)
        response = self.client.get("/api/clubs/by-subdomain/cashticketclub/")
        member = next(
            row for row in response.data["members"] if row["id"] == self.member.id
        )
        self.assertEqual(member["pending_ticket_purchases"], [])
        self.assertEqual(member["tickets"][0]["remaining_quantity"], 10)

    def test_other_members_do_not_see_unpaid_cash_requests(self):
        self.request_tickets()
        other = CustomUser.objects.create_user(
            username="cashticketother",
            email="cashticket-other@example.com",
            password="pass123",
        )
        Member.objects.create(
            owner=other,
            user=other,
            club=self.club,
            full_name="他の会員",
        )
        request = APIRequestFactory().get("/")
        request.user = other

        data = MemberSerializer(self.member, context={"request": request}).data
        self.assertNotIn("pending_ticket_purchases", data)

    def test_only_plan_staff_can_list_and_mark(self):
        purchase = self.request_tickets()
        self.client.force_authenticate(self.buyer)

        self.assertEqual(self.listed().status_code, 403)
        self.assertEqual(self.mark(purchase, "paid").status_code, 403)

    def test_staff_cannot_mark_own_account_paid(self):
        purchase = self.request_tickets()

        with self.assertRaises(ValueError):
            mark_cash_purchase(
                purchase_id=purchase.id, action="paid", user=self.buyer
            )

    def test_card_only_pack_refuses_pay_in_person(self):
        self.club.stripe_account_id = "acct_test"
        self.club.stripe_onboarding_completed = True
        self.club.save()
        self.package.payment_options = "stripe"
        self.package.save()

        with self.assertRaises(ValueError):
            TicketPurchaseService.create_purchase(
                club=self.club,
                package=self.package,
                member=self.member,
                payment_method="cash",
            )

    def test_create_pay_in_person_pack_without_stripe(self):
        body = {
            "club_subdomain": "cashticketclub",
            "ticket_type": self.ticket_type.id,
            "name": "5回券",
            "quantity": 5,
            "price": 3000,
        }

        refused = self.client.post("/api/ticket-packages/", body, format="json")
        self.assertEqual(refused.status_code, 400)

        created = self.client.post(
            "/api/ticket-packages/",
            {**body, "payment_options": "cash"},
            format="json",
        )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.data["payment_options"], "cash")

        changed = self.client.patch(
            f"/api/ticket-packages/{created.data['id']}/",
            {"club_subdomain": "cashticketclub", "price": 3500},
            format="json",
        )
        self.assertEqual(changed.status_code, 200)

    def test_platform_fee_counts_paid_pay_in_person_only(self):
        paid = self.request_tickets()
        mark_cash_purchase(purchase_id=paid.id, action="paid", user=self.owner)
        paid.refresh_from_db()
        # A card sale in the same month already paid its 1% through Stripe.
        TicketPurchase.objects.create(
            member=self.member,
            package=self.package,
            quantity=10,
            amount=8000,
            status="paid",
            paid_at=paid.paid_at,
            payment_method="stripe",
            stripe_payment_intent_id="pi_card",
        )
        month = timezone.localtime(paid.paid_at)
        next_month = (month.replace(day=1) + timedelta(days=32)).date()

        estimate = estimate_cash_platform_fees_for_clubs(
            [self.club.id], today=next_month
        )
        self.assertEqual(estimate["cash_fee_next_base_yen"], 5000)
        self.assertEqual(estimate["cash_fee_next_yen"], 50)

        lines = _cash_reservation_rows_for_month(
            [self.club.id], month.year, month.month
        )
        self.assertEqual([row["reservation_kind"] for row in lines], ["ticket"])

        rows = paid_reservations_for_clubs([self.club.id], month.year, month.month)
        self.assertEqual(sorted(row["amount"] for row in rows), [5000, 8000])
        self.assertEqual(reservation_application_fee_yen(rows), 80)

    def test_platform_invoice_bills_paid_tickets_once(self):
        self.club.stripe_customer_id = "cus_test"
        self.club.save()
        purchase = self.request_tickets()
        mark_cash_purchase(purchase_id=purchase.id, action="paid", user=self.owner)
        purchase.refresh_from_db()
        month = timezone.localtime(purchase.paid_at)

        with patch("stripe.InvoiceItem.list") as listed, patch(
            "stripe.InvoiceItem.create"
        ) as create:
            listed.return_value = SimpleNamespace(data=[], has_more=False)
            apply_cash_platform_fees_for_month(month.year, month.month)
            apply_cash_platform_fees_for_month(month.year, month.month)

        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs["amount"], 50)
        purchase.refresh_from_db()
        self.assertTrue(purchase.platform_fee_applied)

    def test_income_includes_ticket_sales(self):
        purchase = self.request_tickets()
        mark_cash_purchase(purchase_id=purchase.id, action="paid", user=self.owner)
        today = timezone.localdate()

        month = member_income_month(self.club, self.owner, today.year, today.month)

        self.assertEqual(month["total_yen"], 5000)
        self.assertEqual(month["reservations"][0]["kind"], "ticket")
