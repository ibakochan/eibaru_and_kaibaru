from types import SimpleNamespace
from unittest.mock import patch

from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from accounts.models import CustomUser
from kaibaru.models import Club, MerchOrder
from kaibaru.service_cash_platform_fee import apply_cash_platform_fees_for_month
from kaibaru.signals import club_created_signal


class MerchPlatformFeeTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(
            lambda: post_save.connect(club_created_signal, sender=Club)
        )
        owner = CustomUser.objects.create_user(
            username="merchfeeowner",
            email="merchfee@example.com",
            password="pass123",
        )
        self.club = Club.objects.create(
            owner=owner,
            subdomain="merchfeeclub",
            stripe_customer_id="cus_test",
        )

    def order(self, amount, **fields):
        values = {
            "club": self.club,
            "item_name": "Tシャツ",
            "amount": amount,
            "payment_method": "cash",
            "status": MerchOrder.Status.PAID,
            "paid_at": timezone.now(),
            **fields,
        }
        return MerchOrder.objects.create(**values)

    def test_bills_received_pay_in_person_sales_once(self):
        received = self.order(6000)
        # Still waiting for the money, and a card sale Stripe already charged.
        waiting = self.order(3000, paid_at=None)
        card = self.order(2000, payment_method="stripe")
        month = timezone.localtime(received.paid_at)

        with patch("stripe.InvoiceItem.list") as listed, patch(
            "stripe.InvoiceItem.create"
        ) as create:
            listed.return_value = SimpleNamespace(data=[], has_more=False)
            apply_cash_platform_fees_for_month(month.year, month.month)
            apply_cash_platform_fees_for_month(month.year, month.month)

        create.assert_called_once()
        self.assertEqual(create.call_args.kwargs["amount"], 60)
        for order, billed in ((received, True), (waiting, False), (card, False)):
            order.refresh_from_db()
            self.assertEqual(order.platform_fee_applied, billed)
