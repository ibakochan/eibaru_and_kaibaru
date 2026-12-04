"""Stripe customer lookup and the saved default card."""
import json
from types import SimpleNamespace
from unittest import mock

import stripe
from django.db.models.signals import post_save
from django.test import TestCase
from django.utils import timezone

from accounts.models import CustomUser
from kaibaru.models import Club, StripeCustomer
from kaibaru.signals import club_created_signal
from kaibaru.stripe_service import (
    get_or_create_stripe_customer,
    save_default_card_from_checkout,
    saved_card_checkout_options,
)

ACCOUNT = "acct_test"


def stripe_object(**fields):
    """A Stripe-like object that supports both .attr and .get()."""

    class Obj(dict):
        __getattr__ = dict.get

    return Obj(fields)


class GetOrCreateStripeCustomerTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(lambda: post_save.connect(club_created_signal, sender=Club))
        self.owner = CustomUser.objects.create_user(
            username="custowner", email="cust@example.com", password="pass123"
        )
        self.club = Club.objects.create(
            subdomain="custclub",
            owner=self.owner,
            expiration_date=timezone.now(),
            page_content=json.dumps({"sections": {}}),
            stripe_account_id=ACCOUNT,
        )

    def patch_stripe(self, *, retrieve=None, search=None, create=None):
        patches = {
            "retrieve": mock.patch(
                "kaibaru.stripe_service.stripe.Customer.retrieve",
                **({"side_effect": retrieve} if retrieve else {}),
            ),
            "search": mock.patch(
                "kaibaru.stripe_service.stripe.Customer.search",
                **({"side_effect": search} if search else {}),
            ),
            "create": mock.patch(
                "kaibaru.stripe_service.stripe.Customer.create",
                **({"side_effect": create} if create else {}),
            ),
        }
        started = {}
        for name, patcher in patches.items():
            started[name] = patcher.start()
            self.addCleanup(patcher.stop)
        return started

    def found(self, *customers):
        return SimpleNamespace(data=list(customers))

    def test_empty_row_relinks_the_customer_found_by_metadata(self):
        mocks = self.patch_stripe()
        mocks["search"].return_value = self.found(
            stripe_object(id="cus_existing")
        )

        obj = get_or_create_stripe_customer(self.owner, self.club)

        self.assertEqual(obj.stripe_customer_id, "cus_existing")
        mocks["create"].assert_not_called()
        query = mocks["search"].call_args.kwargs["query"]
        self.assertIn(f"metadata['user_id']:'{self.owner.id}'", query)
        self.assertIn(f"metadata['club_id']:'{self.club.id}'", query)
        self.assertEqual(
            mocks["search"].call_args.kwargs["stripe_account"], ACCOUNT
        )

    def pick_among(self, customers, subscribed):
        """Run the lookup with several matches; `subscribed` holds ids."""
        mocks = self.patch_stripe()
        mocks["search"].return_value = self.found(*customers)
        patcher = mock.patch(
            "kaibaru.stripe_service.stripe.Subscription.list",
            side_effect=lambda customer, **kw: SimpleNamespace(
                data=[object()] if customer in subscribed else []
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return get_or_create_stripe_customer(self.owner, self.club), mocks

    def test_several_matches_prefer_the_one_with_a_subscription(self):
        obj, mocks = self.pick_among(
            [
                stripe_object(id="cus_old", created=100),
                stripe_object(id="cus_subscribed", created=300),
                stripe_object(id="cus_newest", created=500),
            ],
            subscribed={"cus_subscribed"},
        )

        self.assertEqual(obj.stripe_customer_id, "cus_subscribed")
        mocks["create"].assert_not_called()

    def test_several_matches_without_a_subscription_take_the_oldest(self):
        obj, _ = self.pick_among(
            [
                stripe_object(id="cus_newer", created=300),
                stripe_object(id="cus_oldest", created=100),
                stripe_object(id="cus_newest", created=500),
            ],
            subscribed=set(),
        )

        self.assertEqual(obj.stripe_customer_id, "cus_oldest")

    def test_several_subscribed_matches_take_the_oldest_of_them(self):
        obj, _ = self.pick_among(
            [
                stripe_object(id="cus_oldest", created=100),
                stripe_object(id="cus_sub_new", created=500),
                stripe_object(id="cus_sub_old", created=300),
            ],
            subscribed={"cus_sub_new", "cus_sub_old"},
        )

        self.assertEqual(obj.stripe_customer_id, "cus_sub_old")

    def test_deleted_matches_never_win(self):
        obj, _ = self.pick_among(
            [
                stripe_object(id="cus_deleted", created=100, deleted=True),
                stripe_object(id="cus_live", created=300),
                stripe_object(id="cus_live_too", created=400),
            ],
            subscribed=set(),
        )

        self.assertEqual(obj.stripe_customer_id, "cus_live")

    def test_empty_row_creates_a_customer_when_nothing_is_found(self):
        mocks = self.patch_stripe()
        mocks["search"].return_value = self.found()
        mocks["create"].return_value = stripe_object(id="cus_new")

        obj = get_or_create_stripe_customer(self.owner, self.club)

        self.assertEqual(obj.stripe_customer_id, "cus_new")
        self.assertEqual(
            mocks["create"].call_args.kwargs["idempotency_key"],
            f"create_customer_{self.owner.id}_{self.club.id}",
        )

    def test_a_failed_search_falls_back_to_creating(self):
        mocks = self.patch_stripe(
            search=stripe.error.APIConnectionError("search is down")
        )
        mocks["create"].return_value = stripe_object(id="cus_new")

        obj = get_or_create_stripe_customer(self.owner, self.club)

        self.assertEqual(obj.stripe_customer_id, "cus_new")

    def test_a_missing_customer_is_replaced_by_the_one_found_by_metadata(self):
        StripeCustomer.objects.create(
            user=self.owner, club=self.club, stripe_customer_id="cus_typo"
        )
        mocks = self.patch_stripe(
            retrieve=stripe.error.InvalidRequestError(
                "No such customer", "id", code="resource_missing"
            )
        )
        mocks["search"].return_value = self.found(
            stripe_object(id="cus_real")
        )

        obj = get_or_create_stripe_customer(self.owner, self.club)

        self.assertEqual(obj.stripe_customer_id, "cus_real")
        mocks["create"].assert_not_called()

    def test_a_deleted_customer_is_skipped_by_the_lookup(self):
        StripeCustomer.objects.create(
            user=self.owner, club=self.club, stripe_customer_id="cus_gone"
        )
        mocks = self.patch_stripe()
        mocks["retrieve"].return_value = stripe_object(
            id="cus_gone", deleted=True
        )
        mocks["search"].return_value = self.found(
            stripe_object(id="cus_gone", deleted=True)
        )
        mocks["create"].return_value = stripe_object(id="cus_fresh")

        obj = get_or_create_stripe_customer(self.owner, self.club)

        self.assertEqual(obj.stripe_customer_id, "cus_fresh")

    def test_a_replacement_uses_its_own_idempotency_key(self):
        StripeCustomer.objects.create(
            user=self.owner, club=self.club, stripe_customer_id="cus_gone"
        )
        mocks = self.patch_stripe()
        mocks["retrieve"].return_value = stripe_object(
            id="cus_gone", deleted=True
        )
        mocks["search"].return_value = self.found()
        mocks["create"].return_value = stripe_object(id="cus_fresh")

        get_or_create_stripe_customer(self.owner, self.club)

        self.assertEqual(
            mocks["create"].call_args.kwargs["idempotency_key"],
            f"create_customer_{self.owner.id}_{self.club.id}_after_cus_gone",
        )

    def test_a_valid_customer_is_returned_without_a_lookup(self):
        StripeCustomer.objects.create(
            user=self.owner, club=self.club, stripe_customer_id="cus_ok"
        )
        mocks = self.patch_stripe()
        mocks["retrieve"].return_value = stripe_object(id="cus_ok")

        obj = get_or_create_stripe_customer(self.owner, self.club)

        self.assertEqual(obj.stripe_customer_id, "cus_ok")
        mocks["search"].assert_not_called()
        mocks["create"].assert_not_called()

    def test_other_stripe_errors_are_not_treated_as_missing(self):
        StripeCustomer.objects.create(
            user=self.owner, club=self.club, stripe_customer_id="cus_ok"
        )
        mocks = self.patch_stripe(
            retrieve=stripe.error.InvalidRequestError(
                "Bad request", "id", code="parameter_invalid_empty"
            )
        )

        with self.assertRaises(stripe.error.InvalidRequestError):
            get_or_create_stripe_customer(self.owner, self.club)

        mocks["create"].assert_not_called()


class SavedCardCheckoutOptionTests(TestCase):
    def test_the_checkbox_needs_a_customer(self):
        self.assertEqual(saved_card_checkout_options(None), {})
        self.assertEqual(saved_card_checkout_options(""), {})

    def test_the_checkbox_is_enabled_for_a_customer(self):
        self.assertEqual(
            saved_card_checkout_options("cus_1"),
            {"saved_payment_method_options": {"payment_method_save": "enabled"}},
        )


class SaveDefaultCardTests(TestCase):
    def setUp(self):
        for name, patcher in {
            "subscription": mock.patch(
                "kaibaru.stripe_service.stripe.Subscription.retrieve"
            ),
            "intent": mock.patch(
                "kaibaru.stripe_service.stripe.PaymentIntent.retrieve"
            ),
            "list": mock.patch(
                "kaibaru.stripe_service.stripe.PaymentMethod.list"
            ),
            "modify": mock.patch(
                "kaibaru.stripe_service.stripe.Customer.modify"
            ),
        }.items():
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def default_set_to(self, payment_method_id):
        self.modify.assert_called_once_with(
            "cus_1",
            invoice_settings={"default_payment_method": payment_method_id},
            stripe_account=ACCOUNT,
        )

    def test_a_subscription_card_becomes_the_default(self):
        self.subscription.return_value = stripe_object(
            default_payment_method="pm_sub"
        )

        result = save_default_card_from_checkout(
            {"customer": "cus_1", "mode": "subscription", "subscription": "sub_1"},
            stripe_account=ACCOUNT,
        )

        self.assertEqual(result, "pm_sub")
        self.default_set_to("pm_sub")

    def test_a_subscription_without_a_default_uses_the_newest_saved_card(self):
        self.subscription.return_value = stripe_object(default_payment_method=None)
        self.list.return_value = SimpleNamespace(
            data=[stripe_object(id="pm_newest")]
        )

        save_default_card_from_checkout(
            {"customer": "cus_1", "mode": "subscription", "subscription": "sub_1"},
            stripe_account=ACCOUNT,
        )

        self.default_set_to("pm_newest")

    def test_a_card_saved_with_the_checkbox_becomes_the_default(self):
        self.intent.return_value = stripe_object(
            payment_method=stripe_object(
                id="pm_saved", customer="cus_1", allow_redisplay="always"
            )
        )

        result = save_default_card_from_checkout(
            {
                "customer": "cus_1",
                "mode": "payment",
                "payment_status": "paid",
                "payment_intent": "pi_1",
            },
            stripe_account=ACCOUNT,
        )

        self.assertEqual(result, "pm_saved")
        self.default_set_to("pm_saved")

    def test_a_card_that_was_not_saved_stays_out_of_the_customer(self):
        self.intent.return_value = stripe_object(
            payment_method=stripe_object(
                id="pm_once", customer=None, allow_redisplay="unspecified"
            )
        )

        result = save_default_card_from_checkout(
            {
                "customer": "cus_1",
                "mode": "payment",
                "payment_status": "paid",
                "payment_intent": "pi_1",
            },
            stripe_account=ACCOUNT,
        )

        self.assertIsNone(result)
        self.modify.assert_not_called()

    def test_an_unpaid_payment_changes_nothing(self):
        result = save_default_card_from_checkout(
            {
                "customer": "cus_1",
                "mode": "payment",
                "payment_status": "unpaid",
                "payment_intent": "pi_1",
            },
            stripe_account=ACCOUNT,
        )

        self.assertIsNone(result)
        self.intent.assert_not_called()
        self.modify.assert_not_called()

    def test_a_guest_checkout_without_a_customer_changes_nothing(self):
        result = save_default_card_from_checkout(
            {"mode": "payment", "payment_status": "paid", "payment_intent": "pi_1"},
            stripe_account=ACCOUNT,
        )

        self.assertIsNone(result)
        self.modify.assert_not_called()
