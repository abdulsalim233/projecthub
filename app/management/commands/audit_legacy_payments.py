import os
from collections import Counter
from decimal import Decimal
from urllib.parse import quote

import requests
from django.core.management.base import BaseCommand, CommandError

from app.models import Payment


class Command(BaseCommand):
    help = "Read-only audit of payment records created before initialization tracking."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            help="Audit at most this many legacy payments, ordered by database ID.",
        )

    def handle(self, *args, **options):
        secret_key = os.getenv("PAYSTACK_SECRET_KEY")
        if not secret_key:
            raise CommandError("PAYSTACK_SECRET_KEY is required to audit legacy payments.")

        payments = Payment.objects.filter(initialization_status__isnull=True).select_related(
            "bought_by", "project"
        ).order_by("pk")
        limit = options.get("limit")
        if limit is not None:
            if limit < 1:
                raise CommandError("--limit must be a positive integer.")
            payments = payments[:limit]

        results = Counter()
        checked = 0
        for payment in payments.iterator():
            checked += 1
            results[self.classify(payment, secret_key)] += 1

        summary = [f"checked={checked}"]
        summary.extend(f"{name}={count}" for name, count in sorted(results.items()))
        self.stdout.write("Legacy payment audit (read only): " + ", ".join(summary))

    @staticmethod
    def classify(payment, secret_key):
        try:
            response = requests.get(
                f"https://api.paystack.co/transaction/verify/{quote(payment.transaction_id, safe='')}",
                headers={"Authorization": f"Bearer {secret_key}"},
                timeout=(3.05, 10),
            )
            response.raise_for_status()
            result = response.json()
        except requests.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code == 404:
                return "provider_reference_not_found"
            if status_code in {401, 403}:
                return "provider_auth_error"
            if status_code == 429:
                return "provider_rate_limited"
            if exc.response is not None:
                try:
                    provider_message = str(exc.response.json().get("message", "")).casefold()
                except (AttributeError, TypeError, ValueError):
                    provider_message = ""
                if "transaction reference not found" in provider_message or "transaction not found" in provider_message:
                    return "provider_reference_not_found"
                if "invalid key" in provider_message or "unauthorized" in provider_message:
                    return "provider_auth_error"
            if status_code is not None:
                return f"provider_http_{status_code}"
            return "provider_http_error"
        except requests.Timeout:
            return "provider_timeout"
        except requests.RequestException:
            return "provider_network_error"
        except (TypeError, ValueError):
            return "provider_error"

        if not isinstance(result, dict):
            return "invalid_response"
        if result.get("status") is not True:
            return "provider_error"

        data = result.get("data")
        if not isinstance(data, dict):
            return "invalid_response"
        if data.get("reference") != payment.transaction_id:
            return "reference_mismatch"

        status = data.get("status")
        if status == "success":
            amount = data.get("amount")
            expected_amount = int(payment.amount * Decimal("100"))
            if (
                isinstance(amount, bool)
                or not isinstance(amount, int)
                or amount != expected_amount
                or data.get("currency") != "GHS"
            ):
                return "success_amount_or_currency_mismatch"
            return "verified_paid" if payment.is_paid else "verified_unpaid_success"

        if status in {"failed", "abandoned"}:
            return "paid_but_provider_not_success" if payment.is_paid else "verified_not_paid"

        if status in {"pending", "processing", "ongoing", "queued"}:
            return "provider_pending"

        return "unknown_provider_status"
