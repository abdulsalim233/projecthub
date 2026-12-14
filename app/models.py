from django.db import models
from django.contrib.auth.models import AbstractUser
from django.core.validators import RegexValidator
from django.conf import settings
from django.utils import timezone
from auditlog.registry import auditlog
import re
import uuid

from .storage import PrivateComplaintStorage


complaint_attachment_storage = PrivateComplaintStorage()


def complaint_attachment_upload_to(instance, filename):
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    safe_extension = f".{extension}" if extension and re.fullmatch(r"[a-z0-9]{1,10}", extension) else ""
    return f"complaint-attachments/{instance.complaint_id}/{uuid.uuid4().hex}{safe_extension}"

class Schools(models.Model):
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return self.name
 
class Course(models.Model):
    name=models.CharField(max_length=50) 
    def __str__(self):
        return  self.name
    
class projectcategory(models.Model):
    name=models.CharField(max_length=50) 
    def __str__(self):
        return self.name

class Project(models.Model):
    name = models.CharField(max_length=255)
    category=models.ForeignKey(projectcategory,on_delete=models.CASCADE) 
    description = models.TextField()
    price=models.DecimalField(max_digits=10,decimal_places=2) 
    course=models.ForeignKey(Course,on_delete=models.CASCADE)
    file=models.FileField(upload_to='uploads/projects/')
    uploaded_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.CASCADE) 
    
    projectImage1=models.ImageField(upload_to='uploads/projectimages/',blank=True, null=True)
    projectImage2=models.ImageField(upload_to='uploads/projectimages/',blank=True, null=True)
    projectImage3=models.ImageField(upload_to='uploads/projectimages/',blank=True, null=True)

    features = models.TextField(blank=True, null=True)
    tech_stack = models.CharField(max_length=255, blank=True, null=True)
    demo_link = models.URLField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True) 
    
    status=models.CharField(max_length=20, choices=[
        ('bought', 'Bought'), 
        ('pending', 'Pending'),  
    ], default='pending') 

    agreement=models.BooleanField(default=True)  
    is_deleted=models.BooleanField(default=False,null=True,blank=True)  
    approve=models.BooleanField(default=False,null=True,blank=True) 

    class Meta:
        indexes = [
            models.Index(
                fields=["-created_at"],
                condition=models.Q(approve=True, is_deleted=False),
                name="proj_live_recent_idx",
            ),
            models.Index(
                fields=["course", "-created_at"],
                condition=models.Q(approve=True, is_deleted=False),
                name="proj_course_live_idx",
            ),
            models.Index(
                fields=["uploaded_by", "-created_at"],
                condition=models.Q(is_deleted=False),
                name="proj_owner_recent_idx",
            ),
        ]

    @property
    def tech_stack_items(self):
        parts = re.split(r"[,;\n]+", self.tech_stack or "")
        items = []
        seen = set()
        for part in parts:
            item = part.strip()
            if item and item.casefold() not in seen:
                items.append(item)
                seen.add(item.casefold())
        return items

    def __str__(self):
        return f"{self.name} {self.uploaded_by.username}"
    
auditlog.register(Project)


class CustomProjects(models.Model):
    project_title=models.CharField(max_length=50)
    project_description=models.TextField()
    project_category=models.ForeignKey(projectcategory,on_delete=models.CASCADE) 
    Technologies=models.CharField(max_length=50,) 
    estimated_budget=models.DecimalField(decimal_places=2, max_digits=10) 
    deadline=models.DateField()  
    contact_info=models.CharField(max_length=50) 
    user=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.CASCADE)  

    def __str__(self): 
        return  self.project_title  


class Payment(models.Model):
    class InitializationStatus(models.TextChoices):
        INITIALIZING = "initializing", "Initialization in progress"
        INITIALIZED = "initialized", "Ready for customer checkout"
        FAILED = "failed", "Initialization or payment failed"

    amount = models.DecimalField(max_digits=10, decimal_places=2)
    payment_date = models.DateTimeField(default=timezone.now)
    transaction_id = models.CharField(max_length=100, unique=True)
    is_paid = models.BooleanField(default=False)
    initialization_status = models.CharField(
        max_length=20,
        choices=InitializationStatus.choices, 
        null=True,
        blank=True,
    )
    authorization_url = models.URLField(max_length=500, null=True, blank=True)
    bought_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT, related_name="payments") 
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="payments")  
    duplicate_of = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="duplicate_charges",
    )

    class Meta:
        indexes = [
            models.Index(
                fields=["-payment_date"],
                condition=models.Q(is_paid=True),
                name="pay_paid_date_idx",
            ),
            models.Index(
                fields=["bought_by", "-payment_date"],
                condition=models.Q(is_paid=True),
                name="pay_buyer_date_idx",
            ),
            models.Index(
                fields=["project", "-payment_date"],
                condition=models.Q(is_paid=True),
                name="pay_project_date_idx",
            ),
            models.Index(
                fields=["initialization_status", "payment_date"],
                condition=models.Q(is_paid=False),
                name="pay_unpaid_status_date_idx",
            ),
        ]

    def __str__(self):    
        return f"Payment {self.transaction_id} - {self.amount} by {self.bought_by.username} {self.bought_by.phone} {self.project} {self.is_paid} {self.project.uploaded_by.username}"  


