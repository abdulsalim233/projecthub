import smtplib
import logging
from io import StringIO
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import PaystackWebhookEvent, PaymentReconciliationRun


logger = logging.getLogger(__name__)


@shared_task(name="app.tasks.celery_health_check")
def celery_health_check():
    """Small task for confirming the Celery worker and broker are connected."""
    return "ok"


@shared_task(
    bind=True,
    name="app.tasks.send_notification_email",
    autoretry_for=(smtplib.SMTPException, OSError),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def send_notification_email(self, *, subject, message, recipient_list, from_email=None):
    recipients = [recipient for recipient in recipient_list if recipient]
    if not recipients:
        return 0
    return send_mail(
        subject=subject,
        message=message,
        from_email=from_email or settings.DEFAULT_FROM_EMAIL,
        recipient_list=recipients,
        fail_silently=False,
    )


def queue_notification_email(*, subject, message, recipient_list, from_email=None):
    """Queue an email only after the database transaction commits."""
    task_args = {
        "subject": subject,
        "message": message,
        "recipient_list": list(recipient_list),
        "from_email": from_email,
    }
    def enqueue_email_notification():
        return send_notification_email.delay(**task_args)

    return transaction.on_commit(enqueue_email_notification, robust=True)


@shared_task(name="app.tasks.run_payment_reconciliation")
def run_payment_reconciliation(run_id):
    claimed = PaymentReconciliationRun.objects.filter(
        pk=run_id,
        status=PaymentReconciliationRun.Status.QUEUED,
    ).update(
        status=PaymentReconciliationRun.Status.RUNNING,
        started_at=timezone.now(),
    )
    if not claimed:
        return "run_not_queued"

    output = StringIO()
    try:
        from django.core.management import call_command

        call_command("reconcile_payments", apply=True, limit=25, stdout=output)
    except Exception:
        logger.exception("Payment reconciliation run failed run_id=%s", run_id)
        PaymentReconciliationRun.objects.filter(pk=run_id).update(
            status=PaymentReconciliationRun.Status.FAILED,
            summary="Reconciliation failed. Check the Celery worker log for details.",
            finished_at=timezone.now(),
        )
        raise

    summary = output.getvalue().strip()
    PaymentReconciliationRun.objects.filter(pk=run_id).update(
        status=PaymentReconciliationRun.Status.SUCCEEDED,
        summary=summary,
        finished_at=timezone.now(),
    )
    return summary


def queue_payment_reconciliation(run_id):
    """Queue a reconciliation after commit and mark dispatch failures for admins."""
    def enqueue():
        try:
            run_payment_reconciliation.delay(run_id)
        except Exception:
            logger.exception("Could not queue payment reconciliation run_id=%s", run_id)
            PaymentReconciliationRun.objects.filter(
                pk=run_id,
                status=PaymentReconciliationRun.Status.QUEUED,
            ).update(
                status=PaymentReconciliationRun.Status.FAILED,
                summary="Could not queue this run. Check the broker and try again.",
                finished_at=timezone.now(),
            )

    return transaction.on_commit(enqueue, robust=True)


@shared_task(
    bind=True,
    name="app.tasks.process_paystack_webhook_event",
    max_retries=8,
)
def process_paystack_webhook_event_task(self, event_id):
    try:
        event = PaystackWebhookEvent.objects.get(pk=event_id)
    except PaystackWebhookEvent.DoesNotExist:
        logger.error("Queued Paystack webhook event no longer exists event_id=%s", event_id)
        return "not_found"

    from .payment_services import process_paystack_webhook_event

    result = process_paystack_webhook_event(
        event_type=event.event_type,
        reference=event.transaction_reference,
        provider_transaction_id=event.provider_transaction_id,
        payload_sha256=event.payload_sha256,
    )
    if result in {"retry", "in_progress"}:
        retry_delay = 65 if result == "in_progress" else min(15 * (2 ** self.request.retries), 300)
        raise self.retry(countdown=retry_delay)
    return result


@shared_task(name="app.tasks.enqueue_scheduled_payment_reconciliation")
def enqueue_scheduled_payment_reconciliation():
    now = timezone.now()
    stale_before = now - timedelta(hours=1)
    PaymentReconciliationRun.objects.filter(
        status__in=[
            PaymentReconciliationRun.Status.QUEUED,
            PaymentReconciliationRun.Status.RUNNING,
        ],
        created_at__lt=stale_before,
    ).update(
        status=PaymentReconciliationRun.Status.FAILED,
        summary="Run exceeded one hour and was marked failed by the scheduler.",
        finished_at=now,
    )

    active_run_exists = PaymentReconciliationRun.objects.filter(
        status__in=[
            PaymentReconciliationRun.Status.QUEUED,
            PaymentReconciliationRun.Status.RUNNING,
        ]
    ).exists()
    if active_run_exists:
        return "reconciliation_already_active"

    with transaction.atomic():
        run = PaymentReconciliationRun.objects.create()
        queue_payment_reconciliation(run.pk)
    return f"reconciliation_queued:{run.pk}"


@shared_task(name="app.tasks.requeue_stale_paystack_webhook_events")
def requeue_stale_paystack_webhook_events():
    now = timezone.now()
    retry_before = now - timedelta(minutes=2)
    expired_processing_before = now - timedelta(minutes=5)

    PaystackWebhookEvent.objects.filter(
        processing_status=PaystackWebhookEvent.ProcessingStatus.PROCESSING,
        processing_started_at__lt=expired_processing_before,
    ).update(
        processing_status=PaystackWebhookEvent.ProcessingStatus.RECEIVED,
        processing_started_at=None,
    )

    stale_events = PaystackWebhookEvent.objects.filter(
        processing_status=PaystackWebhookEvent.ProcessingStatus.RECEIVED,
        received_at__lt=retry_before,
    ).order_by("received_at", "pk")[:100]
    queued_count = 0
    for event in stale_events:
        try:
            process_paystack_webhook_event_task.delay(event.pk)
        except Exception:
            logger.exception("Could not requeue stale Paystack webhook event_id=%s", event.pk)
            continue
        queued_count += 1
    return f"webhook_events_requeued:{queued_count}"
