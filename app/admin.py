from django.contrib import admin,messages
from django.contrib.auth.admin import UserAdmin
from django.http import HttpResponseForbidden
from django.shortcuts import render, redirect
from django.urls import path, reverse
from django.utils.html import format_html
from .models import *
from django.contrib.auth.models import User
from .management.commands.reconcile_payments import unresolved_payment_queryset
from .tasks import queue_notification_email, queue_payment_reconciliation
class CustomUserAdmin(UserAdmin):
    list_display = ('username', 'email', 'phone', 'school',) 
    list_filter = ( 'school',)
    fieldsets = UserAdmin.fieldsets + (  
        ('Additional Info', {'fields': ('phone', 'profile_pic', 'school', )}),
    )

admin.site.register(CustomUser, CustomUserAdmin)

@admin.register(Schools)
class SchoolsAdmin(admin.ModelAdmin):
    list_display = ('name',)
    search_fields = ('name',)
    ordering = ('name',)

@admin.register(Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display=('uploaded_by','name','price','created_at','is_deleted','approve',)
    list_select_related = ("uploaded_by",)
    def save_model(self, request, obj, form, change):
        was_approved = change and Project.objects.filter(pk=obj.pk, approve=True).exists()
        if not change:   
            obj.uploaded_by = request.user 
        super().save_model(request, obj, form, change)

        if change and obj.approve and not was_approved and obj.uploaded_by.email:
            queue_notification_email(
                subject=f"Congratulations {obj.uploaded_by.username}",
                message=f"Hello {obj.uploaded_by.username}, your project {obj.name} has been approved!",
                recipient_list=[obj.uploaded_by.email],
            )
            
            


@admin.register(Course)
class CourseAdmin(admin.ModelAdmin):
    list_display=('name',)


@admin.register(ExperiencedPerson)
class ExperiencedPersonAdmin(admin.ModelAdmin):
    list_display = ("name", "current_position", "display_order", "is_published", "updated_at")
    list_editable = ("display_order", "is_published")
    list_filter = ("is_published",)
    search_fields = ("name", "current_position", "description")
    readonly_fields = ("created_at", "updated_at")
    ordering = ("display_order", "name")


@admin.register(StudentTestimonial)
class StudentTestimonialAdmin(admin.ModelAdmin):
    list_display = ("name", "school", "display_order", "is_published", "updated_at")
    list_editable = ("display_order", "is_published")
    list_filter = ("is_published",)
    search_fields = ("name", "school", "description")
    readonly_fields = ("created_at", "updated_at")
    ordering = ("display_order", "name")


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    change_list_template = "admin/app/payment/change_list.html"
    fields = (
        'amount',
        'payment_date',
        'transaction_id',
        'is_paid',
        'initialization_status', 
        'authorization_url',
        'bought_by',
        'project',
        'duplicate_of',
    )
    list_display = (
        'get_project_title',
        'get_project_owner',
        'get_buyer_username',
        'get_buyer_phone',
        'transaction_id',
        'amount',
        'payment_date',
        'is_paid',
        'get_project_owner_contact',
        'initialization_status',
        'duplicate_of',  
    )    
    list_select_related = ("project__uploaded_by", "bought_by")
    list_filter = ('is_paid', 'initialization_status', 'duplicate_of')
    search_fields=('project__name','bought_by__username','transaction_id',)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False 

    def get_urls(self):
        custom_urls = [
            path(
                "reconcile/",
                self.admin_site.admin_view(self.reconcile_payments_view),
                name="app_payment_reconcile",
            ),
        ]
        return custom_urls + super().get_urls()

    def reconcile_payments_view(self, request):
        if not request.user.is_superuser:
            return HttpResponseForbidden()

        if request.method == "POST":
            run = PaymentReconciliationRun.objects.create(requested_by=request.user)
            queue_payment_reconciliation(run.pk)
            self.message_user(
                request,
                f"Reconciliation run #{run.pk} was queued. Refresh this page to follow its status.",
                level=messages.SUCCESS,
            )
            return redirect(reverse("admin:app_payment_reconcile"))

        recent_runs = PaymentReconciliationRun.objects.select_related("requested_by")[:10]
        return render(
            request,
            "admin/app/payment/reconcile.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "candidate_count": unresolved_payment_queryset().count(),
                "max_per_run": 25,
                "recent_runs": recent_runs,
            },
        )
    
    def get_buyer_username(self, obj):
        return obj.bought_by.username
    get_buyer_username.short_description = "Buyer Username"

    def get_buyer_phone(self, obj):
        return getattr(obj.bought_by, "phone", "N/A")   
    get_buyer_phone.short_description = "Buyer Phone"

    def get_project_title(self, obj):
        return getattr(obj.project, "name", "N/A")
    get_project_title.short_description = "Project"

    def get_project_owner(self, obj):
        return obj.project.uploaded_by.username
    get_project_owner.short_description = "Uploaded By"

    def get_project_owner_contact(self, obj):
        return obj.project.uploaded_by.phone or "No number"
    get_project_owner_contact.short_description = "Owner Contact"


