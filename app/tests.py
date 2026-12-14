from decimal import Decimal
from datetime import timedelta
from types import SimpleNamespace
import hashlib
import hmac
import json
import time
from io import BytesIO
from io import StringIO
from unittest.mock import Mock, patch

from django.contrib import admin
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from requests.exceptions import HTTPError, Timeout

from .models import (
    Course, CustomProjects, CustomUser, DownloadedProjects, Payment, PaymentReconciliationRun, PaystackWebhookEvent,
    Project, Schools, projectcategory,
)
from .forms import DeveloperProjectUploadForm
from .payment_services import VerificationResult, process_paystack_webhook_event
from .admin import PaymentAdmin
from .reference_data import COURSE_OPTIONS_CACHE_KEY, get_course_options


class ProjectCataloguePerformanceTests(TestCase):
    def setUp(self):
        self.seller = CustomUser.objects.create_user(
            username="catalogue-seller",
            email="catalogue@example.test",
            password="test-password",
            phone="0240000099",
        )
        self.course = Course.objects.create(name="Catalogue Course")
        self.category = projectcategory.objects.create(name="Catalogue Category")
        for index in range(13):
            Project.objects.create(
                name=f"Catalogue Project {index:02}",
                category=self.category,
                description="Performance test project",
                price=Decimal("12.00"),
                course=self.course,
                file="uploads/projects/example.zip",
                uploaded_by=self.seller,
                approve=True,
            )

    def test_catalogue_is_paginated_and_keeps_course_filter(self):
        response = self.client.get("/", {"course": self.course.pk})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["availiable_project_in_sch"].object_list), 12)
        self.assertContains(response, "Catalogue Project 12")
        self.assertNotContains(response, "Catalogue Project 00")
        self.assertContains(response, f"?page=2&amp;course={self.course.pk}")

        second_page = self.client.get("/", {"course": self.course.pk, "page": 2})
        self.assertEqual(len(second_page.context["availiable_project_in_sch"].object_list), 1)
        self.assertContains(second_page, "Catalogue Project 00")

    def test_catalogue_query_count_does_not_grow_with_project_count(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        # One count plus one select_related page query, plus the course list.
        self.assertLessEqual(len(queries), 5)


class CustomProjectRequestTests(TestCase):
    @patch("app.views.queue_notification_email")
    def test_custom_project_request_saves_form_without_attachment_upload(self, queue_email):
        school = Schools.objects.create(name="Request University")
        user = CustomUser.objects.create_user(
            username="requester",
            email="requester@example.test",
            password="test-password",
            phone="0240000088",
            school=school,
        )
        category = projectcategory.objects.create(name="Request Category")
        self.client.force_login(user)

        response = self.client.post("/", {
            "project_title": "Inventory Platform",
            "project_description": "A system for tracking stock.",
            "project_category": category.pk,
            "Technologies": "Django, PostgreSQL",
            "estimated_budget": "500.00",
            "deadline": "2027-03-01",
            "contact_info": "requester@example.test",
        })

        self.assertRedirects(response, "/")
        request = CustomProjects.objects.get(project_title="Inventory Platform")
        self.assertEqual(request.user, user)
        self.assertEqual(request.project_category, category)


class ReferenceDataCacheTests(TestCase):
    def setUp(self):
        cache.delete(COURSE_OPTIONS_CACHE_KEY)

    def test_course_options_are_cached_and_invalidated_on_change(self):
        first_course = Course.objects.create(name="Alpha Course")
        first_result = get_course_options()
        self.assertEqual(first_result, [{"id": first_course.pk, "name": "Alpha Course"}])

        with CaptureQueriesContext(connection) as queries:
            cached_result = get_course_options()
        self.assertEqual(cached_result, first_result)
        self.assertEqual(len(queries), 0)

        second_course = Course.objects.create(name="Beta Course")
        updated_result = get_course_options()
        self.assertEqual(
            updated_result,
            [
                {"id": first_course.pk, "name": "Alpha Course"},
                {"id": second_course.pk, "name": "Beta Course"},
            ],
        )


class HighVolumePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.school = Schools.objects.create(name="Scale Test School")
        cls.seller = CustomUser.objects.create_user(
            username="scale-seller",
            email="scale-seller@example.test",
            password="test-password",
            phone="0240000077",
        )
        cls.buyer = CustomUser.objects.create_user(
            username="scale-buyer",
            email="scale-buyer@example.test",
            password="test-password",
            phone="0240000078",
            school=cls.school,
        )
        cls.course = Course.objects.create(name="Scale Course")
        cls.category = projectcategory.objects.create(name="Scale Category")
        cls.base_project = Project.objects.create(
            name="Purchase Load Project",
            category=cls.category,
            description="A project used to check page behavior under load.",
            price=Decimal("12.00"),
            course=cls.course,
            file="uploads/projects/load-test.zip",
            uploaded_by=cls.seller,
            approve=True,
        )

    def test_catalogue_query_count_stays_bounded_with_2000_projects(self):
        Project.objects.bulk_create([
            Project(
                name=f"Scale Project {index:04}",
                category=self.category,
                description="Load-test project",
                price=Decimal("12.00"),
                course=self.course,
                file="uploads/projects/load-test.zip",
                uploaded_by=self.seller,
                approve=True,
            )
            for index in range(2000)
        ], batch_size=500)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["availiable_project_in_sch"].object_list), 12)
        self.assertLessEqual(len(queries), 5)

    def test_purchase_list_query_count_stays_bounded_with_2000_payments(self):
        paid_at = timezone.now()
        Payment.objects.bulk_create([
            Payment(
                amount=Decimal("12.00"),
                payment_date=paid_at,
                transaction_id=f"scale-payment-{index:05}",
                is_paid=True,
                bought_by=self.buyer,
                project=self.base_project,
            )
            for index in range(2000)
        ], batch_size=500)
        self.client.force_login(self.buyer)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("todays_purchases"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["payments"].object_list), 20)
        self.assertLessEqual(len(queries), 7)


