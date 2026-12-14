"""Shared Paystack verification and purchase fulfillment logic."""

import logging
import hashlib
import os
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import quote

import requests
from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from .models import DownloadedProjects, Payment, PaystackWebhookEvent, PurchaseSupport
from .tasks import queue_notification_email

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VerificationResult:
    status: str
    payment_id: int | None = None
    already_processed: bool = False
    duplicate_charge: bool = False


def verify_and_process_payment(reference, *, buyer=None):
    """Verify one exact local payment and fulfill it once after provider confirmation."""
    try:
        query = Payment.objects.select_related("project__uploaded_by", "bought_by")
        if buyer is not None:
            query = query.filter(bought_by=buyer)
        payment = query.get(transaction_id=reference)
    except Payment.DoesNotExist:
        return VerificationResult("not_found")

    if payment.is_paid:
        return VerificationResult("success", payment.pk, already_processed=True)

    secret_key = os.getenv("PAYSTACK_SECRET_KEY")
    if not secret_key:
        logger.error("Paystack verification is not configured for payment_id=%s", payment.pk)
        return VerificationResult("unavailable", payment.pk)

    url = f"https://api.paystack.co/transaction/verify/{quote(reference, safe='')}"
    try:
        response = requests.get(url, headers={"Authorization": f"Bearer {secret_key}"}, timeout=(3.05, 10))
        response.raise_for_status()
        result = response.json()
    except requests.RequestException:
        logger.warning("Paystack verification request failed for payment_id=%s", payment.pk, exc_info=True)
        return VerificationResult("unavailable", payment.pk)
    except (TypeError, ValueError):
        logger.warning("Paystack returned an invalid verification response for payment_id=%s", payment.pk, exc_info=True)
        return VerificationResult("invalid_response", payment.pk)

    if not isinstance(result, dict) or result.get("status") is not True:
        logger.warning("Paystack could not verify payment_id=%s", payment.pk)
        return VerificationResult("failed", payment.pk)
    data = result.get("data")
    if not isinstance(data, dict):
        logger.warning("Paystack verification response omitted transaction data for payment_id=%s", payment.pk)
        return VerificationResult("invalid_response", payment.pk)

    provider_status = data.get("status")
    if provider_status != "success":
        if provider_status in {"pending", "processing", "ongoing", "queued"}:
            return VerificationResult("pending", payment.pk)
        if provider_status in {"failed", "abandoned"}:
            Payment.objects.filter(pk=payment.pk, is_paid=False).update(
                initialization_status=Payment.InitializationStatus.FAILED
            )
        return VerificationResult("failed", payment.pk)

    amount = data.get("amount")
    if (
        data.get("reference") != reference
        or isinstance(amount, bool)
        or not isinstance(amount, int)
        or amount != int(payment.amount * 100)
        or data.get("currency") != "GHS"
    ):
        logger.error("Paystack verification details did not match payment_id=%s", payment.pk)
        return VerificationResult("mismatch", payment.pk)

    try:
        with transaction.atomic():
            # Lock only the payment row. select_related() here would add an
            # outer join for the buyer's nullable school FK, which PostgreSQL
            # cannot lock with an unrestricted FOR UPDATE clause.
            payment = Payment.objects.select_for_update().get(pk=payment.pk)
            if payment.is_paid:
                return VerificationResult("success", payment.pk, already_processed=True)

            payment.project.__class__.objects.select_for_update().get(pk=payment.project_id)
            previous_paid = Payment.objects.filter(
                project_id=payment.project_id, bought_by_id=payment.bought_by_id, is_paid=True
            ).exclude(pk=payment.pk).order_by("payment_date", "pk").first()
            if previous_paid:
                payment.duplicate_of = previous_paid
                logger.error(
                    "Additional successful payment detected payment_id=%s original_payment_id=%s",
                    payment.pk,
                    previous_paid.pk,
                )

            payment.is_paid = True
            update_fields = ["is_paid"]
            if previous_paid:
                update_fields.append("duplicate_of")
            payment.save(update_fields=update_fields)
            if not previous_paid and payment.bought_by.school_id:
                DownloadedProjects.objects.get_or_create(
                    downloaders=payment.bought_by,
                    projects=payment.project,
                    defaults={"school": payment.bought_by.school},
                )
            if not previous_paid:
                PurchaseSupport.objects.get_or_create(payment=payment)
            if not previous_paid and payment.project.status != "bought":
                payment.project.status = "bought"
                payment.project.save(update_fields=["status"])
    except (DatabaseError, Payment.DoesNotExist):
        logger.exception("Could not record verified payment_id=%s", payment.pk)
        return VerificationResult("unavailable", payment.pk)

    if not previous_paid:
        seller = payment.project.uploaded_by
        queue_notification_email(
            subject=f"Congratulations {seller.username}",
            message=f"{payment.bought_by.username} bought {payment.project.name}.",
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[seller.email],
        )
    return VerificationResult("success", payment.pk, duplicate_charge=bool(previous_paid))


