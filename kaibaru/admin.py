from django.contrib import admin
from .models import (
    Member,
    Club,
    ClubMonthlyIncome,
    InstructorPay,
    ClubManager,
    TeacherInvoice,
    TeacherInvoiceLesson,
    Lesson,
    Event,
    EventPrice,
    EventReservation,
    Test,
    TestResult,
    Competition,
    Division,
    DivisionEntry,
    Placement,
    Duel,
    Pairing,
    Tournament,
    Bracket,
    BracketEntry,
    TournamentMatch,
    TeamBattle,
    BattleTeam,
    BattleMember,
    BattleMatch,
    TeamTournament,
    TournamentTeam,
    TournamentTeamMember,
    TeamBracket,
    TeamBracketEntry,
    TeamBracketMatch,
    MemberRecord,
    ExpenseReceipt,
    Participation,
    LevelSystem,
    MemberLevel,
    JoinRequestLevel,
    SlateImage,
    JoinRequest,
    MembershipPlan,
    Subscription,
    SubscriptionItem,
    PlatformSubscription,
    PlatformClub,
    ClubSubscriptionMutation,
    Invoice,
    InvoiceItem,
    Payment,
    StripeCustomer,
    Discount,
    DiscountCondition,
    MemberPricingAdjustment,
    SubscriptionMutation,
    Reservation,
    TicketType,
    TicketPackage,
    TicketPurchase,
    TicketGrant,
    TicketUsage,
)

class ClubAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "subdomain",
        "title",
        "owner",
        "is_deleted",
        "deleted_at",
        "subscription_active",
        "subscription_cancel_at_period_end",
    )
    list_filter = ("is_deleted", "subscription_active", "subscription_cancel_at_period_end")
    search_fields = ("subdomain", "title", "custom_domain", "owner__email")
    raw_id_fields = ("owner",)

    def get_queryset(self, request):
        return Club.all_objects.all()


admin.site.register(Club, ClubAdmin)

admin.site.register([
    Member,
    Lesson,
    Event,
    EventPrice,
    EventReservation,
    Test,
    TestResult,
    Competition,
    Division,
    DivisionEntry,
    Placement,
    Duel,
    Pairing,
    Tournament,
    Bracket,
    BracketEntry,
    TournamentMatch,
    TeamBattle,
    BattleTeam,
    BattleMember,
    BattleMatch,
    TeamTournament,
    TournamentTeam,
    TournamentTeamMember,
    TeamBracket,
    TeamBracketEntry,
    TeamBracketMatch,
    MemberRecord,
    ExpenseReceipt,
    Participation,
    LevelSystem,
    MemberLevel,
    JoinRequestLevel,
    SlateImage,
    JoinRequest,
    MembershipPlan,
    Subscription,
    SubscriptionItem,
    Invoice,
    InvoiceItem,
    Payment,
    StripeCustomer,
    Discount,
    DiscountCondition,
    MemberPricingAdjustment,
    SubscriptionMutation,
    Reservation,
    TicketType,
    TicketPackage,
    TicketPurchase,
    TicketGrant,
    TicketUsage,
])


class PlatformSubscriptionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "status",
        "stripe_subscription_id",
        "stripe_customer_id",
        "current_period_end",
        "cancel_at_period_end",
        "last_paid_invoice_id",
        "stripe_account_id",
        "stripe_onboarding_completed",
    )
    list_filter = ("status", "cancel_at_period_end", "stripe_onboarding_completed")
    search_fields = (
        "stripe_subscription_id",
        "stripe_customer_id",
        "last_paid_invoice_id",
        "stripe_account_id",
        "user__email",
    )
    raw_id_fields = ("user",)
    readonly_fields = ("created_at", "updated_at")


class PlatformClubAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "club",
        "platform_subscription",
        "awaiting_checkout",
        "pending_removal",
        "removal_kind",
        "access_until",
    )
    list_filter = ("awaiting_checkout", "pending_removal", "removal_kind")
    search_fields = ("club__subdomain", "club__title")
    raw_id_fields = ("platform_subscription", "club")
    readonly_fields = ("created_at",)


class ClubSubscriptionMutationAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "platform_subscription",
        "club",
        "type",
        "status",
        "local_state_applied",
        "stripe_finished",
        "created_at",
        "processed_at",
    )
    list_filter = ("type", "status", "local_state_applied", "stripe_finished")
    search_fields = ("club__subdomain", "platform_subscription__stripe_subscription_id")
    raw_id_fields = ("platform_subscription", "club")
    readonly_fields = ("created_at",)


class ClubMonthlyIncomeAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "club",
        "month",
        "total_yen",
        "platform_fee_yen",
        "receipt_total_yen",
        "teacher_pay_yen",
        "worker_pay_yen",
        "calculated_at",
        "created_at",
    )
    search_fields = ("club__subdomain", "club__title")
    raw_id_fields = ("club",)
    readonly_fields = ("calculated_at", "created_at",)
    date_hierarchy = "month"


class TeacherInvoiceLessonInline(admin.TabularInline):
    model = TeacherInvoiceLesson
    extra = 0
    raw_id_fields = ("lesson",)


class InstructorPayAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "club",
        "instructor",
        "monthly_amount",
        "active",
        "updated_at",
    )
    list_filter = ("active",)
    search_fields = (
        "club__subdomain",
        "instructor__full_name",
    )
    raw_id_fields = ("club", "instructor")
    readonly_fields = ("created_at", "updated_at")


class TeacherInvoiceAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "club",
        "instructor",
        "year",
        "month",
        "amount",
        "paid_at",
        "created_at",
    )
    list_filter = ("year", "month")
    search_fields = (
        "club__subdomain",
        "instructor__full_name",
        "note",
    )
    raw_id_fields = ("club", "instructor", "instructor_pay")
    readonly_fields = ("created_at",)
    inlines = (TeacherInvoiceLessonInline,)


class ClubManagerAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "member",
        "members",
        "plans",
        "lessons",
        "site",
        "events",
        "teacher_pay",
        "member_payments",
        "expenses",
        "income",
        "stock",
        "inquiry_email",
    )
    raw_id_fields = ("member",)


admin.site.register(ClubManager, ClubManagerAdmin)
admin.site.register(InstructorPay, InstructorPayAdmin)
admin.site.register(TeacherInvoice, TeacherInvoiceAdmin)
admin.site.register(PlatformSubscription, PlatformSubscriptionAdmin)
admin.site.register(PlatformClub, PlatformClubAdmin)
admin.site.register(ClubSubscriptionMutation, ClubSubscriptionMutationAdmin)
admin.site.register(ClubMonthlyIncome, ClubMonthlyIncomeAdmin)

from .models import (
    ServiceCourse,
    ServiceReservation,
    ServiceWindow,
    WorkerAvailability,
    WorkerInvoice,
    WorkerPay,
    WorkerProfile,
    WorkerTimeOff,
)

admin.site.register(ServiceCourse)
admin.site.register(ServiceWindow)
admin.site.register(WorkerProfile)
admin.site.register(WorkerAvailability)
admin.site.register(WorkerTimeOff)
admin.site.register(WorkerPay)
admin.site.register(WorkerInvoice)
admin.site.register(ServiceReservation)

from .models import TodoChecklist


@admin.register(TodoChecklist)
class TodoChecklistAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "updated_at", "created_at")
    search_fields = ("user__email", "user__username")
    raw_id_fields = ("user",)
    readonly_fields = ("created_at", "updated_at")


from .models import MerchOrder, StockItem


@admin.register(StockItem)
class StockItemAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "club",
        "name",
        "quantity",
        "quantity_for_sale",
        "price",
        "audience",
        "payment_options",
        "visitor_auth",
        "position",
        "created_at",
    )
    list_filter = ("audience", "payment_options", "visitor_auth")
    search_fields = ("name", "club__subdomain", "club__title", "category", "detail")
    raw_id_fields = ("club",)
    readonly_fields = ("created_at",)


@admin.register(MerchOrder)
class MerchOrderAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "club",
        "item_name",
        "quantity",
        "amount",
        "payment_method",
        "status",
        "stock_taken",
        "canceled",
        "paid_at",
        "confirmation_email_sent",
        "created_at",
    )
    list_filter = ("status", "payment_method", "canceled", "stock_taken", "buyer_kind")
    search_fields = (
        "item_name",
        "full_name",
        "email",
        "club__subdomain",
        "stripe_checkout_session_id",
        "stripe_payment_intent_id",
    )
    raw_id_fields = ("item", "club", "member", "user")
    readonly_fields = ("created_at",)
    date_hierarchy = "created_at"