from django.urls import re_path, path, include
from . import views, stripe_views, stripe_webhooks, views_reservation_start, views_event_start, views_service_start, views_reservation_cancel, views_member_transfer
from . import viewsets
from rest_framework.routers import DefaultRouter
from django.contrib.sitemaps.views import sitemap, index
from .sitemaps import ClubSitemap

sitemaps = {
    'clubs': ClubSitemap,
}

router = DefaultRouter()
router.register(r'members', viewsets.MemberViewSet)
router.register(r'join_requests', viewsets.JoinRequestViewSet)
router.register(r'clubs', viewsets.ClubViewSet)
router.register(r'lessons', viewsets.LessonViewSet)
router.register(r'participations', viewsets.ParticipationViewSet)
router.register(r'level-systems', viewsets.LevelSystemViewSet, basename='level-system')
router.register(r'slate_images', viewsets.SlateImageViewSet)
router.register(r'news', viewsets.ClubNewsViewSet, basename='club-news')
router.register(r'membershipplans', viewsets.MembershipPlanViewSet)
router.register(r'discounts', viewsets.DiscountViewSet)
router.register(r'member_pricing_adjustments', viewsets.MemberPricingAdjustmentViewSet)
router.register(r'invoices', viewsets.InvoiceViewSet, basename='invoice')
router.register(r'reservations', viewsets.ReservationViewSet, basename='reservation')
router.register(r'event-reservations', viewsets.EventReservationViewSet, basename='event-reservation')
router.register(r'member-records', viewsets.MemberRecordViewSet, basename='member-record')
router.register(r'duels', viewsets.DuelViewSet, basename='duel')
router.register(r'tournaments', viewsets.TournamentViewSet, basename='tournament')
router.register(r'competitions', viewsets.CompetitionViewSet, basename='competition')
router.register(r'team-battles', viewsets.TeamBattleViewSet, basename='team-battle')
router.register(r'team-tournaments', viewsets.TeamTournamentViewSet, basename='team-tournament')
router.register(r'ticket-types', viewsets.TicketTypeViewSet, basename='ticket-type')
router.register(r'ticket-packages', viewsets.TicketPackageViewSet, basename='ticket-package')