def persist_paystack_webhook_event(*, event_type, reference, provider_transaction_id, payload_sha256):
    """Durably record a signed event before queueing its payment verification."""
    identity = provider_transaction_id or reference or payload_sha256
    event_key = hashlib.sha256(f"{event_type}:{identity}".encode("utf-8")).hexdigest()
    try:
        with transaction.atomic():
            event, _ = PaystackWebhookEvent.objects.get_or_create(
                event_key=event_key,
                defaults={
                    "event_type": event_type,
                    "transaction_reference": reference or "",
                    "provider_transaction_id": provider_transaction_id or "",
                    "payload_sha256": payload_sha256,
                },
            )
            if event.payload_sha256 != payload_sha256:
                logger.error("Paystack event payload changed for event_id=%s", event.pk)
                return event, "duplicate"
            if event.processing_status in {
                PaystackWebhookEvent.ProcessingStatus.PROCESSED,
                PaystackWebhookEvent.ProcessingStatus.IGNORED,
                PaystackWebhookEvent.ProcessingStatus.FAILED,
            }:
                return event, "duplicate"
        return event, "accepted"
    except DatabaseError:
        logger.exception("Could not persist Paystack webhook event")
        return None, "retry"


def process_paystack_webhook_event(*, event_type, reference, provider_transaction_id, payload_sha256):
    """Claim a durable event, verify its payment and apply fulfillment once."""
    event, persist_status = persist_paystack_webhook_event(
        event_type=event_type,
        reference=reference,
        provider_transaction_id=provider_transaction_id,
        payload_sha256=payload_sha256,
    )
    if persist_status != "accepted":
        return persist_status

    now = timezone.now()
    try:
        with transaction.atomic():
            event = PaystackWebhookEvent.objects.select_for_update().get(pk=event.pk)
            if event.payload_sha256 != payload_sha256:
                logger.error("Paystack event payload changed for event_id=%s", event.pk)
                return "duplicate"
            if event.processing_status in {
                PaystackWebhookEvent.ProcessingStatus.PROCESSED,
                PaystackWebhookEvent.ProcessingStatus.IGNORED,
                PaystackWebhookEvent.ProcessingStatus.FAILED,
            }:
                return "duplicate"
            lease_is_active = (
                event.processing_status == PaystackWebhookEvent.ProcessingStatus.PROCESSING
                and event.processing_started_at
                and event.processing_started_at > now - timedelta(seconds=60)
            )
            if lease_is_active:
                return "in_progress"
            event.processing_status = PaystackWebhookEvent.ProcessingStatus.PROCESSING
            event.processing_started_at = now
            event.attempt_count += 1
            event.last_error_code = ""
            event.save(update_fields=[
                "processing_status", "processing_started_at", "attempt_count", "last_error_code"
            ])
    except DatabaseError:
        logger.exception("Could not claim Paystack webhook event_id=%s", event.pk)
        return "retry"

    def save_event(fields, **values):
        for field, value in values.items():
            setattr(event, field, value)
        try:
            event.save(update_fields=fields)
            return True
        except DatabaseError:
            logger.exception("Could not update Paystack webhook event_id=%s", event.pk)
            return False

    if event_type != "charge.success":
        return "processed" if save_event(
            ["processing_status", "processed_at"],
            processing_status=PaystackWebhookEvent.ProcessingStatus.IGNORED,
            processed_at=timezone.now(),
        ) else "retry"

    if not reference:
        return "processed" if save_event(
            ["processing_status", "last_error_code", "processed_at"],
            processing_status=PaystackWebhookEvent.ProcessingStatus.FAILED,
            last_error_code="missing_reference",
            processed_at=timezone.now(),
        ) else "retry"

    result = verify_and_process_payment(reference)
    if result.status in {"unavailable", "invalid_response", "pending"}:
        saved = save_event(
            ["processing_status", "processing_started_at", "last_error_code"],
            processing_status=PaystackWebhookEvent.ProcessingStatus.RECEIVED,
            processing_started_at=None,
            last_error_code=result.status,
        )
        return "retry"

    if result.status == "success":
        next_status = PaystackWebhookEvent.ProcessingStatus.PROCESSED
        error_code = ""
    else:
        next_status = PaystackWebhookEvent.ProcessingStatus.FAILED
        error_code = result.status
    saved = save_event(
        ["processing_status", "last_error_code", "processed_at"],
        processing_status=next_status,
        last_error_code=error_code,
        processed_at=timezone.now(),
    )
    return "processed" if saved else "retry"