class PaystackWebhookEvent(models.Model):
    class ProcessingStatus(models.TextChoices):
        RECEIVED = "received", "Received"
        PROCESSING = "processing", "Processing"
        PROCESSED = "processed", "Processed"
        IGNORED = "ignored", "Ignored"
        FAILED = "failed", "Failed"

    event_key = models.CharField(max_length=64, unique=True, editable=False)
    event_type = models.CharField(max_length=100)
    transaction_reference = models.CharField(max_length=100, blank=True)
    provider_transaction_id = models.CharField(max_length=100, blank=True)
    payload_sha256 = models.CharField(max_length=64, editable=False)
    processing_status = models.CharField(
        max_length=16,
        choices=ProcessingStatus.choices,
        default=ProcessingStatus.RECEIVED,
        db_index=True,
    )
    attempt_count = models.PositiveIntegerField(default=0)
    received_at = models.DateTimeField(auto_now_add=True)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=40, blank=True)

    class Meta:
        indexes = [models.Index(fields=["processing_status", "received_at"])]

    def __str__(self):
        return f"Paystack event {self.event_type} ({self.processing_status})"


class PaymentReconciliationRun(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payment_reconciliation_runs",
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED, db_index=True)
    summary = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"Payment reconciliation #{self.pk} ({self.status})"
    
auditlog.register(Payment)
    
class DownloadedProjects(models.Model):
    downloaders=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True,blank=True) 
    school=models.ForeignKey(Schools,on_delete=models.CASCADE) 
    projects=models.ForeignKey(Project,on_delete=models.CASCADE) 
    date=models.DateTimeField(auto_now_add=True)  
    class Meta:
        verbose_name="Downlaoded Project"  

class trying(models.Model):
    extra=models.JSONField(default=dict, blank=True) 


class CustomUser(AbstractUser):
    phone = models.CharField(max_length=10, unique=True, null=True, blank=True, default=None)
    profile_pic = models.ImageField(upload_to='uploads/profile_pic/', null=True, blank=True)
    school = models.ForeignKey(Schools, on_delete=models.PROTECT, null=True, blank=True)
    
    def __str__(self):
        return self.username  
    

class ExperiencedPerson(models.Model):
    name = models.CharField(max_length=120)
    image = models.ImageField(upload_to="uploads/experienced_people/", null=True, blank=True)
    description = models.TextField()
    current_position = models.CharField(max_length=180)
    display_order = models.PositiveSmallIntegerField(default=0)
    is_published = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["display_order", "name"]
        verbose_name = "Experienced person"
        verbose_name_plural = "Experienced people"

    def __str__(self):
        return f"{self.name} — {self.current_position}"


class StudentTestimonial(models.Model):
    name = models.CharField(max_length=120)
    image = models.ImageField(upload_to="uploads/student_testimonials/", null=True, blank=True)
    description = models.TextField()
    school = models.CharField(max_length=180)
    display_order = models.PositiveSmallIntegerField(default=0)
    is_published = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["display_order", "name"]
        verbose_name = "Student testimonial"
        verbose_name_plural = "Student testimonials"

    def __str__(self):
        return f"{self.name} — {self.school}"


class Agreement(models.Model):
    agreementInfo=models.CharField(max_length=100) 


class Complaint(models.Model):
    class Category(models.TextChoices):
        PAYMENT = "payment", "Payment"
        PROJECT = "project", "Project"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        IN_REVIEW = "in_review", "In review"
        RESOLVED = "resolved", "Resolved"

    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="complaints",
    )
    category = models.CharField(max_length=12, choices=Category.choices)
    subject = models.CharField(max_length=200)
    description = models.TextField()
    payment = models.ForeignKey(
        Payment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="complaints",
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="complaints",
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    admin_response = models.TextField(blank=True)
    internal_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.get_category_display()} complaint #{self.pk}: {self.subject}"


class ComplaintAttachment(models.Model):
    complaint = models.ForeignKey(Complaint, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(storage=complaint_attachment_storage, upload_to=complaint_attachment_upload_to)
    original_name = models.CharField(max_length=255)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.original_name

class PurchaseSupport(models.Model):
    """Support and settlement progress for one successful project purchase."""

    class IssueReporter(models.TextChoices):
        BUYER = "buyer", "Student"
        OWNER = "owner", "Project owner"

    payment = models.OneToOneField(
        Payment, on_delete=models.CASCADE, related_name="support_record"
    )
    initial_50_delivered_at = models.DateTimeField(null=True, blank=True)
    buyer_support_completed_at = models.DateTimeField(null=True, blank=True)
    owner_support_completed_at = models.DateTimeField(null=True, blank=True)
    issue_reported_by = models.CharField(
        max_length=8, choices=IssueReporter.choices, blank=True
    )
    issue_description = models.TextField(blank=True)
    final_35_released_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["-updated_at"], name="support_updated_idx")]

    @property
    def final_35_ready(self):
        return bool(
            self.initial_50_delivered_at
            and self.buyer_support_completed_at
            and self.owner_support_completed_at
            and not self.issue_reported_by
        )

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.final_35_released_at and not self.final_35_ready:
            raise ValidationError(
                {"final_35_released_at": "The final 35% can only be recorded as released after both parties confirm support is complete, the initial 50% is recorded as delivered, and no issue is open."}
            )

    def __str__(self):
        return f"Support for payment #{self.payment_id}"
