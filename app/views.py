from django.shortcuts import render, redirect,get_object_or_404
from django.contrib.auth import login, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from .forms import *
from .models import * 
import requests,uuid 
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from .utils import *
from requests.exceptions import ConnectionError
from django.contrib.auth.views import PasswordResetView 
from django.urls import reverse, reverse_lazy 
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, transaction
from django.views.decorators.http import require_POST
from django.views.decorators.http import require_GET
from datetime import datetime, time as datetime_time, timedelta
from django.utils import timezone
from dotenv import load_dotenv 
import os 
from urllib.parse import quote, urlparse
import logging
import hashlib
import hmac
import json
import time
from .payment_services import persist_paystack_webhook_event, verify_and_process_payment
from .reference_data import get_course_options
from .tasks import process_paystack_webhook_event_task, queue_notification_email
from django.views.decorators.csrf import csrf_exempt
load_dotenv()
User= get_user_model() 
logger = logging.getLogger(__name__)

class CustomPasswordResetView(PasswordResetView):
    template_name = 'reset_password.html'
    email_template_name = "email_reset_password.html"
    success_url = reverse_lazy('password_reset_done')  

    def form_valid(self, form):
        email = form.cleaned_data.get('email')
        
        if User.objects.filter(email=email).exists():
          
            return super().form_valid(form)
        else:
           
            messages.error(self.request, "Email does not match any account")
            return self.form_invalid(form)
   
   

@login_required
def dashboard_view(request):
    return render(request, 'dashboard.html', {'user': request.user})


def home_view(request):
    return render(request, 'home.html', {
        'experienced_people': ExperiencedPerson.objects.filter(is_published=True),
        'student_testimonials': StudentTestimonial.objects.filter(is_published=True),
    })


def projects_view(request):
    courses=get_course_options()
    courseid=request.GET.get("course")
    all_projects=Project.objects.filter(
        approve=True,
        is_deleted=False, 
    ).select_related("category", "course")
    if courseid:
        all_projects=all_projects.filter(course_id=courseid)
    all_projects=all_projects.order_by("-created_at", "-pk")
    project_page=Paginator(all_projects, 12).get_page(request.GET.get("page"))


    if request.method == 'POST':
        if not request.user.is_authenticated:
            messages.info(request, "Please sign in before requesting a custom project.")
            return redirect("auth")
        form=CustomProjectsForm(request.POST, initial={"contact_info": request.user.email})
        if form.is_valid():
            instance = form.save(commit=False)
            instance.user = request.user
            instance.save()

            notification_message = (
                f"A custom project request was submitted by {request.user.username}.\n"
                f"Title: {instance.project_title}\n"
                f"Category: {instance.project_category}\n"
                f"Budget: {instance.estimated_budget}\n"
                f"Deadline: {instance.deadline}"
            )
            queue_notification_email(
                subject="Custom Project Request",
                message=notification_message,
                from_email=f"Freeprojectstress <{settings.EMAIL_HOST_USER}>",
                recipient_list=[settings.EMAIL_HOST_USER],
            )
            messages.success(request,'Your custom project request was submitted. We will contact you after reviewing it.')
            return redirect('project_page') 
    else: 
        form=CustomProjectsForm(
            initial={"contact_info": request.user.email}
            if request.user.is_authenticated else None
        )
    context=({ 
            "availiable_project_in_sch":project_page,
            "page_obj":project_page,
            "page_range":project_page.paginator.get_elided_page_range(project_page.number),
            "pagination_query": f"&course={courseid}" if courseid else "",
            # "user_scho":user_shc ,
            'courses':courses, 
            'selected_course':courseid,
            'form':form 
        })  
    return render(request,'projects.html',context) 


