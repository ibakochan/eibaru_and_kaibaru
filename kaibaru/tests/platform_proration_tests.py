from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from kaibaru.service_platform_subscription import (
    bucket_proration_lines,
    platform_prorations,
    quantity_change_key,
    refresh_platform_prorations,
    split_quantity_changes,
)


class QuantityProrationSplitTests(SimpleTestCase):
    def test_raise_is_prorated_and_cut_is_separate(self):
        existing = {
            "price_members": {"id": "si_members", "quantity": 10},
            "price_extra": {"id": "si_extra", "quantity": 2},
        }
        increases, decreases = split_quantity_changes(
            existing,
            ["price_members", "price_extra", "price_domain"],
            {"price_members": 40, "price_extra": 1, "price_domain": 1},
        )
        self.assertEqual(
            increases,
            [
                {"id": "si_members", "quantity": 40},
                {"price": "price_domain", "quantity": 1},
            ],
        )
        self.assertEqual(decreases, [{"id": "si_extra", "quantity": 1}])

    def test_matching_quantity_is_omitted(self):
        existing = {"price_members": {"id": "si_members", "quantity": 10}}
        increases, decreases = split_quantity_changes(
            existing,
            ["price_members"],
            {"price_members": 10},
        )
        self.assertEqual(increases, [])
        self.assertEqual(decreases, [])

    def test_removing_a_price_is_a_cut(self):
        existing = {"price_domain": {"id": "si_domain", "quantity": 1}}
        increases, decreases = split_quantity_changes(
            existing,
            ["price_domain"],
            {},
        )
        self.assertEqual(increases, [])
        self.assertEqual(decreases, [{"id": "si_domain", "deleted": True}])

    def test_same_change_keeps_the_same_idempotency_key(self):
        changes = [{"id": "si_members", "quantity": 40}]
        first = quantity_change_key("platform-mut-9-up", changes)
        second = quantity_change_key("platform-mut-9-up", changes)
        other = quantity_change_key(
            "platform-mut-9-up",
            [{"id": "si_members", "quantity": 41}],
        )
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertLessEqual(len(first), 255)


@override_settings(
    STRIPE_BASE_PRICE_ID="price_base",
    STRIPE_BASE_PRICE_ID_REDUCED="price_extra",
    STRIPE_MEMBER_PRICE_ID="price_member",
    STRIPE_MEMBER_PRICE_ID_REDUCED="price_member_reduced",
    STRIPE_CUSTOM_DOMAIN_PRICE_ID="price_domain",
    STRIPE_CUSTOM_DOMAIN_EXTRA_PRICE_ID="price_domain_extra",
)
class PendingProrationLineTests(SimpleTestCase):
    def test_prorations_are_split_by_price_and_netted(self):
        lines = [
            {"proration": True, "amount": 745, "price": {"id": "price_extra"}},
            {"proration": True, "amount": 40, "price": "price_member"},
            {"proration": True, "amount": 250, "price": {"id": "price_domain"}},
            {"proration": False, "amount": 2980, "price": {"id": "price_base"}},
            {"proration": True, "amount": -10, "price": "price_member"},
            {
                "amount": 20,
                "pricing": {"price_details": {"price": "price_member_reduced"}},
                "parent": {"subscription_item_details": {"proration": True}},
            },
        ]
        self.assertEqual(
            bucket_proration_lines(lines),
            {
                "prorated_clubs_yen": 745,
                "prorated_domains_yen": 250,
                "prorated_members_yen": 50,
                "prorated_yen": 1045,
            },
        )

    def test_unused_and_remaining_pairs_net_to_the_difference(self):
        # 10 -> 11 clubs: Stripe writes unused time on 10 and remaining time on 11.
        lines = [
            {"proration": True, "amount": -8197, "price": {"id": "price_extra"}},
            {"proration": True, "amount": 9017, "price": {"id": "price_extra"}},
            {"proration": True, "amount": -9017, "price": {"id": "price_extra"}},
            {"proration": True, "amount": 9017, "price": {"id": "price_extra"}},
        ]
        result = bucket_proration_lines(lines)
        self.assertEqual(result["prorated_clubs_yen"], 820)
        self.assertEqual(result["prorated_yen"], 820)

    def test_a_net_credit_is_floored_at_zero(self):
        lines = [
            {"proration": True, "amount": -500, "price": {"id": "price_extra"}},
            {"proration": True, "amount": 100, "price": {"id": "price_member"}},
        ]
        result = bucket_proration_lines(lines)
        self.assertEqual(result["prorated_clubs_yen"], 0)
        self.assertEqual(result["prorated_members_yen"], 100)
        self.assertEqual(result["prorated_yen"], 100)

    def test_no_proration_lines_are_zero(self):
        self.assertEqual(
            bucket_proration_lines([
                {"proration": False, "amount": 2980, "price": {"id": "price_base"}},
            ]),
            {
                "prorated_clubs_yen": 0,
                "prorated_domains_yen": 0,
                "prorated_members_yen": 0,
                "prorated_yen": 0,
            },
        )


def _saved_sub():
    return SimpleNamespace(
        id=1,
        stripe_subscription_id="sub_test",
        stripe_customer_id="cus_test",
        prorations_fetched_at=timezone.now(),
        prorated_clubs_yen=5552,
        prorated_domains_yen=0,
        prorated_members_yen=0,
        prorated_yen=5552,
        save=lambda **kwargs: None,
    )


class SavedProrationTests(SimpleTestCase):
    @patch("kaibaru.service_platform_subscription.pending_platform_prorations")
    def test_a_saved_total_is_reused(self, preview):
        amounts = platform_prorations(_saved_sub())
        preview.assert_not_called()
        self.assertEqual(amounts["prorated_clubs_yen"], 5552)
        self.assertEqual(amounts["prorated_yen"], 5552)

    @patch("kaibaru.service_platform_subscription.pending_platform_prorations")
    def test_the_first_read_saves_the_stripe_preview(self, preview):
        preview.return_value = {
            "prorated_clubs_yen": 5552,
            "prorated_domains_yen": 0,
            "prorated_members_yen": 0,
            "prorated_yen": 5552,
        }
        saved = {}
        sub = SimpleNamespace(
            id=1,
            stripe_subscription_id="sub_test",
            stripe_customer_id="cus_test",
            prorations_fetched_at=None,
            prorated_clubs_yen=0,
            prorated_domains_yen=0,
            prorated_members_yen=0,
            prorated_yen=0,
        )

        def remember(**kwargs):
            saved["fields"] = kwargs.get("update_fields")

        sub.save = remember
        amounts = platform_prorations(sub)
        preview.assert_called_once_with(sub)
        self.assertEqual(amounts["prorated_clubs_yen"], 5552)
        self.assertEqual(sub.prorated_yen, 5552)
        self.assertIsNotNone(sub.prorations_fetched_at)
        self.assertIn("prorations_fetched_at", saved["fields"])

    @patch("kaibaru.service_platform_subscription.pending_platform_prorations")
    def test_a_failed_refresh_is_read_again_next_time(self, preview):
        preview.return_value = None
        sub = _saved_sub()
        cleared = {}
        sub.save = lambda **kwargs: cleared.update(kwargs)
        amounts = refresh_platform_prorations(sub)
        self.assertEqual(amounts["prorated_clubs_yen"], 5552)
        self.assertIsNone(sub.prorations_fetched_at)
        self.assertEqual(cleared["update_fields"], ["prorations_fetched_at", "updated_at"])
