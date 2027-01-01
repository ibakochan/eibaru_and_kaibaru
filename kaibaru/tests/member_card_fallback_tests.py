from datetime import date, time, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import stripe
from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from accounts.models import CustomUser
from kaibaru.models import (
    Club,
    Event,
    EventPrice,
    Lesson,
    Member,
    ReservationPrice,
    StripeCustomer,
)
from kaibaru.service_event import EventReservationService
from kaibaru.service_reservation import MemberReservationService
from kaibaru.signals import club_created_signal

CARD = {"customer_id": "cus_test", "payment_method_id": "pm_test"}


class MemberCardFallbackTests(TestCase):
    """A refused saved card opens Checkout instead of failing."""

    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(
            lambda: post_save.connect(club_created_signal, sender=Club)
        )
        owner = CustomUser.objects.create_user(
            username="fallbackowner", email="fallbackowner@example.com", password="x"
        )
        buyer = CustomUser.objects.create_user(
            username="fallbackbuyer", email="fallbackbuyer@example.com", password="x"
        )
        self.club = Club.objects.create(
            owner=owner,
            subdomain="fallbackclub",
            stripe_account_id="acct_test",
            stripe_onboarding_completed=True,
            page_content={"sections": {"1": {"id": 1, "type": "member"}}},
        )
        self.member = Member.objects.create(
            owner=buyer,
            user=buyer,
            club=self.club,
            full_name="会員",
            birth_date=date(1990, 1, 1),
        )
        StripeCustomer.objects.create(
            user=buyer, club=self.club, stripe_customer_id="cus_test"
        )
        self.used = {}

    def stripe_mocks(self):
        """Stripe that refuses a reused key, like the real one."""

        def create(endpoint):
            def call(**kwargs):
                key = kwargs["idempotency_key"]
                if self.used.setdefault(key, endpoint) != endpoint:
                    raise stripe.error.IdempotencyError("key reused")
                if endpoint == "intent":
                    raise stripe.error.CardError(
                        "Your card has expired.", "exp_month", "expired_card"
                    )
                return SimpleNamespace(id="cs_test", url="https://checkout.test")

            return call

        return (
            patch("kaibaru.stripe_service.default_saved_card", return_value=CARD),
            patch("stripe.PaymentIntent.create", side_effect=create("intent")),
            patch("stripe.checkout.Session.create", side_effect=create("session")),
            patch(
                "kaibaru.service_reservation.get_or_create_stripe_customer",
                return_value=SimpleNamespace(stripe_customer_id="cus_test"),
            ),
            patch(
                "kaibaru.service_event.get_or_create_stripe_customer",
                return_value=SimpleNamespace(stripe_customer_id="cus_test"),
            ),
            patch("stripe.Customer.retrieve", return_value={"deleted": False}),
        )

    def test_lesson_booking_falls_back_to_checkout(self):
        lesson = Lesson.objects.create(
            club=self.club,
            section_id=1,
            title="Yoga",
            weekday=1,
            start_time=time(10, 0),
            end_time=time(11, 0),
            reservation_only=True,
        )
        ReservationPrice.objects.create(
            club=self.club, name="会員", amount=1000, audience="member"
        )
        day = timezone.localdate() + timedelta(days=7)
        day += timedelta(days=(1 - day.weekday()) % 7)

        mocks = self.stripe_mocks()
        for mock in mocks:
            mock.start()
            self.addCleanup(mock.stop)
        result = MemberReservationService.create_reservation(
            club=self.club,
            lesson=lesson,
            member=self.member,
            reservation_date=day,
            payment_method="stripe",
        )

        self.assertEqual(result["checkout_url"], "https://checkout.test")

    def test_event_booking_falls_back_to_checkout(self):
        event = Event.objects.create(
            club=self.club,
            section_id=1,
            title="大会",
            starts_at=timezone.now() + timedelta(days=30),
        )
        price = EventPrice.objects.create(event=event, name="会員", amount=1000)

        mocks = self.stripe_mocks()
        for mock in mocks:
            mock.start()
            self.addCleanup(mock.stop)
        result = EventReservationService.create_member_reservation(
            event=event,
            member=self.member,
            price_id=price.id,
            payment_method="stripe",
        )

        self.assertEqual(result["checkout_url"], "https://checkout.test")