def project_details(request, id):
    try: 
            project = Project.objects.select_related("uploaded_by", "category", "course").get(id=id)
            if request.user.is_authenticated: 
                user_school_id=request.user.school_id
                downloads=DownloadedProjects.objects.filter(
                    projects=project,
                    school_id=user_school_id,
                ).select_related("downloaders").order_by("-date", "-pk")
                downloaders_page=Paginator(downloads, 20).get_page(
                    request.GET.get("downloaders_page")
                )
                total_download=downloaders_page.paginator.count
                has_paid = project.payments.filter(bought_by=request.user, is_paid=True).exists()
                project_owner = project.uploaded_by_id == request.user.pk 
                return render(request, "project_details.html", {
                        "project_details": project, 
                        'is_paid':has_paid ,
                        'total_download':total_download, 
                        'downloaders':downloaders_page,
                        'downloaders_page_range':downloaders_page.paginator.get_elided_page_range(downloaders_page.number),
                        'project_owner':project_owner 
                    })    
            return render(request,'project_details.html',{"project_details": project})
    except Project.DoesNotExist:
            messages.error(request,'No such project exit')
            return redirect('project_page')  
        
    # return render(request, "project_details.html", {
    #     "project_details": project,
    #     "paid": has_paid,
    # })


@login_required
@require_POST
def paymentview(request, project_id):
    project = get_object_or_404(Project, pk=project_id, approve=True, is_deleted=False)
    user = request.user
    if project.uploaded_by_id == user.pk:
        messages.info(request, "You cannot purchase a project that you uploaded.")
        return redirect("project_details", id=project.pk)
    secret_key = os.getenv("PAYSTACK_SECRET_KEY")
    initialize_url = os.getenv(
        "PAYSTACK_INITIALIZE_URL",
        "https://api.paystack.co/transaction/initialize",
    ).strip()
    parsed_initialize_url = urlparse(initialize_url)
    if (
        not secret_key
        or parsed_initialize_url.scheme != "https"
        or parsed_initialize_url.hostname != "api.paystack.co"
        or parsed_initialize_url.path.rstrip("/") != "/transaction/initialize"
    ):
        logger.error("Paystack initialization is not configured correctly")
        messages.error(request, "Payments are temporarily unavailable. Please try again later.")
        return redirect("project_details", id=project.pk)

    if not user.email:
        messages.error(request, "Add a valid email address to your account before making a payment.")
        return redirect("project_details", id=project.pk)

    amount_minor = project.price * 100
    if amount_minor <= 0 or amount_minor != amount_minor.to_integral_value():
        logger.error("Project has an invalid payment amount for project_id=%s", project.pk)
        messages.error(request, "This project cannot be purchased right now.")
        return redirect("project_details", id=project.pk)

    try:
        with transaction.atomic():
            # Serialize checkout creation for this project so concurrent clicks
            # cannot create two local attempts for the same customer at once.
            project = Project.objects.select_for_update().get(
                pk=project.pk,
                approve=True,
                is_deleted=False, 
            )

            if project.uploaded_by_id == user.pk:
                messages.info(request, "You cannot purchase a project that you uploaded.")
                return redirect("project_details", id=project.pk)

            if Payment.objects.filter(project=project, bought_by=user, is_paid=True).exists():
                messages.info(request, "You have already purchased this project.")
                return redirect("project_details", id=project.pk)

            legacy_attempt_exists = Payment.objects.filter(
                project=project,
                bought_by=user,
                is_paid=False,
                initialization_status__isnull=True,
            ).exists()
            if legacy_attempt_exists:
                messages.warning(
                    request,
                    "An older payment attempt needs to be checked before starting another checkout. Please contact support.",
                )
                return redirect("project_details", id=project.pk)

            active_attempt = Payment.objects.filter(
                project=project,
                bought_by=user,
                is_paid=False,
                initialization_status__in=[
                    Payment.InitializationStatus.INITIALIZING,
                    Payment.InitializationStatus.INITIALIZED,
                ],
            ).order_by("-payment_date").first()

            if active_attempt:
                if (
                    active_attempt.initialization_status == Payment.InitializationStatus.INITIALIZED
                    and active_attempt.authorization_url
                ):
                    return redirect(active_attempt.authorization_url)
                messages.info(
                    request,
                    "Your previous checkout is still being confirmed. Please wait before trying again.",
                ) 
                return redirect("project_details", id=project.pk)

            payment = Payment.objects.create(
                amount=project.price,
                transaction_id=str(uuid.uuid4()),
                bought_by=user,
                project=project,
                initialization_status=Payment.InitializationStatus.INITIALIZING,
            )
    except Project.DoesNotExist:
        raise Http404("Project not found.")
    except DatabaseError:
        logger.exception("Could not create payment attempt for project_id=%s", project_id)
        messages.error(request, "Payments are temporarily unavailable. Please try again later.")
        return redirect("project_details", id=project_id)

    payload = {
        "email": user.email,
        "amount": int(amount_minor),
        "currency": "GHS",
        "reference": payment.transaction_id,
        "callback_url": request.build_absolute_uri(
            reverse("project_details", kwargs={"id": project.pk})
        ),
    }
    headers = {
        "Authorization": f"Bearer {secret_key}",
        "Content-Type": "application/json",
    }

    try:
        provider_response = requests.post(
            initialize_url,
            json=payload,
            headers=headers,
            timeout=(3.05, 10),
        ) 
        provider_response.raise_for_status()
        provider_result = provider_response.json()
    except requests.HTTPError as exc: 
        status_code = exc.response.status_code if exc.response is not None else None
        if status_code is not None and 400 <= status_code < 500 and status_code not in {408, 429}:
            Payment.objects.filter(
                pk=payment.pk, 
                initialization_status=Payment.InitializationStatus.INITIALIZING,
            ).update(initialization_status=Payment.InitializationStatus.FAILED)
            messages.error(request, "Paystack could not start this payment. Please try again.")
        else: 
            logger.warning("Paystack initialization outcome is uncertain for payment_id=%s", payment.pk, exc_info=True)
            messages.info(request, "Checkout is still being confirmed. Please wait before trying again.")
        return redirect("project_details", id=project.pk)
    except requests.RequestException:
        logger.warning("Paystack initialization request failed for payment_id=%s", payment.pk, exc_info=True)
        messages.info(request, "Checkout is still being confirmed. Please wait before trying again.")
        return redirect("project_details", id=project.pk)
    except (TypeError, ValueError):
        logger.warning("Paystack returned an invalid initialization response for payment_id=%s", payment.pk, exc_info=True)
        messages.info(request, "Checkout is still being confirmed. Please wait before trying again.")
        return redirect("project_details", id=project.pk)

    if not isinstance(provider_result, dict) or provider_result.get("status") is not True:
        Payment.objects.filter(
            pk=payment.pk,
            initialization_status=Payment.InitializationStatus.INITIALIZING,
        ).update(initialization_status=Payment.InitializationStatus.FAILED)
        logger.warning("Paystack rejected initialization for payment_id=%s", payment.pk)
        messages.error(request, "Paystack could not start this payment. Please try again.")
        return redirect("project_details", id=project.pk)

    provider_data = provider_result.get("data")
    authorization_url = provider_data.get("authorization_url") if isinstance(provider_data, dict) else None
    provider_reference = provider_data.get("reference") if isinstance(provider_data, dict) else None
    parsed_authorization_url = urlparse(authorization_url or "")
    checkout_host = parsed_authorization_url.hostname or ""
    trusted_checkout_host = checkout_host == "paystack.com" or checkout_host.endswith(".paystack.com")
    if (
        provider_reference != payment.transaction_id
        or parsed_authorization_url.scheme != "https"
        or not trusted_checkout_host
    ):
        logger.error("Paystack initialization response did not match payment_id=%s", payment.pk)
        messages.info(request, "Checkout is still being confirmed. Please wait before trying again.")
        return redirect("project_details", id=project.pk)

    try:
        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=payment.pk)
            if payment.is_paid:
                return redirect("project_details", id=project.pk)
            payment.authorization_url = authorization_url
            payment.initialization_status = Payment.InitializationStatus.INITIALIZED
            payment.save(update_fields=["authorization_url", "initialization_status"])
    except (DatabaseError, Payment.DoesNotExist):
        logger.exception("Could not save Paystack authorization URL for payment_id=%s", payment.pk)
        messages.info(request, "Checkout is still being confirmed. Please wait before trying again.")
        return redirect("project_details", id=project.pk)

    return redirect(authorization_url)

