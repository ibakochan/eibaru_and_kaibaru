from types import SimpleNamespace
from unittest import mock

from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase

from kaibaru import link_access
from kaibaru.link_access import handle_start


class StartError(Exception):
    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.message = message
        self.retryable = retryable


class FakeService:
    def __init__(self, owner_id=None, state=None, result=None, error=None):
        self.owner_id = owner_id
        self.club = SimpleNamespace(stripe_account_id="acct_1")
        self.state = state or {
            "mode": "ready",
            "english": False,
            "is_free": False,
            "is_cash": False,
            "club_name": "Club",
            "continue_label": "支払いへ進む",
        }
        self.result = result or {"redirect_url": "https://stripe.test/pay"}
        self.error = error
        self.begin_calls = []

    def booker(self, token):
        return self.owner_id, self.club

    def preview(self, token):
        return dict(self.state)

    def begin(self, token, **kwargs):
        self.begin_calls.append(kwargs)
        if self.error:
            raise self.error
        return self.result


def make_request(method="get", user_id=None):
    factory = RequestFactory()
    request = getattr(factory, method)("/start_reservation/abc/")
    request.user = SimpleNamespace(
        is_authenticated=user_id is not None, id=user_id
    )
    return request


def render_page(request, state, status=200):
    return SimpleNamespace(state=state, status_code=status, url=None)


def run(request, service, supports_card=True):
    return handle_start(
        request,
        "abc",
        service=service,
        error_cls=StartError,
        render_page=render_page,
        supports_card=supports_card,
    )


VISA = {
    "customer_id": "cus_1",
    "payment_method_id": "pm_1",
    "brand": "visa",
    "last4": "4242",
}


class LoginGateTests(SimpleTestCase):
    def test_guest_booking_needs_no_login(self):
        service = FakeService(owner_id=None)

        with mock.patch.object(link_access, "default_saved_card") as lookup:
            got = run(make_request("get"), service)
            run(make_request("post"), service)

        lookup.assert_not_called()
        self.assertEqual(got.state["mode"], "ready")
        self.assertEqual(service.begin_calls, [{"charge_user": None}])

    def test_logged_out_opener_is_sent_to_login(self):
        service = FakeService(owner_id=7)

        got = run(make_request("get"), service)

        self.assertEqual(got.state["mode"], "login")
        self.assertEqual(got.state["login_reason"], "login")
        self.assertIn(
            "start_google_login/?next=", got.state["login_google_url"]
        )
        self.assertIn(
            "start_reservation%2Fabc%2F", got.state["login_google_url"]
        )

    def test_logged_out_post_is_refused_without_starting_payment(self):
        service = FakeService(owner_id=7)

        got = run(make_request("post"), service)

        self.assertEqual(got.status_code, 403)
        self.assertEqual(got.state["mode"], "login")
        self.assertEqual(service.begin_calls, [])

    def test_other_account_is_told_it_is_not_the_booker(self):
        service = FakeService(owner_id=7)

        got = run(make_request("get", user_id=8), service)
        self.assertEqual(got.state["mode"], "login")
        self.assertEqual(got.state["login_reason"], "wrong_account")
        self.assertIn("作成したユーザーではありません", got.state["login_message"])

        got = run(make_request("post", user_id=8), service)
        self.assertEqual(got.status_code, 403)
        self.assertEqual(service.begin_calls, [])

    def test_other_account_never_looks_up_a_card(self):
        service = FakeService(owner_id=7)

        with mock.patch.object(link_access, "default_saved_card") as lookup:
            run(make_request("get", user_id=8), service)

        lookup.assert_not_called()

    def test_finished_booking_is_shown_without_login(self):
        service = FakeService(owner_id=7, state={"mode": "done"})

        got = run(make_request("get"), service)
        self.assertEqual(got.state["mode"], "done")

        got = run(make_request("post"), service)
        self.assertEqual(got.state["mode"], "done")
        self.assertEqual(service.begin_calls, [])

    def test_english_messages(self):
        service = FakeService(
            owner_id=7,
            state={"mode": "ready", "english": True},
        )

        got = run(make_request("get"), service)
        self.assertIn("Log in", got.state["login_message"])

        got = run(make_request("get", user_id=8), service)
        self.assertIn("not the user who made", got.state["login_message"])


