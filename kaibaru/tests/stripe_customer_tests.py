"""Stripe customer lookup and the saved default card."""
import json
from types import SimpleNamespace
from unittest import mock

import stripe
from django.db.models.signals import post_save
from django.test import TestCase
from rest_framework.test import APIClient
from django.utils import timezone

from accounts.models import CustomUser
from kaibaru.models import Club, StripeCustomer
from kaibaru.signals import club_created_signal
from kaibaru.stripe_service import (
    charge_default_card,
    default_saved_card,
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


class SavedCardTests(TestCase):
    def setUp(self):
        post_save.disconnect(club_created_signal, sender=Club)
        self.addCleanup(lambda: post_save.connect(club_created_signal, sender=Club))
        self.owner = CustomUser.objects.create_user(
            username="cardowner", email="cardowner@example.com", password="pass123"
        )
        self.buyer = CustomUser.objects.create_user(
            username="cardbuyer", email="cardbuyer@example.com", password="pass123"
        )
        self.club = Club.objects.create(
            subdomain="cardclub",
            owner=self.owner,
            expiration_date=timezone.now(),
            page_content=json.dumps({"sections": {}}),
            stripe_account_id=ACCOUNT,
        )

    def link_customer(self):
        StripeCustomer.objects.create(
            user=self.buyer, club=self.club, stripe_customer_id="cus_buyer"
        )

    def customer_with_default(self, payment_method):
        return stripe_object(
            id="cus_buyer",
            invoice_settings=stripe_object(default_payment_method=payment_method),
        )

    def visa(self):
        return stripe_object(
            id="pm_visa",
            type="card",
            card=stripe_object(brand="visa", last4="4242"),
        )

    def patch(self, target, **kwargs):
        patcher = mock.patch(f"kaibaru.stripe_service.stripe.{target}", **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def test_the_default_card_is_read_from_the_customer(self):
        self.link_customer()
        retrieve = self.patch("Customer.retrieve")
        retrieve.return_value = self.customer_with_default(self.visa())

        card = default_saved_card(self.buyer, self.club)

        self.assertEqual(
            card,
            {
                "customer_id": "cus_buyer",
                "payment_method_id": "pm_visa",
                "brand": "visa",
                "last4": "4242",
            },
        )
        self.assertEqual(retrieve.call_args.kwargs["stripe_account"], ACCOUNT)

    def test_a_default_given_as_an_id_is_fetched(self):
        self.link_customer()
        self.patch("Customer.retrieve").return_value = self.customer_with_default(
            "pm_visa"
        )
        retrieve_method = self.patch("PaymentMethod.retrieve")
        retrieve_method.return_value = self.visa()

        card = default_saved_card(self.buyer, self.club)

        self.assertEqual(card["last4"], "4242")
        retrieve_method.assert_called_once()

    def test_no_default_means_no_card(self):
        self.link_customer()
        self.patch("Customer.retrieve").return_value = self.customer_with_default(None)

        self.assertIsNone(default_saved_card(self.buyer, self.club))

    def test_no_customer_row_means_no_card_and_no_stripe_call(self):
        retrieve = self.patch("Customer.retrieve")

        self.assertIsNone(default_saved_card(self.buyer, self.club))
        retrieve.assert_not_called()

    def test_a_guest_has_no_card(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertIsNone(default_saved_card(AnonymousUser(), self.club))
        self.assertIsNone(default_saved_card(None, self.club))

    def test_a_failed_lookup_means_no_card(self):
        self.link_customer()
        self.patch(
            "Customer.retrieve",
            side_effect=stripe.error.APIConnectionError("down"),
        )

        self.assertIsNone(default_saved_card(self.buyer, self.club))

    def charge(self, **overrides):
        kwargs = dict(
            amount=3000,
            metadata={"kind": "test"},
            idempotency_key="key_1",
        )
        kwargs.update(overrides)
        return charge_default_card(self.buyer, self.club, **kwargs)

    def test_the_default_card_is_charged_off_session(self):
        self.link_customer()
        self.patch("Customer.retrieve").return_value = self.customer_with_default(
            self.visa()
        )
        create = self.patch("PaymentIntent.create")
        create.return_value = stripe_object(id="pi_1", status="succeeded")

        intent = self.charge()

        self.assertEqual(intent.id, "pi_1")
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["customer"], "cus_buyer")
        self.assertEqual(kwargs["payment_method"], "pm_visa")
        self.assertTrue(kwargs["off_session"])
        self.assertTrue(kwargs["confirm"])
        self.assertEqual(kwargs["amount"], 3000)
        self.assertEqual(kwargs["stripe_account"], ACCOUNT)
        self.assertEqual(kwargs["idempotency_key"], "key_1")

    def test_a_declined_card_returns_none_for_checkout(self):
        self.link_customer()
        self.patch("Customer.retrieve").return_value = self.customer_with_default(
            self.visa()
        )
        self.patch(
            "PaymentIntent.create",
            side_effect=stripe.error.CardError("declined", "card", "card_declined"),
        )

        self.assertIsNone(self.charge())

    def test_a_payment_that_needs_more_steps_returns_none(self):
        self.link_customer()
        self.patch("Customer.retrieve").return_value = self.customer_with_default(
            self.visa()
        )
        self.patch("PaymentIntent.create").return_value = stripe_object(
            id="pi_1", status="requires_action"
        )

        self.assertIsNone(self.charge())

    def test_other_stripe_errors_are_raised_so_nobody_is_charged_twice(self):
        self.link_customer()
        self.patch("Customer.retrieve").return_value = self.customer_with_default(
            self.visa()
        )
        self.patch(
            "PaymentIntent.create",
            side_effect=stripe.error.APIConnectionError("timeout"),
        )

        with self.assertRaises(stripe.error.APIConnectionError):
            self.charge()

    def test_without_a_card_nothing_is_charged(self):
        create = self.patch("PaymentIntent.create")

        self.assertIsNone(self.charge())
        create.assert_not_called()

    def test_the_endpoint_returns_only_the_brand_and_last_four(self):
        self.link_customer()
        self.patch("Customer.retrieve").return_value = self.customer_with_default(
            self.visa()
        )
        client = APIClient()
        client.force_authenticate(self.buyer)

        response = client.get("/api/clubs/by-subdomain/cardclub/saved-card/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"card": {"brand": "visa", "last4": "4242"}}
        )

    def test_the_endpoint_returns_null_for_a_guest(self):
        response = APIClient().get("/api/clubs/by-subdomain/cardclub/saved-card/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"card": None})