@login_required
@require_POST
def verify_payment(request):
    reference = (request.POST.get("reference") or "").strip()
    if not reference or len(reference) > 100:
        return JsonResponse({"status": "failed", "error": "A valid payment reference is required."}, status=400)
    result = verify_and_process_payment(reference, buyer=request.user)
    if result.status == "not_found":
        return JsonResponse({"status": "failed", "error": "Payment not found."}, status=404)
    if result.status == "success":
        response = {"status": "success"}
        if result.already_processed: 
            response["already_processed"] = True
        if result.duplicate_charge:
            response["duplicate_charge"] = True
        return JsonResponse(response)
    if result.status == "unavailable":
        return JsonResponse({"status": "pending", "error": "Payment confirmation is temporarily unavailable."}, status=503)
    if result.status == "invalid_response":
        return JsonResponse({"status": "pending", "error": "Payment confirmation is still pending."}, status=502)
    if result.status in {"failed", "mismatch"}:
        return JsonResponse({"status": "failed", "error": "Payment could not be verified."}, status=400)
    if result.status == "pending":
        return JsonResponse({"status": "pending", "error": "Payment is still processing."}, status=202)
    return JsonResponse({"status": "failed", "error": "Payment could not be verified."}, status=400)


@csrf_exempt
@require_POST
def paystack_webhook(request):
    """Accept signed Paystack events, then independently verify successful charges."""
    signing_secrets = [
        value.strip()
        for value in os.getenv("PAYSTACK_WEBHOOK_SECRETS", "").split(",")
        if value.strip()
    ]
    legacy_secret = None if signing_secrets else os.getenv("PAYSTACK_SECRET_KEY")
    if not signing_secrets and not legacy_secret:
        logger.error("Paystack webhook signature verification is not configured")
        return JsonResponse({"status": "unavailable"}, status=503)

    content_length = request.META.get("CONTENT_LENGTH")
    if content_length:
        try:
            if int(content_length) > 1_048_576:
                return JsonResponse({"status": "invalid"}, status=413)
        except ValueError:
            return JsonResponse({"status": "invalid"}, status=400)

    raw_body = request.body
    if signing_secrets:
        signature_header = request.headers.get("paystack-signature", "")
        timestamp = None
        signatures = []
        for item in signature_header.split(","):
            name, separator, value = item.strip().partition("=")
            if not separator:
                continue
            if name == "t":
                if timestamp is not None:
                    timestamp = "invalid"
                    break
                timestamp = value
            elif name == "v1":
                key_id, colon, digest = value.partition(":")
                if colon and key_id.startswith("whk_") and len(digest) == 128:
                    signatures.append(digest)

        valid_timestamp = False
        if timestamp and timestamp != "invalid":
            try:
                valid_timestamp = abs(time.time() - int(timestamp)) <= 300
            except ValueError:
                pass

        signed_message = f"{timestamp}.".encode("ascii", errors="ignore") + raw_body
        signature_matches = any(
            hmac.compare_digest(
                signature,
                hmac.new(secret.encode("utf-8"), signed_message, hashlib.sha512).hexdigest(),
            )
            for secret in signing_secrets
            for signature in signatures
        )
        signature_valid = valid_timestamp and signature_matches
    else:
        # Older Paystack dashboard accounts use the API secret key and the
        # raw-body X-Paystack-Signature until a webhook signing secret exists.
        supplied_signature = request.headers.get("x-paystack-signature", "")
        expected_signature = hmac.new(
            legacy_secret.encode("utf-8"), raw_body, hashlib.sha512
        ).hexdigest()
        signature_valid = bool(supplied_signature) and hmac.compare_digest(
            supplied_signature, expected_signature
        )

    if not signature_valid:
        logger.warning("Rejected Paystack webhook with invalid signature")
        return JsonResponse({"status": "invalid signature"}, status=401)

    try:
        event = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"status": "invalid payload"}, status=400)
    if not isinstance(event, dict):
        return JsonResponse({"status": "invalid payload"}, status=400)

    event_type = event.get("event")
    if not isinstance(event_type, str) or not event_type or len(event_type) > 100:
        event_type = "unknown"
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    reference = data.get("reference")
    if not isinstance(reference, str) or len(reference.strip()) > 100:
        reference = ""
    else:
        reference = reference.strip()
    provider_id = data.get("id")
    if isinstance(provider_id, bool) or not isinstance(provider_id, (str, int)):
        provider_id = ""
    else:
        provider_id = str(provider_id)
        if len(provider_id) > 100:
            provider_id = ""

    event_record, persistence_status = persist_paystack_webhook_event(
        event_type=event_type,
        reference=reference,
        provider_transaction_id=provider_id,
        payload_sha256=hashlib.sha256(raw_body).hexdigest(),
    )
    if persistence_status == "retry":
        return JsonResponse({"status": "retry"}, status=503)
    if persistence_status == "duplicate":
        return JsonResponse({"status": "duplicate"})

    try:
        process_paystack_webhook_event_task.delay(event_record.pk)
    except Exception:
        logger.exception("Could not queue Paystack webhook event_id=%s", event_record.pk)
        return JsonResponse({"status": "retry"}, status=503)
    return JsonResponse({"status": "accepted"}, status=202)