@admin.register(PurchaseSupport)
class PurchaseSupportAdmin(admin.ModelAdmin):
    list_display = (
        "payment_id", "project_name", "buyer_name", "owner_name",
        "initial_50_delivered_at", "buyer_support_completed_at",
        "owner_support_completed_at", "issue_reported_by", "final_35_ready",
        "final_35_released_at",
    )
    list_filter = (
        "initial_50_delivered_at", "buyer_support_completed_at",
        "owner_support_completed_at", "issue_reported_by", "final_35_released_at",
    )
    search_fields = (
        "payment__transaction_id", "payment__project__name",
        "payment__bought_by__username", "payment__project__uploaded_by__username",
    )
    list_select_related = ("payment__project__uploaded_by", "payment__bought_by")
    readonly_fields = ("payment", "created_at", "updated_at")
    fields = (
        "payment", "initial_50_delivered_at", "buyer_support_completed_at",
        "owner_support_completed_at", "issue_reported_by", "issue_description",
        "final_35_released_at", "created_at", "updated_at",
    )
    ordering = ("-updated_at", "-pk")

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Project", ordering="payment__project__name")
    def project_name(self, obj):
        return obj.payment.project.name

    @admin.display(description="Student", ordering="payment__bought_by__username")
    def buyer_name(self, obj):
        return obj.payment.bought_by.username

    @admin.display(description="Project owner", ordering="payment__project__uploaded_by__username")
    def owner_name(self, obj):
        return obj.payment.project.uploaded_by.username

    @admin.display(boolean=True, description="Final 35% ready")
    def final_35_ready(self, obj):
        return obj.final_35_ready


@admin.register(PaystackWebhookEvent)
class PaystackWebhookEventAdmin(admin.ModelAdmin):
    list_display = (
        'event_type',
        'transaction_reference',
        'provider_transaction_id',
        'processing_status',
        'attempt_count',
        'received_at',
        'processed_at',
        'last_error_code',
    )
    list_filter = ('processing_status', 'event_type', 'received_at')
    search_fields = ('event_key', 'transaction_reference', 'provider_transaction_id')
    readonly_fields = (
        'event_key',
        'event_type',
        'transaction_reference',
        'provider_transaction_id',
        'payload_sha256',
        'processing_status', 
        'attempt_count',
        'received_at',
        'processing_started_at',
        'processed_at',
        'last_error_code',
    )
    ordering = ('-received_at',)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DownloadedProjects)
class DownloadedProjectAdmin(admin.ModelAdmin):
    list_display=('school','projects','downloaders','date')
    list_select_related = ("school", "projects", "downloaders")


class ComplaintAttachmentInline(admin.TabularInline):
    model = ComplaintAttachment
    extra = 0
    fields = ("original_name", "download_attachment", "uploaded_at")
    readonly_fields = ("original_name", "download_attachment", "uploaded_at")

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description="Private attachment")
    def download_attachment(self, obj):
        if not obj or not obj.pk:
            return ""
        return format_html(
            '<a href="{}">Download attachment</a>',
            reverse("complaint_attachment_download", args=[obj.pk]),
        )


@admin.register(Complaint)
class ComplaintAdmin(admin.ModelAdmin):
    list_display = ("id", "category", "subject", "submitted_by", "status", "created_at", "updated_at")
    list_filter = ("category", "status", "created_at")
    search_fields = (
        "subject", "description", "submitted_by__username", "submitted_by__email",
        "payment__transaction_id", "project__name",
    )
    list_select_related = ("submitted_by", "payment", "project")
    readonly_fields = ("created_at", "updated_at")
    inlines = (ComplaintAttachmentInline,)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

admin.site.register (projectcategory)
@admin.register(CustomProjects)
class customprojectAdmin(admin.ModelAdmin):
    list_display=('project_title','project_category','estimated_budget','user','contact_info','deadline',)


admin.site.register(trying) 


admin.site.register(Agreement) 
