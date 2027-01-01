from types import SimpleNamespace
from unittest.mock import patch

from django.db.models.signals import post_save
from django.test import TestCase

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
from kaibaru.service_ticket_purchase import TicketPurchaseService
from kaibaru.signals import club_created_signal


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

    def buy(self, default_payment_method):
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