@login_required
@require_GET
def download_project(request, project_id):
    payment = get_object_or_404(
        Payment.objects.select_related("project"),
        project_id=project_id,
        bought_by=request.user,
        is_paid=True,
    )
    project = payment.project
    if not project.file:
        raise Http404("Project file not found.")

    try:
        file_handle = project.file.open("rb")
    except (FileNotFoundError, OSError):
        logger.exception("Project file unavailable for payment_id=%s", payment.pk)
        raise Http404("Project file not found.")

    return FileResponse(
        file_handle,
        as_attachment=True,
        filename=os.path.basename(project.file.name),
    )

@login_required
def payment_fail(request):
    return render(request,'paymentfail.html')

@login_required
def receipt(request):
    user_receipt=Payment.objects.filter(
        bought_by=request.user,is_paid=True
    ).select_related("project__uploaded_by").order_by("-payment_date", "-pk")
    page=Paginator(user_receipt, 20).get_page(request.GET.get("page"))
    return render(request,'receipt.html',{'receipt':page, 'page_obj':page, 'page_range':page.paginator.get_elided_page_range(page.number)})


@login_required
def purchase_support(request):
    records = PurchaseSupport.objects.filter(
        payment__is_paid=True,
        payment__duplicate_of__isnull=True,
    ).select_related(
        "payment__project__uploaded_by", "payment__bought_by"
    ).order_by("-payment__payment_date", "-payment_id")
    bought_records = records.filter(payment__bought_by=request.user)
    owned_records = records.filter(payment__project__uploaded_by=request.user)

    if request.method == "POST":
        payment_id = request.POST.get("payment_id")
        record = get_object_or_404(records, payment_id=payment_id)
        is_buyer = record.payment.bought_by_id == request.user.pk
        action = request.POST.get("action")
        try:
            with transaction.atomic():
                record = PurchaseSupport.objects.select_for_update().get(pk=record.pk)
                if action == "confirm_support":
                    field = "buyer_support_completed_at" if is_buyer else "owner_support_completed_at"
                    if not getattr(record, field):
                        setattr(record, field, timezone.now())
                        record.save(update_fields=[field, "updated_at"])
                    messages.success(request, "Your project support confirmation has been recorded.")
                elif action == "report_issue":
                    description = request.POST.get("issue_description", "").strip()
                    if not description:
                        messages.error(request, "Add a short description so the platform team can review the issue.")
                    elif record.final_35_released_at:
                        messages.error(request, "This settlement has already been recorded as released. Contact platform support for help.")
                    else:
                        record.issue_reported_by = PurchaseSupport.IssueReporter.BUYER if is_buyer else PurchaseSupport.IssueReporter.OWNER
                        record.issue_description = description[:5000]
                        record.save(update_fields=["issue_reported_by", "issue_description", "updated_at"])
                        messages.success(request, "Your issue has been sent to the platform team. The final 35% remains on hold.")
                else:
                    messages.error(request, "Choose a valid support action.")
        except DatabaseError:
            logger.exception("Could not update purchase support record_id=%s", record.pk)
            messages.error(request, "Your update could not be saved. Please try again.")
        return redirect("purchase_support")

    bought_page = Paginator(bought_records, 10).get_page(request.GET.get("bought_page"))
    owned_page = Paginator(owned_records, 10).get_page(request.GET.get("owned_page"))
    return render(request, "purchase_support.html", {
        "bought_records": bought_page,
        "bought_page_range": bought_page.paginator.get_elided_page_range(bought_page.number),
        "owned_records": owned_page,
        "owned_page_range": owned_page.paginator.get_elided_page_range(owned_page.number),
    })
    