class PaymentVerificationTests(TestCase):
    """Regression tests for the Paystack callback and purchase fulfillment."""

    def setUp(self):
        self.school = Schools.objects.create(name="Example University")
        self.buyer = CustomUser.objects.create_user(
            username="buyer",
            email="buyer@example.test",
            password="test-password",
            phone="0240000001",
            school=self.school,
        )
        self.other_customer = CustomUser.objects.create_user(
            username="other-buyer",
            email="other@example.test",
            password="test-password",
            phone="0240000002",
            school=self.school,
        )
        self.seller = CustomUser.objects.create_user(
            username="seller",
            email="seller@example.test",
            password="test-password",
            phone="0240000003",
        )
        self.project = Project.objects.create(
            name="Example Project",
            category=projectcategory.objects.create(name="Computer Science"),
            description="A test project",
            price=Decimal("12.34"),
            course=Course.objects.create(name="Computing"),
            file="uploads/projects/example.zip",
            uploaded_by=self.seller,
            approve=True,
        )
        self.reference = "test_reference_123"
        self.payment = Payment.objects.create(
            amount=self.project.price,
            transaction_id=self.reference,
            bought_by=self.buyer,
            project=self.project,
        )

    @staticmethod
    def paystack_response(*, status="success", amount=1234, currency="GHS", reference="test_reference_123"):
        return {
            "status": True,
            "data": {
                "status": status,
                "amount": amount,
                "currency": currency,
                "reference": reference,
            },
        }

    @patch("app.payment_services.queue_notification_email", return_value=1)
    @patch("app.payment_services.requests.get")
    def test_valid_success_marks_payment_paid_and_fulfills_purchase(self, get_transaction, _send_email):
        get_transaction.return_value.json.return_value = self.paystack_response()
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "success")
        self.payment.refresh_from_db()
        self.assertTrue(self.payment.is_paid)
        self.assertEqual(DownloadedProjects.objects.filter(downloaders=self.buyer, projects=self.project).count(), 1)

    @patch("app.payment_services.queue_notification_email", return_value=1)
    @patch("app.payment_services.requests.get")
    def test_distinct_second_successful_charge_is_flagged_without_duplicate_fulfillment(
        self, get_transaction, send_email
    ):
        first_payment = Payment.objects.create(
            amount=self.project.price,
            transaction_id="first_successful_charge",
            bought_by=self.buyer,
            project=self.project,
            is_paid=True,
        )
        DownloadedProjects.objects.create(
            downloaders=self.buyer,
            projects=self.project,
            school=self.school,
        )
        get_transaction.return_value.json.return_value = self.paystack_response()
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["duplicate_charge"])
        self.payment.refresh_from_db()
        self.assertTrue(self.payment.is_paid)
        self.assertEqual(self.payment.duplicate_of_id, first_payment.pk)
        self.assertEqual(DownloadedProjects.objects.filter(downloaders=self.buyer, projects=self.project).count(), 1)
        send_email.assert_not_called()

    @patch("app.payment_services.requests.get")
    def test_failed_provider_transaction_does_not_mark_payment_paid(self, get_transaction):
        get_transaction.return_value.json.return_value = self.paystack_response(status="failed")
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(response.json()["status"], "failed")
        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)
        self.assertEqual(
            self.payment.initialization_status,
            Payment.InitializationStatus.FAILED,
        )
        self.assertEqual(DownloadedProjects.objects.count(), 0)

    @patch("app.payment_services.requests.get")
    def test_anonymous_customer_cannot_verify_a_payment(self, get_transaction):
        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(response.status_code, 302)
        get_transaction.assert_not_called()
        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)

    @patch("app.payment_services.requests.get")
    def test_verification_rejects_get_requests(self, get_transaction):
        self.client.force_login(self.buyer)

        response = self.client.get(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(response.status_code, 405)
        get_transaction.assert_not_called()

    @patch("app.payment_services.queue_notification_email", return_value=1)
    @patch("app.payment_services.requests.get")
    def test_verification_requires_csrf_for_browser_post(self, get_transaction, _send_email):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.buyer)

        rejected_response = csrf_client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(rejected_response.status_code, 403)
        get_transaction.assert_not_called()

        details_response = csrf_client.get(reverse("project_details", kwargs={"id": self.project.pk}))
        self.assertContains(details_response, 'id="payment-csrf-form"')
        csrf_token = csrf_client.cookies["csrftoken"].value
        get_transaction.return_value.json.return_value = self.paystack_response()

        accepted_response = csrf_client.post(
            reverse("verify_payment"),
            {"reference": self.reference},
            HTTP_X_CSRFTOKEN=csrf_token,
        )

        self.assertEqual(accepted_response.status_code, 200)
        self.assertEqual(accepted_response.json()["status"], "success")

    @patch("app.payment_services.queue_notification_email", return_value=1)
    @patch("app.payment_services.requests.get")
    def test_another_customer_cannot_verify_or_fulfill_the_payment(self, get_transaction, _send_email):
        get_transaction.return_value.json.return_value = self.paystack_response()
        self.client.force_login(self.other_customer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertIn(response.status_code, (403, 404))
        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)
        self.assertEqual(DownloadedProjects.objects.count(), 0)

    @patch("app.payment_services.queue_notification_email", return_value=1)
    @patch("app.payment_services.requests.get")
    def test_amount_mismatch_cannot_mark_payment_paid(self, get_transaction, _send_email):
        get_transaction.return_value.json.return_value = self.paystack_response(amount=1)
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertNotEqual(response.json().get("status"), "success")
        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)
        self.assertEqual(DownloadedProjects.objects.count(), 0)

    @patch("app.payment_services.queue_notification_email", return_value=1)
    @patch("app.payment_services.requests.get")
    def test_currency_mismatch_cannot_mark_payment_paid(self, get_transaction, _send_email):
        get_transaction.return_value.json.return_value = self.paystack_response(currency="USD")
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertNotEqual(response.json().get("status"), "success")
        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)
        self.assertEqual(DownloadedProjects.objects.count(), 0)

    @patch("app.payment_services.queue_notification_email", return_value=1)
    @patch("app.payment_services.requests.get")
    def test_provider_reference_mismatch_cannot_mark_payment_paid(self, get_transaction, _send_email):
        get_transaction.return_value.json.return_value = self.paystack_response(reference="some_other_reference")
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(response.status_code, 400)
        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)
        self.assertEqual(DownloadedProjects.objects.count(), 0)

    @patch("app.payment_services.requests.get", side_effect=Timeout("Paystack timed out"))
    def test_provider_timeout_leaves_payment_pending(self, get_transaction):
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "pending")
        get_transaction.assert_called_once()
        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)
        self.assertEqual(DownloadedProjects.objects.count(), 0)

    @patch("app.payment_services.requests.get")
    def test_pending_provider_transaction_remains_pending(self, get_transaction):
        get_transaction.return_value.json.return_value = self.paystack_response(status="pending")
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "pending")
        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)
        self.assertEqual(DownloadedProjects.objects.count(), 0)

    @patch("app.payment_services.queue_notification_email", return_value=1)
    @patch("app.payment_services.requests.get")
    def test_repeated_verification_does_not_duplicate_fulfillment(self, get_transaction, send_email):
        get_transaction.return_value.json.return_value = self.paystack_response()
        self.client.force_login(self.buyer)

        first_response = self.client.post(reverse("verify_payment"), {"reference": self.reference})
        second_response = self.client.post(reverse("verify_payment"), {"reference": self.reference})

        self.assertEqual(first_response.json()["status"], "success")
        self.assertEqual(second_response.json()["status"], "success")
        with self.subTest("purchase entitlement is created once"):
            self.assertEqual(
                DownloadedProjects.objects.filter(downloaders=self.buyer, projects=self.project).count(),
                1,
            )
        with self.subTest("seller notification is sent once"):
            self.assertEqual(send_email.call_count, 1)
        get_transaction.assert_called_once()


    @patch("django.db.models.fields.files.FieldFile.open", return_value=BytesIO(b"project archive"))
    def test_paid_customer_can_download_project(self, open_project_file):
        self.payment.is_paid = True
        self.payment.save(update_fields=["is_paid"])
        self.client.force_login(self.buyer)

        response = self.client.get(reverse("download_project", kwargs={"project_id": self.project.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment; filename="example.zip"', response["Content-Disposition"])
        self.assertEqual(b"".join(response.streaming_content), b"project archive")
        open_project_file.assert_called_once_with("rb")

    def test_pending_or_another_customers_payment_does_not_allow_download(self):
        download_url = reverse("download_project", kwargs={"project_id": self.project.pk})
        self.client.force_login(self.buyer)

        pending_response = self.client.get(download_url)
        self.assertEqual(pending_response.status_code, 404)

        self.payment.is_paid = True
        self.payment.save(update_fields=["is_paid"])
        self.client.force_login(self.other_customer)
        other_customer_response = self.client.get(download_url)
        self.assertEqual(other_customer_response.status_code, 404)

    def test_anonymous_customer_is_redirected_before_download(self):
        response = self.client.get(reverse("download_project", kwargs={"project_id": self.project.pk}))

        self.assertEqual(response.status_code, 302)

    def test_paid_project_page_links_to_protected_download_route(self):
        self.payment.is_paid = True
        self.payment.save(update_fields=["is_paid"])
        self.client.force_login(self.buyer)

        response = self.client.get(reverse("project_details", kwargs={"id": self.project.pk}))

        self.assertContains(response, reverse("download_project", kwargs={"project_id": self.project.pk}))
        self.assertNotContains(response, "/media/uploads/projects/example.zip")
        self.assertContains(response, "Your purchase is complete. You can now download the project.")

    def test_project_owner_is_not_offered_purchase_or_download_actions(self):
        self.client.force_login(self.seller)

        response = self.client.get(reverse("project_details", kwargs={"id": self.project.pk}))

        self.assertContains(response, "You uploaded this project.")
        self.assertContains(response, "Please confirm with your supervisor that this project will be accepted for your work.")
        self.assertNotContains(response, "Buy Project")
        self.assertNotContains(response, reverse("download_project", kwargs={"project_id": self.project.pk}))

    def test_project_detail_downloaders_are_paginated(self):
        for _ in range(21):
            DownloadedProjects.objects.create(
                school=self.school,
                projects=self.project,
                downloaders=self.other_customer,
            )
        self.client.force_login(self.buyer)

        response = self.client.get(
            reverse("project_details", kwargs={"id": self.project.pk}),
            {"downloaders_page": 2},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["downloaders"].object_list), 1)
        self.assertContains(response, "Downloaders Info")
        self.assertContains(response, "downloaders_page=1#downloadersModal")

    def test_technology_stack_is_displayed_as_individual_badges(self):
        self.project.tech_stack = " Python, Django ; PostgreSQL\nRedis, python, "
        self.project.save(update_fields=["tech_stack"])

        response = self.client.get(reverse("project_details", kwargs={"id": self.project.pk}))

        for technology in ("Python", "Django", "PostgreSQL", "Redis"):
            self.assertContains(response, f'<span class="tech-pill">{technology}</span>')
        self.assertEqual(self.project.tech_stack_items, ["Python", "Django", "PostgreSQL", "Redis"])

    def test_uploader_profile_picture_uses_storage_url(self):
        self.seller.profile_pic = "uploads/profile_pic/seller.png"
        self.seller.save(update_fields=["profile_pic"])

        response = self.client.get(reverse("project_details", kwargs={"id": self.project.pk}))

        self.assertContains(response, f'src="{self.seller.profile_pic.url}"')

    def test_superuser_can_edit_all_payment_fields_without_paystack_override(self):
        payment_admin = PaymentAdmin(Payment, admin.site)
        request = RequestFactory().get("/admin/app/payment/")
        request.user = Mock(is_superuser=True)
        request.user.has_perm.return_value = True
        form_fields = set(payment_admin.get_form(request).base_fields)
        self.assertTrue({
            "amount", "payment_date", "transaction_id", "is_paid", "initialization_status",
            "authorization_url", "bought_by", "project", "duplicate_of",
        }.issubset(form_fields))

        self.payment.is_paid = True
        payment_admin.save_model(request, self.payment, form=None, change=True)
        self.payment.refresh_from_db()
        self.assertTrue(self.payment.is_paid)

    def test_superuser_can_change_paid_payment_back_to_unpaid(self):
        payment_admin = PaymentAdmin(Payment, admin.site)
        request = RequestFactory().post("/admin/app/payment/")
        request.user = SimpleNamespace(is_superuser=True)
        self.payment.is_paid = True
        self.payment.save(update_fields=["is_paid"])
        self.payment.is_paid = False

        payment_admin.save_model(request, self.payment, form=None, change=True)

        self.payment.refresh_from_db()
        self.assertFalse(self.payment.is_paid)

    def test_payment_admin_management_is_superuser_only(self):
        payment_admin = PaymentAdmin(Payment, admin.site)
        request = RequestFactory().get("/admin/app/payment/")
        request.user = self.seller

        self.assertFalse(payment_admin.has_module_permission(request))
        self.assertFalse(payment_admin.has_view_permission(request))
        self.assertFalse(payment_admin.has_change_permission(request))
        self.assertFalse(payment_admin.has_add_permission(request))
        self.assertFalse(payment_admin.has_delete_permission(request))

    def test_project_file_media_url_is_not_publicly_served(self):
        media_url = f"{settings.MEDIA_URL}{self.project.file.name}"

        response = self.client.get(media_url)

        self.assertEqual(response.status_code, 404)


class PaystackWebhookTests(TestCase):
    SECRET = "sk_test_webhook_secret"

    def signed_post(self, payload):
        body = json.dumps(payload).encode("utf-8")
        timestamp = str(int(time.time()))
        signature = hmac.new(
            self.SECRET.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha512
        ).hexdigest()
        return self.client.post(
            reverse("paystack_webhook"), data=body, content_type="application/json",
            HTTP_PAYSTACK_SIGNATURE=f"t={timestamp},v1=whk_test_key:{signature}",
        )

    def legacy_signed_post(self, payload):
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(self.SECRET.encode("utf-8"), body, hashlib.sha512).hexdigest()
        return self.client.post(
            reverse("paystack_webhook"), data=body, content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

    @patch.dict("os.environ", {"PAYSTACK_WEBHOOK_SECRETS": SECRET})
    @patch("app.views.process_paystack_webhook_event_task.delay")
    @patch("app.views.persist_paystack_webhook_event", return_value=(SimpleNamespace(pk=42), "accepted"))
    def test_valid_charge_event_is_persisted_then_queued(self, persist_event, queue_event):
        response = self.signed_post({"event": "charge.success", "data": {"reference": "ref_123"}})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "accepted")
        self.assertEqual(persist_event.call_args.kwargs["event_type"], "charge.success")
        self.assertEqual(persist_event.call_args.kwargs["reference"], "ref_123")
        queue_event.assert_called_once_with(42)

    @patch.dict("os.environ", {"PAYSTACK_WEBHOOK_SECRETS": SECRET})
    @patch("app.views.persist_paystack_webhook_event")
    def test_invalid_signature_is_rejected_without_persisting(self, persist_event):
        body = json.dumps({"event": "charge.success", "data": {"reference": "ref_123"}}).encode()
        response = self.client.post(
            reverse("paystack_webhook"), data=body, content_type="application/json",
            HTTP_PAYSTACK_SIGNATURE=f"t={int(time.time())},v1=whk_test_key:{'0' * 128}",
        )
        self.assertEqual(response.status_code, 401)
        persist_event.assert_not_called()

    @patch.dict("os.environ", {"PAYSTACK_WEBHOOK_SECRETS": SECRET})
    @patch("app.views.persist_paystack_webhook_event")
    def test_stale_signature_timestamp_is_rejected(self, persist_event):
        body = json.dumps({"event": "charge.success", "data": {"reference": "ref_123"}}).encode()
        timestamp = str(int(time.time()) - 301)
        signature = hmac.new(
            self.SECRET.encode(), timestamp.encode() + b"." + body, hashlib.sha512
        ).hexdigest()

        response = self.client.post(
            reverse("paystack_webhook"), data=body, content_type="application/json",
            HTTP_PAYSTACK_SIGNATURE=f"t={timestamp},v1=whk_test_key:{signature}",
        )

        self.assertEqual(response.status_code, 401)
        persist_event.assert_not_called()

    @patch.dict("os.environ", {"PAYSTACK_WEBHOOK_SECRETS": SECRET})
    @patch("app.views.process_paystack_webhook_event_task.delay")
    @patch("app.views.persist_paystack_webhook_event", return_value=(SimpleNamespace(pk=43), "accepted"))
    def test_unrelated_signed_event_is_persisted_for_worker_to_ignore(self, persist_event, queue_event):
        response = self.signed_post({"event": "transfer.success", "data": {"reference": "ref_123"}})
        self.assertEqual(response.status_code, 202)
        queue_event.assert_called_once_with(43)

    @patch.dict("os.environ", {"PAYSTACK_WEBHOOK_SECRETS": SECRET})
    @patch("app.views.process_paystack_webhook_event_task.delay", side_effect=RuntimeError("broker unavailable"))
    @patch("app.views.persist_paystack_webhook_event", return_value=(SimpleNamespace(pk=44), "accepted"))
    def test_queue_failure_requests_provider_retry(self, persist_event, queue_event):
        response = self.signed_post({"event": "charge.success", "data": {"reference": "ref_123"}})
        self.assertEqual(response.status_code, 503)
        queue_event.assert_called_once_with(44)

    @patch.dict("os.environ", {
        "PAYSTACK_WEBHOOK_SECRETS": "",
        "PAYSTACK_SECRET_KEY": SECRET,
    })
    @patch("app.views.process_paystack_webhook_event_task.delay")
    @patch("app.views.persist_paystack_webhook_event", return_value=(SimpleNamespace(pk=45), "accepted"))
    def test_legacy_dashboard_signature_is_supported_without_signing_secret(self, persist_event, queue_event):
        response = self.legacy_signed_post(
            {"event": "charge.success", "data": {"reference": "ref_123"}}
        )

        self.assertEqual(response.status_code, 202)
        persist_event.assert_called_once()
        queue_event.assert_called_once_with(45)

    @patch.dict("os.environ", {
        "PAYSTACK_WEBHOOK_SECRETS": "",
        "PAYSTACK_SECRET_KEY": SECRET,
    })
    @patch("app.views.persist_paystack_webhook_event")
    def test_legacy_signature_rejects_invalid_signature(self, persist_event):
        response = self.client.post(
            reverse("paystack_webhook"),
            data=b'{"event":"charge.success","data":{"reference":"ref_123"}}',
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE="invalid",
        )

        self.assertEqual(response.status_code, 401)
        persist_event.assert_not_called()


class WebhookEventProcessingTests(TestCase):
    def process(self, payload):
        data = payload.get("data", {})
        return process_paystack_webhook_event(
            event_type=payload["event"],
            reference=data.get("reference", ""),
            provider_transaction_id=str(data.get("id", "")),
            payload_sha256=hashlib.sha256(json.dumps(payload).encode()).hexdigest(),
        )

    @patch("app.payment_services.verify_and_process_payment")
    def test_repeated_delivery_is_deduplicated_after_processing(self, process_payment):
        process_payment.return_value = VerificationResult("success", payment_id=7)
        payload = {"event": "charge.success", "data": {"id": 1234, "reference": "durable_ref"}}

        self.assertEqual(self.process(payload), "processed")
        self.assertEqual(self.process(payload), "duplicate")

        process_payment.assert_called_once_with("durable_ref")
        event = PaystackWebhookEvent.objects.get(transaction_reference="durable_ref")
        self.assertEqual(event.processing_status, PaystackWebhookEvent.ProcessingStatus.PROCESSED)
        self.assertEqual(event.attempt_count, 1)

    @patch("app.payment_services.verify_and_process_payment")
    def test_transient_failure_is_durable_and_retryable(self, process_payment):
        process_payment.side_effect = [
            VerificationResult("unavailable", payment_id=7),
            VerificationResult("success", payment_id=7),
        ]
        payload = {"event": "charge.success", "data": {"id": 1235, "reference": "retry_ref"}}

        self.assertEqual(self.process(payload), "retry")
        event = PaystackWebhookEvent.objects.get(transaction_reference="retry_ref")
        self.assertEqual(event.processing_status, PaystackWebhookEvent.ProcessingStatus.RECEIVED)
        self.assertEqual(self.process(payload), "processed")
        event.refresh_from_db()
        self.assertEqual(event.processing_status, PaystackWebhookEvent.ProcessingStatus.PROCESSED)
        self.assertEqual(event.attempt_count, 2)

    def test_irrelevant_signed_event_is_stored_as_ignored(self):
        payload = {"event": "transfer.success", "data": {"id": 45}}

        self.assertEqual(self.process(payload), "processed")
        self.assertEqual(
            PaystackWebhookEvent.objects.get().processing_status,
            PaystackWebhookEvent.ProcessingStatus.IGNORED,
        )


class PaymentInitializationTests(TestCase):
    def setUp(self):
        self.school = Schools.objects.create(name="Checkout University")
        self.customer = CustomUser.objects.create_user(
            username="checkout-customer",
            email="checkout@example.test",
            password="test-password",
            phone="0240000201",
            school=self.school,
        )
        self.seller = CustomUser.objects.create_user(
            username="checkout-seller",
            email="seller@example.test",
            password="test-password",
            phone="0240000202",
        )
        self.project = Project.objects.create(
            name="Checkout Project",
            category=projectcategory.objects.create(name="Software"),
            description="A checkout test project",
            price=Decimal("12.34"),
            course=Course.objects.create(name="Computing"),
            file="uploads/projects/checkout.zip",
            uploaded_by=self.seller,
            approve=True,
        )

    @staticmethod
    def initialized_response(url, *, json, **kwargs):
        response = Mock()
        response.json.return_value = {
            "status": True,
            "data": {
                "authorization_url": "https://checkout.paystack.com/test-session",
                "reference": json["reference"],
            },
        }
        return response

    def test_technology_stack_input_is_trimmed_and_normalized(self):
        form = DeveloperProjectUploadForm()
        form.cleaned_data = {"tech_stack": " Python, Django ,, python; PostgreSQL "}

        self.assertEqual(form.clean_tech_stack(), "Python, Django, PostgreSQL")

    def initialize(self, data=None):
        self.client.force_login(self.customer)
        return self.client.post(
            reverse("buy_project", kwargs={"project_id": self.project.pk}),
            data or {},
        )

    @patch("app.views.requests.post")
    def test_unauthenticated_customer_cannot_initialize_checkout(self, post_transaction):
        response = self.client.post(reverse("buy_project", kwargs={"project_id": self.project.pk}))

        self.assertEqual(response.status_code, 302)
        post_transaction.assert_not_called()
        self.assertFalse(Payment.objects.filter(project=self.project).exists())

    @patch("app.views.requests.post")
    def test_checkout_rejects_get_requests(self, post_transaction):
        self.client.force_login(self.customer)

        response = self.client.get(reverse("buy_project", kwargs={"project_id": self.project.pk}))

        self.assertEqual(response.status_code, 405)
        post_transaction.assert_not_called()
        self.assertFalse(Payment.objects.filter(project=self.project).exists())

    @patch("app.views.requests.post")
    def test_project_owner_cannot_start_checkout(self, post_transaction):
        self.client.force_login(self.seller)

        response = self.client.post(reverse("buy_project", kwargs={"project_id": self.project.pk}))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("project_details", kwargs={"id": self.project.pk}))
        post_transaction.assert_not_called()
        self.assertFalse(Payment.objects.filter(project=self.project).exists())

    @patch.dict(
        "os.environ",
        {
            "PAYSTACK_SECRET_KEY": "sk_test_mock_only",
            "PAYSTACK_INITIALIZE_URL": "https://api.paystack.co/transaction/initialize",
        },
    )
    @patch("app.views.requests.post")
    def test_checkout_uses_server_amount_currency_and_unique_reference(self, post_transaction):
        post_transaction.side_effect = self.initialized_response

        response = self.initialize({"amount": "1", "currency": "USD"})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://checkout.paystack.com/test-session")
        payload = post_transaction.call_args.kwargs["json"]
        self.assertEqual(payload["amount"], 1234)
        self.assertEqual(payload["currency"], "GHS")
        self.assertEqual(payload["email"], self.customer.email)
        self.assertEqual(payload["callback_url"], f"http://testserver{reverse('project_details', kwargs={'id': self.project.pk})}")
        payment = Payment.objects.get(project=self.project, bought_by=self.customer)
        self.assertEqual(payload["reference"], payment.transaction_id)
        self.assertEqual(payment.initialization_status, Payment.InitializationStatus.INITIALIZED)
        self.assertEqual(payment.authorization_url, response["Location"])

    @patch.dict(
        "os.environ",
        {
            "PAYSTACK_SECRET_KEY": "sk_test_mock_only",
            "PAYSTACK_INITIALIZE_URL": "https://api.paystack.co/transaction/initialize",
        },
    )
    @patch("app.views.requests.post")
    def test_repeated_checkout_reuses_saved_authorization_url(self, post_transaction):
        post_transaction.side_effect = self.initialized_response

        first_response = self.initialize()
        second_response = self.client.post(reverse("buy_project", kwargs={"project_id": self.project.pk}))

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(second_response.status_code, 302)
        self.assertEqual(first_response["Location"], second_response["Location"])
        post_transaction.assert_called_once()
        self.assertEqual(Payment.objects.filter(project=self.project, bought_by=self.customer).count(), 1)

    @patch.dict(
        "os.environ",
        {
            "PAYSTACK_SECRET_KEY": "sk_test_mock_only",
            "PAYSTACK_INITIALIZE_URL": "https://api.paystack.co/transaction/initialize",
        },
    )
    @patch("app.views.requests.post", side_effect=Timeout("Paystack initialization timed out"))
    def test_timeout_preserves_attempt_and_blocks_a_new_reference(self, post_transaction):
        first_response = self.initialize()
        attempt = Payment.objects.get(project=self.project, bought_by=self.customer)
        original_reference = attempt.transaction_id

        second_response = self.client.post(reverse("buy_project", kwargs={"project_id": self.project.pk}))

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(second_response.status_code, 302)
        post_transaction.assert_called_once()
        attempt.refresh_from_db()
        self.assertEqual(attempt.transaction_id, original_reference)
        self.assertEqual(attempt.initialization_status, Payment.InitializationStatus.INITIALIZING)
        self.assertEqual(Payment.objects.filter(project=self.project, bought_by=self.customer).count(), 1)

    @patch.dict(
        "os.environ",
        {
            "PAYSTACK_SECRET_KEY": "sk_test_mock_only",
            "PAYSTACK_INITIALIZE_URL": "https://api.paystack.co/transaction/initialize",
        },
    )
    @patch("app.views.requests.post")
    def test_definitive_provider_rejection_allows_a_new_unique_attempt(self, post_transaction):
        rejected_response = Mock()
        rejected_response.json.return_value = {"status": False, "message": "Invalid request"}

        def respond(url, *, json, **kwargs):
            if post_transaction.call_count == 1:
                return rejected_response
            return self.initialized_response(url, json=json, **kwargs)

        post_transaction.side_effect = respond

        first_response = self.initialize()
        first_attempt = Payment.objects.get(project=self.project, bought_by=self.customer)
        second_response = self.client.post(reverse("buy_project", kwargs={"project_id": self.project.pk}))
        attempts = Payment.objects.filter(project=self.project, bought_by=self.customer).order_by("payment_date", "pk")

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(second_response.status_code, 302)
        self.assertEqual(post_transaction.call_count, 2)
        self.assertEqual(first_attempt.initialization_status, Payment.InitializationStatus.FAILED)
        self.assertEqual(attempts.count(), 2)
        self.assertNotEqual(attempts[0].transaction_id, attempts[1].transaction_id)
        self.assertEqual(attempts[1].initialization_status, Payment.InitializationStatus.INITIALIZED)

    @patch.dict(
        "os.environ",
        {
            "PAYSTACK_SECRET_KEY": "sk_test_mock_only",
            "PAYSTACK_INITIALIZE_URL": "https://api.paystack.co/transaction/initialize",
        },
    )
    @patch("app.views.requests.post")
    def test_untrusted_authorization_url_is_not_redirected_to(self, post_transaction):
        def malicious_response(url, *, json, **kwargs):
            response = Mock()
            response.json.return_value = {
                "status": True,
                "data": {
                    "authorization_url": "https://checkout.paystack.com.attacker.test/session",
                    "reference": json["reference"],
                },
            }
            return response

        post_transaction.side_effect = malicious_response

        response = self.initialize()

        self.assertEqual(response.status_code, 302)
        self.assertNotIn("attacker.test", response["Location"])
        attempt = Payment.objects.get(project=self.project, bought_by=self.customer)
        self.assertEqual(attempt.initialization_status, Payment.InitializationStatus.INITIALIZING)

    @patch("app.views.requests.post")
    def test_unapproved_project_cannot_be_purchased(self, post_transaction):
        self.project.approve = False
        self.project.save(update_fields=["approve"])
        self.client.force_login(self.customer)

        response = self.client.post(reverse("buy_project", kwargs={"project_id": self.project.pk}))

        self.assertEqual(response.status_code, 404)
        post_transaction.assert_not_called()
        self.assertFalse(Payment.objects.filter(project=self.project, bought_by=self.customer).exists())

    @patch("app.views.requests.post")
    def test_project_details_does_not_create_a_payment_attempt(self, post_transaction):
        self.client.force_login(self.customer)

        response = self.client.get(reverse("project_details", kwargs={"id": self.project.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Payment.objects.filter(project=self.project, bought_by=self.customer).exists())
        post_transaction.assert_not_called()

    @patch.dict(
        "os.environ",
        {
            "PAYSTACK_SECRET_KEY": "sk_test_mock_only",
            "PAYSTACK_INITIALIZE_URL": "https://api.paystack.co/transaction/initialize",
        },
    )
    @patch("app.views.requests.post")
    def test_legacy_unresolved_attempt_blocks_a_new_charge(self, post_transaction):
        Payment.objects.create(
            amount=self.project.price,
            transaction_id="legacy_reference",
            bought_by=self.customer,
            project=self.project,
        )

        response = self.initialize()

        self.assertEqual(response.status_code, 302)
        post_transaction.assert_not_called()
        self.assertEqual(Payment.objects.filter(project=self.project, bought_by=self.customer).count(), 1)


class LegacyPaymentAuditTests(TestCase):
    def setUp(self):
        self.customer = CustomUser.objects.create_user(
            username="legacy-customer",
            email="legacy@example.test",
            password="test-password",
            phone="0240000301",
        )
        self.project = Project.objects.create(
            name="Legacy Payment Project",
            category=projectcategory.objects.create(name="Legacy"),
            description="Legacy payment reconciliation test",
            price=Decimal("12.34"),
            course=Course.objects.create(name="Legacy Studies"),
            file="uploads/projects/legacy.zip",
            uploaded_by=self.customer,
            approve=True,
        )
        self.unpaid_success = Payment.objects.create(
            amount=self.project.price,
            transaction_id="legacy-unpaid-reference",
            bought_by=self.customer,
            project=self.project,
        )
        self.paid_failure = Payment.objects.create(
            amount=self.project.price,
            transaction_id="legacy-paid-reference",
            bought_by=self.customer,
            project=self.project,
            is_paid=True,
        )
        self.unpaid_mismatch = Payment.objects.create(
            amount=self.project.price,
            transaction_id="legacy-mismatch-reference",
            bought_by=self.customer,
            project=self.project,
        )

    @staticmethod
    def provider_response(status, reference, amount=1234, currency="GHS"):
        response = Mock()
        response.json.return_value = {
            "status": True,
            "data": {
                "status": status,
                "reference": reference,
                "amount": amount,
                "currency": currency,
            },
        }
        return response

    @patch.dict("os.environ", {"PAYSTACK_SECRET_KEY": "sk_test_mock_only"})
    @patch("app.management.commands.audit_legacy_payments.requests.get")
    def test_legacy_audit_reports_provider_results_without_changing_rows(self, get_transaction):
        get_transaction.side_effect = [
            self.provider_response("success", self.unpaid_success.transaction_id),
            self.provider_response("failed", self.paid_failure.transaction_id),
            self.provider_response("success", self.unpaid_mismatch.transaction_id, amount=1, currency="USD"),
        ]
        output = StringIO()

        call_command("audit_legacy_payments", stdout=output)

        self.assertIn("checked=3", output.getvalue())
        self.assertIn("verified_unpaid_success=1", output.getvalue())
        self.assertIn("paid_but_provider_not_success=1", output.getvalue())
        self.assertIn("success_amount_or_currency_mismatch=1", output.getvalue())
        self.assertNotIn("legacy-unpaid-reference", output.getvalue())
        self.assertNotIn("legacy-customer", output.getvalue())
        self.assertEqual(
            [call.args[0] for call in get_transaction.call_args_list],
            [
                "https://api.paystack.co/transaction/verify/legacy-unpaid-reference",
                "https://api.paystack.co/transaction/verify/legacy-paid-reference",
                "https://api.paystack.co/transaction/verify/legacy-mismatch-reference",
            ],
        )
        self.unpaid_success.refresh_from_db()
        self.paid_failure.refresh_from_db()
        self.unpaid_mismatch.refresh_from_db()
        self.assertFalse(self.unpaid_success.is_paid)
        self.assertTrue(self.paid_failure.is_paid)
        self.assertFalse(self.unpaid_mismatch.is_paid)
        self.assertIsNone(self.unpaid_success.initialization_status)

    @patch.dict("os.environ", {"PAYSTACK_SECRET_KEY": "sk_test_mock_only"})
    @patch("app.management.commands.audit_legacy_payments.requests.get")
    def test_legacy_audit_classifies_not_found_without_mutating_payment(self, get_transaction):
        provider_response = Mock(status_code=400)
        provider_response.json.return_value = {"message": "Transaction reference not found"}
        provider_response.raise_for_status.side_effect = HTTPError(response=provider_response)
        get_transaction.return_value = provider_response
        output = StringIO()

        call_command("audit_legacy_payments", limit=1, stdout=output)

        self.assertIn("checked=1", output.getvalue())
        self.assertIn("provider_reference_not_found=1", output.getvalue())
        self.assertNotIn("Transaction reference not found", output.getvalue())
        self.unpaid_success.refresh_from_db()
        self.assertFalse(self.unpaid_success.is_paid)
        self.assertIsNone(self.unpaid_success.initialization_status)

    @patch("app.management.commands.reconcile_payments.verify_and_process_payment")
    def test_reconciliation_preview_is_read_only_and_excludes_legacy_by_default(self, process_payment):
        Payment.objects.filter(pk=self.unpaid_success.pk).update(
            payment_date=timezone.now() - timedelta(minutes=20)
        )
        output = StringIO()

        call_command("reconcile_payments", stdout=output)

        self.assertIn("candidates=0", output.getvalue())
        process_payment.assert_not_called()
        self.unpaid_success.refresh_from_db()
        self.assertFalse(self.unpaid_success.is_paid)

    @patch.dict("os.environ", {"PAYSTACK_SECRET_KEY": "sk_test_mock_only"})
    @patch("app.management.commands.reconcile_payments.verify_and_process_payment")
    def test_apply_reconciles_old_initialized_attempts(self, process_payment):
        attempt = Payment.objects.create(
            amount=self.project.price,
            transaction_id="reconcile-initialized-ref",
            bought_by=self.customer,
            project=self.project,
            initialization_status=Payment.InitializationStatus.INITIALIZED,
        )
        Payment.objects.filter(pk=attempt.pk).update(payment_date=timezone.now() - timedelta(minutes=20))
        process_payment.return_value = VerificationResult("success", payment_id=attempt.pk)
        output = StringIO()

        call_command("reconcile_payments", apply=True, stdout=output)

        process_payment.assert_called_once_with(attempt.transaction_id)
        self.assertIn("checked=1", output.getvalue())
        self.assertIn("success=1", output.getvalue())

    def test_legacy_attempts_are_only_included_when_requested(self):
        Payment.objects.filter(pk=self.unpaid_success.pk).update(
            payment_date=timezone.now() - timedelta(minutes=20)
        )
        output = StringIO()

        call_command("reconcile_payments", include_legacy=True, stdout=output)

        self.assertIn("candidates=1", output.getvalue())

    @patch("app.admin.queue_payment_reconciliation")
    def test_superuser_can_open_and_queue_admin_reconciliation(self, queue_reconciliation):
        attempt = Payment.objects.create(
            amount=self.project.price,
            transaction_id="admin-reconcile-reference",
            bought_by=self.customer,
            project=self.project,
            initialization_status=Payment.InitializationStatus.INITIALIZED,
        )
        Payment.objects.filter(pk=attempt.pk).update(payment_date=timezone.now() - timedelta(minutes=20))
        self.customer.is_staff = True
        self.customer.is_superuser = True
        self.customer.save(update_fields=["is_staff", "is_superuser"])
        self.client.force_login(self.customer)

        page = self.client.get(reverse("admin:app_payment_reconcile"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "eligible attempt(s)")

        response = self.client.post(reverse("admin:app_payment_reconcile"))

        self.assertEqual(response.status_code, 302)
        run = PaymentReconciliationRun.objects.get(requested_by=self.customer)
        self.assertEqual(run.status, PaymentReconciliationRun.Status.QUEUED)
        queue_reconciliation.assert_called_once_with(run.pk)

    def test_non_superuser_cannot_open_admin_reconciliation(self):
        self.customer.is_staff = True
        self.customer.save(update_fields=["is_staff"])
        self.client.force_login(self.customer)

        response = self.client.get(reverse("admin:app_payment_reconcile"))

        self.assertEqual(response.status_code, 403)