class SavedCardLinkTests(SimpleTestCase):
    def test_booker_with_card_sees_pay_now(self):
        service = FakeService(owner_id=7)

        with mock.patch.object(
            link_access, "default_saved_card", return_value=VISA
        ):
            got = run(make_request("get", user_id=7), service)

        self.assertEqual(got.state["mode"], "ready")
        self.assertEqual(
            got.state["saved_card"]["label"], "Visa •••• 4242で今すぐ支払う"
        )

    def test_english_label(self):
        service = FakeService(
            owner_id=7,
            state={"mode": "ready", "english": True},
        )

        with mock.patch.object(
            link_access, "default_saved_card", return_value=VISA
        ):
            got = run(make_request("get", user_id=7), service)

        self.assertEqual(
            got.state["saved_card"]["label"], "Pay now with Visa •••• 4242"
        )

    def test_booker_without_card_sees_normal_button(self):
        service = FakeService(owner_id=7)

        with mock.patch.object(
            link_access, "default_saved_card", return_value=None
        ):
            got = run(make_request("get", user_id=7), service)

        self.assertNotIn("saved_card", got.state)

    def test_free_and_cash_never_look_up_a_card(self):
        for flag in ("is_free", "is_cash"):
            service = FakeService(
                owner_id=7,
                state={"mode": "ready", "english": False, flag: True},
            )

            with mock.patch.object(
                link_access, "default_saved_card"
            ) as lookup:
                got = run(make_request("get", user_id=7), service)

            lookup.assert_not_called()
            self.assertNotIn("saved_card", got.state)

    def test_post_passes_the_booker_as_charge_user(self):
        service = FakeService(owner_id=7)
        request = make_request("post", user_id=7)

        run(request, service)

        self.assertEqual(service.begin_calls, [{"charge_user": request.user}])

    def test_card_payment_shows_the_booking_as_confirmed(self):
        service = FakeService(owner_id=7, result={"mode": "done"})

        got = run(make_request("post", user_id=7), service)

        self.assertEqual(got.state["mode"], "done")
        self.assertEqual(got.state["club_name"], "Club")

    def test_redirect_to_checkout_when_card_is_not_used(self):
        service = FakeService(owner_id=7)

        got = run(make_request("post", user_id=7), service)

        self.assertEqual(got.status_code, 302)
        self.assertEqual(got.url, "https://stripe.test/pay")

    def test_salon_links_pass_no_charge_user_and_show_no_card(self):
        service = FakeService(owner_id=7)

        with mock.patch.object(link_access, "default_saved_card") as lookup:
            got = run(
                make_request("get", user_id=7), service, supports_card=False
            )
            run(make_request("post", user_id=7), service, supports_card=False)

        lookup.assert_not_called()
        self.assertNotIn("saved_card", got.state)
        self.assertEqual(service.begin_calls, [{}])

    def test_retryable_error_keeps_the_page_ready(self):
        service = FakeService(
            owner_id=7, error=StartError("later", retryable=True)
        )

        with mock.patch.object(
            link_access, "default_saved_card", return_value=VISA
        ):
            got = run(make_request("post", user_id=7), service)

        self.assertEqual(got.status_code, 400)
        self.assertEqual(got.state["mode"], "ready")
        self.assertEqual(got.state["message"], "later")


class ClubHostTests(SimpleTestCase):
    def club(self, **fields):
        return SimpleNamespace(
            subdomain="credit",
            custom_domain="",
            custom_domain_status="",
            **fields,
        )

    def test_subdomain_without_custom_domain(self):
        from kaibaru.custom_domain_hosts import club_public_host

        self.assertEqual(club_public_host(self.club()), "credit.kaibaru.jp")

    def test_pending_custom_domain_stays_on_subdomain(self):
        from kaibaru.custom_domain_hosts import club_public_host

        club = self.club()
        club.custom_domain = "credit.example.com"
        club.custom_domain_status = "pending"

        self.assertEqual(club_public_host(club), "credit.kaibaru.jp")

    def test_active_custom_domain_is_used(self):
        from kaibaru.custom_domain_hosts import club_public_host

        club = self.club()
        club.custom_domain = "Credit.Example.com."
        club.custom_domain_status = "active"

        self.assertEqual(club_public_host(club), "credit.example.com")