@login_required
def upload_project(request):
    if request.method == 'POST':
        form = DeveloperProjectUploadForm(request.POST, request.FILES)
        if form.is_valid():
            project = form.save(commit=False)
            project.uploaded_by = request.user
            project_name=request.POST['name']
            
            project.save() 
            queue_notification_email(
                subject="A new project",
                message=f"A new project has been uploaded project name {project_name}",
                from_email=f"Project Upload <{settings.EMAIL_HOST_USER}>",
                recipient_list=[settings.EMAIL_HOST_USER],
            )
            messages.success(request, 'Project uploaded successfully! We will notify you when it approved. Thank You')
            return redirect('project_page')
            
        else: 
            messages.error(request, 'Please correct the errors below.')
            return redirect('upload_project') 
    else: 
        agreement=Agreement.objects.all()
        form = DeveloperProjectUploadForm()
        
    return render(request, 'upload_project.html', {'form': form,'agreement':agreement}) 

@login_required
def developersProject(request):
    your_uploaded_project=Project.objects.filter(uploaded_by=request.user,is_deleted=False).order_by("-created_at", "-pk")
    page=Paginator(your_uploaded_project, 12).get_page(request.GET.get("page"))
    return render(request,'my_projects.html',{'my_projects':page, 'page_obj':page, 'page_range':page.paginator.get_elided_page_range(page.number)})
    
