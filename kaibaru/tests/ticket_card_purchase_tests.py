from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import stripe
from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from accounts.models import CustomUser
from kaibaru.models import (
    Club,
    Member,
    MembershipPlan,
    StripeCustomer,
    TicketGrant,
    TicketPackage,
    TicketPurchase,
    TicketType,
)
from kaibaru.service_ticket_purchase import (
    TicketPurchaseService,
    reconcile_pending_ticket_purchases,
)
from kaibaru.signals import club_created_signal
from kaibaru.tasks import reconcile_member_reservation_payments


class TicketCardPurchaseTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(
            lambda: post_save.connect(club_created_signal, sender=Club)
        )

        owner = CustomUser.objects.create_user(
            username="cardticketowner",
            email="cardticket@example.com",
            password="pass123",
        )
        buyer = CustomUser.objects.create_user(
            username="cardticketbuyer",
            email="cardticket-buyer@example.com",
            password="pass123",
        )
        self.club = Club.objects.create(
            owner=owner,
            subdomain="cardticketclub",
            stripe_account_id="acct_test",
            stripe_onboarding_completed=True,
        )
        # No subscription: a saved card alone is enough.
        self.member = Member.objects.create(
            owner=buyer,
            user=buyer,
            club=self.club,
            full_name="会員",
        )
        self.customer = StripeCustomer.objects.create(
            user=buyer,
            club=self.club,
            stripe_customer_id="cus_test",
        )
        plan = MembershipPlan.objects.create(
            club=self.club,
            name="基本",
            price=1000,
        )
        ticket_type = TicketType.objects.create(club=self.club, name="yoga")
        ticket_type.eligible_plans.add(plan)
        self.package = TicketPackage.objects.create(
            club=self.club,
            ticket_type=ticket_type,
            name="10回券",
            quantity=10,
            price=5000,
        )

    def test_the_buyer_pays_when_someone_else_owns_the_member(self):
        self.member.owner = CustomUser.objects.create_user(
            username="cardparent",
            email="cardparent@example.com",
            password="pass123",
        )
        self.member.save()

        result, charge, checkout = self.buy(
            {"id": "pm_test", "card": {"brand": "visa", "last4": "4242"}},
            user=self.member.user,
        )

        self.assertTrue(result["paid"])
        checkout.assert_not_called()

    def buy(self, default_payment_method, user=None):
        with patch(
            "kaibaru.service_ticket_purchase.get_or_create_stripe_customer",
            return_value=self.customer,
        ), patch("stripe.Customer.retrieve") as retrieve, patch(
            "stripe.PaymentIntent.create"
        ) as charge, patch("stripe.checkout.Session.create") as checkout:
            retrieve.return_value = {
                "invoice_settings": {
                    "default_payment_method": default_payment_method,
                },
            }
            charge.return_value = SimpleNamespace(id="pi_test", status="succeeded")
            checkout.return_value = SimpleNamespace(
                id="cs_test", url="https://checkout.example/cs_test"
            )
            result = TicketPurchaseService.create_purchase(
                club=self.club,
                package=self.package,
                member=self.member,
                payment_method="stripe",
                user=user,
            )
        return result, charge, checkout

    def test_saved_card_is_charged_without_checkout(self):
        result, charge, checkout = self.buy(
            {"id": "pm_test", "card": {"brand": "visa", "last4": "4242"}}
        )

        self.assertTrue(result["paid"])
        self.assertEqual(charge.call_args.kwargs["payment_method"], "pm_test")
        checkout.assert_not_called()
        purchase = TicketPurchase.objects.get()
        self.assertEqual(purchase.status, TicketPurchase.Status.PAID)
        self.assertEqual(TicketGrant.objects.get().quantity, 10)

    def test_without_a_saved_card_checkout_opens(self):
        result, charge, checkout = self.buy(None)

        self.assertTrue(result["requires_checkout"])
        charge.assert_not_called()
        checkout.assert_called_once()
        self.assertFalse(TicketGrant.objects.exists())

    def pending(self, session_id=None, payment_method="stripe", age=60):
        purchase = TicketPurchase.objects.create(
            member=self.member,
            package=self.package,
            quantity=10,
            amount=5000,
            payment_method=payment_method,
            stripe_checkout_session_id=session_id,
        )
        TicketPurchase.objects.filter(pk=purchase.pk).update(
            created_at=timezone.now() - timedelta(minutes=age)
        )
        return purchase

    def reconcile(self, session=None, intents=(), error=None):
        with patch(
            "stripe.checkout.Session.retrieve",
            return_value=session,
            side_effect=error,
        ), patch("stripe.PaymentIntent.search") as search:
            search.return_value.auto_paging_iter.return_value = list(intents)
            return reconcile_pending_ticket_purchases()

    def assert_status(self, purchase, status, grants):
        purchase.refresh_from_db()
        self.assertEqual(purchase.status, status)
        self.assertEqual(TicketGrant.objects.count(), grants)

    def test_reconcile_grants_a_paid_checkout_once(self):
        purchase = self.pending("cs_paid")
        session = {"payment_status": "paid", "payment_intent": "pi_paid"}

        self.assertEqual(self.reconcile(session)["paid"], 1)
        self.assertEqual(self.reconcile(session)["checked"], 0)

        self.assert_status(purchase, TicketPurchase.Status.PAID, 1)
        self.assertEqual(purchase.stripe_payment_intent_id, "pi_paid")

    def test_reconcile_cancels_an_expired_checkout(self):
        purchase = self.pending("cs_expired")

        self.reconcile({"payment_status": "unpaid", "status": "expired"})

        self.assert_status(purchase, TicketPurchase.Status.CANCELED, 0)

    def test_reconcile_waits_on_an_open_checkout_or_stripe_error(self):
        purchase = self.pending("cs_open")

        self.reconcile({"payment_status": "unpaid", "status": "open"})
        self.assert_status(purchase, TicketPurchase.Status.PENDING, 0)

        self.reconcile(error=stripe.error.APIConnectionError("down"))
        self.assert_status(purchase, TicketPurchase.Status.PENDING, 0)

    def test_reconcile_finds_a_saved_card_charge(self):
        purchase = self.pending()

        self.reconcile(intents=[SimpleNamespace(id="pi_saved", status="succeeded")])

        self.assert_status(purchase, TicketPurchase.Status.PAID, 1)

    def test_reconcile_waits_a_day_before_giving_up_on_a_charge(self):
        recent = self.pending()
        self.reconcile()
        self.assert_status(recent, TicketPurchase.Status.PENDING, 0)

        old = self.pending(age=25 * 60)
        self.reconcile()
        self.assert_status(old, TicketPurchase.Status.CANCELED, 0)

    def test_the_periodic_job_includes_tickets(self):
        self.pending(age=25 * 60)

        with patch("stripe.PaymentIntent.search") as search:
            search.return_value.auto_paging_iter.return_value = []
            result = reconcile_member_reservation_payments()

        self.assertEqual(result["tickets"]["canceled"], 1)

    def test_reconcile_skips_cash_and_recent_purchases(self):
        cash = self.pending(payment_method="cash")
        recent = self.pending(age=5)

        self.assertEqual(self.reconcile()["checked"], 0)

        self.assert_status(cash, TicketPurchase.Status.PENDING, 0)
        self.assert_status(recent, TicketPurchase.Status.PENDING, 0)