class CardOnboardingTests(SimpleTestCase):
    def test_account_id_alone_is_pay_at_the_club(self):
        from kaibaru.cash_reservations import allowed_payment_methods

        club = SimpleNamespace(
            stripe_account_id="acct_1",
            stripe_onboarding_completed=False,
        )

        self.assertEqual(allowed_payment_methods(club, "stripe"), {"cash"})

    def test_finished_onboarding_keeps_card(self):
        from kaibaru.cash_reservations import allowed_payment_methods

        club = SimpleNamespace(
            stripe_account_id="acct_1",
            stripe_onboarding_completed=True,
        )

        self.assertEqual(allowed_payment_methods(club, "stripe"), {"stripe"})
        self.assertEqual(
            allowed_payment_methods(club, "both"), {"stripe", "cash"}
        )


class EnglishMessageTests(SimpleTestCase):
    def test_known_start_page_messages_read_naturally(self):
        from kaibaru.shown import shown

        self.assertEqual(
            shown(True, "このレッスンは満員です。"), "This class is full."
        )
        self.assertEqual(
            shown(True, "このクラブではオンライン決済が設定されていません。"),
            "This club hasn't set up online payments.",
        )

    def test_messages_with_numbers(self):
        from kaibaru.shown import shown

        self.assertEqual(
            shown(True, "予約できるのは本日より3日先までです。"),
            "You can book up to 3 days ahead.",
        )
        self.assertEqual(
            shown(
                True,
                "このレッスンの一般予約は2件までです。上限に達しています。",
            ),
            "You've reached the limit of 2 drop-in bookings for this class.",
        )

    def test_japanese_pages_keep_the_original(self):
        from kaibaru.shown import shown

        self.assertEqual(
            shown(False, "このレッスンは満員です。"), "このレッスンは満員です。"
        )


class StartTemplateTests(SimpleTestCase):
    templates = (
        "kaibaru/reservation_start.html",
        "kaibaru/event_start.html",
        "kaibaru/service_start.html",
    )

    def base(self, **extra):
        return {
            "club_name": "Club",
            "english": False,
            "total_amount": 1000,
            "home_url": "https://club.kaibaru.jp/",
            "continue_label": "支払いへ進む",
            "people": [],
            **extra,
        }

    def test_login_page_has_form_forgot_password_and_google(self):
        for name in self.templates:
            html = render_to_string(
                name,
                self.base(
                    mode="login",
                    login_message="ログインしてください",
                    login_google_url="https://kaibaru.jp/start_google_login/?next=x",
                ),
            )
            self.assertIn("start-login-form", html, name)
            self.assertIn("/accounts/saas/password-reset/", html, name)
            self.assertIn("start_google_login", html, name)
            self.assertNotIn("支払いへ進む", html, name)

    def test_ready_page_shows_card_button_and_notice(self):
        card = {
            "label": "Visa •••• 4242で今すぐ支払う",
            "notice": "カードが使えない場合は、決済ページに進みます。",
            "confirm": "進めますか？",
        }
        for name in self.templates[:2]:
            html = render_to_string(
                name, self.base(mode="ready", saved_card=card)
            )
            self.assertIn("Visa •••• 4242で今すぐ支払う", html, name)
            self.assertIn("決済ページに進みます", html, name)
            self.assertNotIn("支払いへ進む", html, name)

    def test_back_link_shows_the_club_address(self):
        for name in self.templates:
            html = render_to_string(
                name,
                self.base(
                    mode="ready",
                    home_url="https://credit.kaibaru.jp/",
                    home_host="credit.kaibaru.jp",
                ),
            )
            self.assertIn(">credit.kaibaru.jp</a>", html, name)
            self.assertNotIn("クラブのページへ", html, name)

    def test_ready_page_without_card_is_unchanged(self):
        for name in self.templates:
            html = render_to_string(name, self.base(mode="ready"))
            self.assertIn("支払いへ進む", html, name)
            self.assertNotIn("start-login-form", html, name)