@login_required
def myproject_customers(request,id):
    try:
        project_info=Project.objects.get(id=id) 
    except Project.DoesNotExist:
        messages.error(request,"Your project could not be found. Contact the support team")  
        return redirect('project_page') 
    users_who_bought_project=Payment.objects.filter(project=project_info,is_paid=True).select_related("bought_by").order_by("-payment_date", "-pk")
    page=Paginator(users_who_bought_project, 20).get_page(request.GET.get("page"))
    customer_count=page.paginator.count
    return render(request,'my_customers.html',{'my_customers':page,'project_info':project_info,'customer_count':customer_count,'page_obj':page,'page_range':page.paginator.get_elided_page_range(page.number)})

@login_required
def deleteProject(request,project_id):  
    my_project=Project.objects.get(id=project_id) 
    my_project.is_deleted="True" 
    my_project.save()  
    queue_notification_email(
        subject="PROJECT DELETED",
        message=f"{request.user} has deleted his project {my_project.name}",
        from_email=f"PROJECT DELETED <{settings.EMAIL_HOST_USER}>",
        recipient_list=[settings.EMAIL_HOST_USER],
    )
    messages.info(request,'Project deleted')  
    return redirect('my_uploaded_projects') 

@login_required
def update_project(request,id):
    myproject=get_object_or_404(Project,id=id)
    if request.method=='POST':  
        form=DeveloperProjectUploadForm(request.POST, instance=myproject) 
        if form.is_valid():  
            form.save() 
            messages.info(request,'Project updated')
            return redirect('project_page') 
        else: 
            messages.error(request,'an error occur please try again')
            return redirect('edit_project') 

    else:
        form=DeveloperProjectUploadForm(instance=myproject)
        return render(request,'edit_project.html',{'form':form})