app_name='kaibaru'
urlpatterns = [
    path('api/', include(router.urls)),
    path("start_google_login/", views.start_google_login, name="start_google_login"),
    path('sitemap.xml', sitemap, {'sitemaps': sitemaps}, name='django.contrib.sitemaps.views.sitemap'),
    path('create_checkout_session/<int:club_id>/', stripe_views.create_checkout_session, name='create_checkout_session'),
    # Platform / Club owner subscription events
    path('stripe_webhook/platform/', stripe_webhooks.stripe_platform_webhook, name='stripe_platform_webhook'),

    # Connected account / Member → Club payments
    path('stripe_webhook/connected/', stripe_webhooks.stripe_connected_webhook, name='stripe_connected_webhook'),
    path('unsubscribe/<int:club_id>/', stripe_views.unsubscribe, name='unsubscribe'),
    path('resume_club_subscription/<int:club_id>/', stripe_views.resume_club_subscription, name='resume_club_subscription'),
    path('cancel_member_subscription/<int:item_id>/', stripe_views.cancel_member_subscription, name='cancel_member_subscription'),
    path('resume_member_subscription/<int:item_id>/', stripe_views.resume_member_subscription, name='resume_member_subscription'),
    path('change_member_plan/<int:item_id>/<int:new_plan_id>/', stripe_views.change_member_plan, name='change_member_plan'),
    path('cancel_member_plan_change/<int:new_item_id>/', stripe_views.cancel_member_plan_change, name='cancel_member_plan_change'),

    path('cancel_cash_member_subscription/<int:item_id>/', stripe_views.cancel_cash_member_subscription, name='cancel_cash_member_subscription'),
    path('resume_cash_member_subscription/<int:item_id>/', stripe_views.resume_cash_member_subscription, name='resume_cash_member_subscription'),
    path('change_cash_member_plan/<int:item_id>/<int:new_plan_id>/', stripe_views.change_cash_member_plan, name='change_cash_member_plan'),
    path('cancel_cash_member_plan_change/<int:new_item_id>/', stripe_views.cancel_cash_member_plan_change, name='cancel_cash_member_plan_change'),

    path('create_stripe_account_link/<int:club_id>/', stripe_views.create_stripe_account_link, name='create_stripe_account_link'),
    path('create_member_checkout_session/<int:club_id>/<int:plan_id>/', stripe_views.create_member_checkout_session, name='create_member_checkout_session'),
    path('create_member_cash_subscription/<int:club_id>/<int:plan_id>/', stripe_views.create_member_cash_subscription, name='create_member_cash_subscription'),
    path('add_plan_to_subscription_view/<int:club_id>/<int:plan_id>/', stripe_views.add_plan_to_subscription_view, name='add_plan_to_subscription_view'),
    path('add_plan_to_cash_subscription_view/<int:club_id>/<int:plan_id>/', stripe_views.add_plan_to_cash_subscription_view, name='add_plan_to_cash_subscription_view'),
    
    path(
        "reconcile_subscription_mutations/<int:subscription_id>/",
        stripe_views.reconcile_subscription_mutations_manual,
        name="reconcile_subscription_mutations_manual",
    ),

    path(
        "create_member_reservation/<int:lesson_id>/",
        stripe_views.create_member_reservation,
        name="create_member_reservation",
    ),

    path("create_ticket_purchase/<int:package_id>/", stripe_views.create_ticket_purchase, name="create_ticket_purchase",),

    path('create_visitor_reservation/<int:lesson_id>/', stripe_views.create_visitor_reservation, name='create_visitor_reservation'),
    path('create_trial_reservation/<int:lesson_id>/', stripe_views.create_trial_reservation, name='create_trial_reservation'),
    path(
        'start_reservation/<str:token>/',
        views_reservation_start.start_reservation,
        name='start_reservation',
    ),
    path(
        'accept_member_transfer/<str:token>/',
        views_member_transfer.accept_member_transfer_view,
        name='accept_member_transfer',
    ),
    path(
        'create_member_event_reservation/<int:event_id>/',
        stripe_views.create_member_event_reservation,
        name='create_member_event_reservation',
    ),
    path(
        'create_visitor_event_reservation/<int:event_id>/',
        stripe_views.create_visitor_event_reservation,
        name='create_visitor_event_reservation',
    ),
    path(
        'start_event_reservation/<str:token>/',
        views_event_start.start_event_reservation,
        name='start_event_reservation',
    ),
    path(
        'start_service_reservation/<str:token>/',
        views_service_start.start_service_reservation,
        name='start_service_reservation',
    ),
    path(
        'cancel_reservation/<str:token>/',
        views_reservation_cancel.cancel_reservation,
        name='cancel_reservation',
    ),
    path(
        'restore_reservation/<str:token>/',
        views_reservation_cancel.restore_reservation,
        name='restore_reservation',
    ),
    path('change_stripe_payment_method/<int:club_id>/', stripe_views.change_stripe_payment_method, name='change_stripe_payment_method'),

    path(
        'migrate_cash_subscription_to_stripe/<int:club_id>/',
        stripe_views.migrate_cash_subscription_to_stripe,
        name='migrate_cash_subscription_to_stripe',
    ),

    path(
        "reconcile_checkout_subscriptions/",
        stripe_views.reconcile_checkout_subscriptions_manual,
        name="reconcile_checkout_subscriptions_manual",
    ),

    path('update_club_billing_settings/<int:club_id>/', views.update_club_billing_settings, name='update_club_billing_settings'),

    path('stripe_oauth_callback/', stripe_views.stripe_oauth_callback, name='stripe_oauth_callback'),

    path('bulk_mark_cash_invoices_paid/', views.bulk_mark_cash_invoices_paid, name='bulk_mark_cash_invoices_paid'),
    path(
        'apply_cash_reservation_action/',
        views.apply_cash_reservation_action,
        name='apply_cash_reservation_action',
    ),
    path(
        'todo_checklist/',
        views.todo_checklist,
        name='todo_checklist',
    ),
    path('generate_attendance_qr/', views.generate_attendance_qr, name='generate_attendance_qr'),
    path('attendance_qr/', views.attendance_qr_status, name='attendance_qr_status'),
    path('attendance_qr_checkin/', views.attendance_qr_checkin, name='attendance_qr_checkin'),
    path('my_lesson_schedule/', views.my_lesson_schedule, name='my_lesson_schedule'),
    path('my_teacher_payslips/', views.my_teacher_payslips, name='my_teacher_payslips'),
    path('save_lesson_absence/', views.save_lesson_absence, name='save_lesson_absence'),
    path('delete_lesson_absence/', views.delete_lesson_absence, name='delete_lesson_absence'),
    path('save_lesson_tardy/', views.save_lesson_tardy, name='save_lesson_tardy'),
    path('delete_lesson_tardy/', views.delete_lesson_tardy, name='delete_lesson_tardy'),
    path('lesson_day_off/', views.lesson_day_off, name='lesson_day_off'),
    path('lessons/<int:lesson_id>/absences/', views.lesson_absences_today, name='lesson_absences_today'),
    path('member_absence_history/', views.member_absence_history, name='member_absence_history'),
    path('lessons/<int:lesson_id>/upcoming/', views.lesson_upcoming_board, name='lesson_upcoming_board'),
    path('reservation_months/', views.club_reservation_months, name='club_reservation_months'),
    path('reservation_month/', views.club_reservation_month, name='club_reservation_month'),
    path('absence_months/', views.club_absence_months, name='club_absence_months'),
    path('absence_month/', views.club_absence_month, name='club_absence_month'),
]