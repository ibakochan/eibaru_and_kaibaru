from datetime import date, time, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import stripe
from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from accounts.models import CustomUser
from kaibaru.locks_and_reconciliation import MemberReservationPaymentReconciler
from kaibaru.models import (
    Club,
    Event,
    EventReservation,
    Lesson,
    MerchOrder,
    Reservation,
    StockItem,
)
from kaibaru.service_event import EventReservationPaymentReconciler
from kaibaru.service_merch import (
    MerchError,
    complete_paid_merch_checkout,
    place_order,
    reconcile_open_merch_orders,
)
from kaibaru.signals import club_created_signal

CARD = {"customer_id": "cus_test", "payment_method_id": "pm_test"}


def found(*intents):
    return SimpleNamespace(
        data=list(intents),
        auto_paging_iter=lambda: iter(intents),
    )


def succeeded(**metadata):
    return SimpleNamespace(
        id="pi_saved", status="succeeded", created=1, metadata=metadata
    )


class PaymentReconcileTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(
            lambda: post_save.connect(club_created_signal, sender=Club)
        )
        owner = CustomUser.objects.create_user(
            username="reconowner", email="reconowner@example.com", password="x"
        )
        self.buyer = CustomUser.objects.create_user(
            username="reconbuyer", email="reconbuyer@example.com", password="x"
        )
        self.club = Club.objects.create(
            owner=owner,
            subdomain="reconclub",
            stripe_account_id="acct_test",
            stripe_onboarding_completed=True,
            show_merch=True,
        )
        self.item = StockItem.objects.create(
            club=self.club,
            name="帯",
            quantity=5,
            quantity_for_sale=5,
            price=1000,
        )

    def aged(self, obj, minutes):
        when = timezone.now() - timedelta(minutes=minutes)
        type(obj).objects.filter(pk=obj.pk).update(created_at=when)
        return obj

    def order(self, age=60, **fields):
        return self.aged(
            MerchOrder.objects.create(
                club=self.club,
                item=self.item,
                user=self.buyer,
                item_name=self.item.name,
                unit_price=1000,
                amount=1000,
                payment_method="stripe",
                **fields,
            ),
            age,
        )

    def assert_order(self, order, status, canceled, stock):
        order.refresh_from_db()
        self.item.refresh_from_db()
        self.assertEqual((order.status, order.canceled), (status, canceled))
        self.assertEqual(self.item.quantity, stock)

    # Merch

    def test_merch_waits_a_day_before_giving_up_on_a_charge(self):
        recent = self.order()
        old = self.order(age=25 * 60)

        with patch("stripe.PaymentIntent.search", return_value=found()):
            reconcile_open_merch_orders()

        self.assert_order(recent, "unpaid", False, 5)
        self.assert_order(old, "unpaid", True, 5)

    def test_merch_finds_a_saved_card_charge(self):
        order = self.order()

        with patch("stripe.PaymentIntent.search", return_value=found(succeeded())):
            self.assertEqual(reconcile_open_merch_orders(), 1)

        self.assert_order(order, "paid", False, 4)

    def test_merch_is_left_alone_on_a_stripe_error(self):
        order = self.order(age=25 * 60, stripe_checkout_session_id="cs_test")

        with patch(
            "stripe.checkout.Session.retrieve",
            side_effect=stripe.error.APIConnectionError("down"),
        ):
            reconcile_open_merch_orders()

        self.assert_order(order, "unpaid", False, 5)

    def test_merch_late_payment_revives_a_canceled_order(self):
        order = self.order(canceled=True)

        complete_paid_merch_checkout(
            order_id=order.id,
            session_id="cs_test",
            payment_intent_id="pi_test",
            account_id="acct_other",
        )
        self.assert_order(order, "unpaid", True, 5)

        complete_paid_merch_checkout(
            order_id=order.id,
            session_id="cs_test",
            payment_intent_id="pi_test",
            account_id="acct_test",
        )
        self.assert_order(order, "paid", False, 4)

    def buy(self):
        return place_order(
            club=self.club,
            item_id=self.item.id,
            quantity=1,
            method="stripe",
            user=self.buyer,
            full_name="買う人",
            email="",
            origin="",
        )

    def test_merch_unknown_charge_never_charges_twice(self):
        with patch(
            "kaibaru.stripe_service.default_saved_card", return_value=CARD
        ), patch("stripe.PaymentIntent.create") as charge, patch(
            "stripe.PaymentIntent.search", return_value=found()
        ), patch("stripe.checkout.Session.create") as checkout:
            charge.side_effect = stripe.error.APIConnectionError("down")
            with self.assertRaises(MerchError):
                self.buy()

            charge.side_effect = None
            charge.return_value = SimpleNamespace(id="pi_once", status="succeeded")
            self.assertTrue(self.buy()["paid"])

        checkout.assert_not_called()
        keys = {call.kwargs["idempotency_key"] for call in charge.call_args_list}
        self.assertEqual(len(keys), 1)
        self.assert_order(MerchOrder.objects.get(), "paid", False, 4)

    # Lesson and event reservations

    def reservation(self, age=60, **fields):
        lesson = Lesson.objects.create(
            club=self.club,
            title="Yoga",
            weekday=1,
            start_time=time(10, 0),
            end_time=time(11, 0),
        )
        values = {
            "lesson": lesson,
            "club": self.club,
            "reservation_type": Reservation.ReservationType.MEMBER,
            "status": Reservation.Status.UNPAID,
            "payment_method": "stripe",
            "full_name": "予約",
            "email": "r@example.com",
            "amount": 1000,
            "reservation_date": date(2027, 3, 1),
            "reservation_key": f"key-{lesson.id}",
        }
        values.update(fields)
        return self.aged(Reservation.objects.create(**values), age)

    def reconcile_lesson(self, reservation, intents=()):
        with patch(
            "stripe.PaymentIntent.search", return_value=found(*intents)
        ), patch("stripe.checkout.Session.list", return_value=found()):
            return MemberReservationPaymentReconciler.reconcile_reservation(
                reservation_id=reservation.id
            )

    def test_member_booking_waits_a_day_before_deleting(self):
        recent = self.reservation()
        old = self.reservation(age=25 * 60)

        self.assertEqual(self.reconcile_lesson(recent), "waiting")
        self.assertEqual(self.reconcile_lesson(old), "deleted")

    def test_visitor_saved_card_group_is_recovered(self):
        kind = Reservation.ReservationType.VISITOR
        first = self.reservation(reservation_type=kind, start_token="group")
        second = self.reservation(reservation_type=kind, start_token="group")
        charge = succeeded(
            reservation_id=str(first.id),
            reservation_ids=f"{first.id},{second.id}",
        )

        self.assertEqual(self.reconcile_lesson(first, [charge]), "paid")
        self.assertEqual(self.reconcile_lesson(second, [charge]), "paid")

    def test_visitor_event_saved_card_is_recovered(self):
        event = Event.objects.create(
            club=self.club,
            section_id=1,
            title="大会",
            starts_at=timezone.now() + timedelta(days=30),
        )
        reservation = self.aged(
            EventReservation.objects.create(
                event=event,
                club=self.club,
                reservation_type=EventReservation.ReservationType.VISITOR,
                status=EventReservation.Status.UNPAID,
                payment_method="stripe",
                full_name="予約",
                email="r@example.com",
                amount=1000,
                reservation_key="event-key",
            ),
            60,
        )

        with patch(
            "stripe.PaymentIntent.search", return_value=found(succeeded())
        ), patch("stripe.checkout.Session.list", return_value=found()):
            result = EventReservationPaymentReconciler.reconcile_reservation(
                reservation_id=reservation.id
            )

        self.assertEqual(result, "paid")