@login_required
def download_receipt(request,payment_id):
    payment=get_object_or_404(
        Payment.objects.select_related("bought_by", "project__uploaded_by"),
        id=payment_id,
        is_paid=True,
    )
    if payment.bought_by != request.user and not request.user.is_staff:
        return HttpResponse("Forbidden", status=403)

    verification_code = receipt_verification_code(payment)
    verification_url = request.build_absolute_uri(reverse(
        "receipt_verify",
        args=[payment.pk, verification_code],
    ))
    context = {
        "payment": payment,
        "receipt_number": f"RCP-{payment.pk:06d}",
        "verification_code": verification_code,
        "verification_url": verification_url,
        "generated_at": timezone.now(),
    }

    pdf_bytes = render_to_pdf("receipt_dpf.html", context)
    if pdf_bytes:
        try:
            pdf_bytes = add_pdf_watermark(pdf_bytes, "abdelsaleem233")
        except Exception:
            logger.exception("Could not add the watermark to receipt payment_id=%s", payment.pk)
            return HttpResponse("Receipt could not be secured for download.", status=500)
        filename = f"receipt_{payment.transaction_id}.pdf"
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    return HttpResponse("Error generating PDF", status=500)


def verify_receipt(request, payment_id, signature):
    payment = Payment.objects.select_related("project").filter(
        pk=payment_id,
        is_paid=True,
    ).first()
    verified = bool(
        payment
        and hmac.compare_digest(
            receipt_verification_code(payment),
            signature.upper(),
        )
    )
    response = render(request, "receipt_verification.html", {
        "verified": verified,
        "payment": payment if verified else None,
    })
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


# profile editing
@login_required
def profile(request):
    return render(request, 'dashboard.html', {'user': request.user})


# edit profile view 
@login_required
def edit_profile(request):
    if request.method == 'POST':
        form = ProfileEditForm(request.POST, request.FILES, instance=request.user)
        if form.is_valid():
            try:
                form.save()
            except IntegrityError:
                form.add_error('phone', 'That phone number is already used by another account.')
            else:
                messages.success(request, 'Profile updated successfully!')
                return redirect('profile')
    else: 
        form = ProfileEditForm(instance=request.user)
    
    return render(request, 'edit_profile.html', {'form': form})


def logout_view(request):
    from django.contrib.auth import logout
    logout(request)
    messages.success(request, 'You have been logged out successfully.')
    return redirect('project_page')


def signup_view(request):
    if request.method == 'POST':
        form = CustomUserCreationForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                with transaction.atomic():
                    user = form.save()
            except IntegrityError:
                form.add_error(None, 'We could not create the account with those details. Please review them and try again.')
                messages.error(request, 'We could not create the account with those details. Please review them and try again.')
            else:
                login(request, user, backend='django.contrib.auth.backends.ModelBackend')
                messages.success(request, 'Account created successfully!')
                return redirect('dashboard')
    else:
        form = CustomUserCreationForm()
    
    return render(request, 'signup.html', {'form': form})

def login_view(request):
    if request.method == 'POST':
        form = CustomAuthenticationForm(request, data=request.POST)
        if form.is_valid():
            username = form.cleaned_data.get('username')
            password = form.cleaned_data.get('password')
            user = authenticate(username=username, password=password)
            
            if user is not None:
                login(request, user)
                messages.success(request, f'Welcome back, {user.username}!')
                return redirect('dashboard')
            else:
                messages.error(request, 'Invalid username or password.')
        else:
            messages.error(request, 'Invalid username or password.')
    else:  
        form = CustomAuthenticationForm()
    
    return render(request, 'login.html', {'form': form})

# new authentication 
def auth_view(request):
    if request.user.is_authenticated:
        return redirect('project_page')  
    
    login_form = CustomAuthenticationForm()
    signup_form = CustomUserCreationForm()
    
    if request.method == 'POST':   
        if 'login' in request.POST:  
            login_form = CustomAuthenticationForm(request, data=request.POST)
            if login_form.is_valid():    
                username = login_form.cleaned_data.get('username')
                password = login_form.cleaned_data.get('password')
                user = authenticate(username=username, password=password)
                if user is not None:   
                    login(request, user) 
                    messages.success(request, f"Welcome back, {username}!")
                    return redirect('dashboard')   
                else:  
                    messages.error(request, "Invalid username or password.")
            else:   
                messages.error(request, "Invalid username or password.")
                
        elif 'signup' in request.POST: 
            signup_form = CustomUserCreationForm(request.POST, request.FILES)
            if signup_form.is_valid(): 
                try:
                    with transaction.atomic():
                        user = signup_form.save()
                except IntegrityError:
                    signup_form.add_error(None, 'We could not create the account with those details. Please review them and try again.')
                    messages.error(request, 'We could not create the account with those details. Please review them and try again.')
                else:
                    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
                    messages.success(request, f"Account created successfully! Welcome, {user.username}!")
                    return redirect('dashboard')
            else: 
                messages.error(request, "Error occur. Please click on the create account again to correct the errors .")
    
    return render(request, 'auth.html', {
        'login_form': login_form, 
        'signup_form': signup_form
    })


# current purechases
@login_required
def todays_purchases(request):
    today = timezone.localdate()
    start_of_day = timezone.make_aware(datetime.combine(today, datetime_time.min))
    start_of_next_day = timezone.make_aware(datetime.combine(today + timedelta(days=1), datetime_time.min))
    payments = Payment.objects.filter(
        payment_date__gte=start_of_day,
        payment_date__lt=start_of_next_day,
        is_paid=True
    ).select_related(
        "project__uploaded_by", "project__category", "project__course", "bought_by"
    ).order_by("-payment_date", "-pk")
    page=Paginator(payments, 20).get_page(request.GET.get("page"))
    return render(request, 'todays_purchases.html', {'payments': page, 'page_obj': page, 'page_range': page.paginator.get_elided_page_range(page.number)})


@login_required
def complaint_list(request):
    complaints = Complaint.objects.filter(submitted_by=request.user).select_related(
        "payment", "project"
    ).order_by("-created_at", "-pk")
    page = Paginator(complaints, 20).get_page(request.GET.get("page"))
    return render(request, "complaints/list.html", {
        "complaints": page,
        "page_obj": page,
        "page_range": page.paginator.get_elided_page_range(page.number),
    })


@login_required
def submit_complaint(request):
    if request.method == "POST":
        form = ComplaintForm(request.POST, request.FILES, user=request.user)
        if form.is_valid():
            stored_files = []
            try:
                with transaction.atomic():
                    complaint = form.save(commit=False)
                    complaint.submitted_by = request.user
                    complaint.payment = form.related_payment
                    complaint.project = form.related_project
                    complaint.save()

                    for uploaded_file in form.cleaned_data["attachments"]:
                        original_name = os.path.basename(uploaded_file.name).replace("\r", "").replace("\n", "")[:255]
                        attachment = ComplaintAttachment(
                            complaint=complaint,
                            original_name=original_name or "attachment",
                        )
                        attachment.file.save(uploaded_file.name, uploaded_file, save=False)
                        stored_files.append((attachment.file.storage, attachment.file.name))
                        attachment.save()
            except Exception:
                for storage, stored_name in stored_files:
                    storage.delete(stored_name)
                logger.exception("Failed to save a complaint and its attachments")
                form.add_error(None, "We could not save your complaint. Please try again.")
            else:
                messages.success(request, "Your complaint was submitted. You can follow its status here.")
                return redirect("complaint_detail", complaint_id=complaint.pk)
    else:
        form = ComplaintForm(user=request.user)

    return render(request, "complaints/submit.html", {"form": form})


@login_required
def complaint_detail(request, complaint_id):
    complaint = get_object_or_404(
        Complaint.objects.select_related("submitted_by", "payment", "project").prefetch_related("attachments"),
        pk=complaint_id,
    )
    if not request.user.is_superuser and complaint.submitted_by_id != request.user.pk:
        raise Http404
    return render(request, "complaints/detail.html", {"complaint": complaint})


@login_required
@require_GET
def download_complaint_attachment(request, attachment_id):
    attachment = get_object_or_404(
        ComplaintAttachment.objects.select_related("complaint"),
        pk=attachment_id,
    )
    if not request.user.is_superuser and attachment.complaint.submitted_by_id != request.user.pk:
        raise Http404

    try:
        file_handle = attachment.file.open("rb")
    except (FileNotFoundError, OSError):
        logger.exception("Complaint attachment unavailable for attachment_id=%s", attachment.pk)
        raise Http404("Attachment not found.")

    response = FileResponse(
        file_handle,
        as_attachment=True,
        filename=attachment.original_name,
        content_type="application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response

