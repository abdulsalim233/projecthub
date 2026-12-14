"""Find and optionally recover unresolved Paystack payment attempts."""

import os
from collections import Counter
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from app.models import Payment
from app.payment_services import verify_and_process_payment


def unresolved_payment_queryset(*, min_age_minutes=10, include_legacy=False):
    from django.db.models import Q

    attempts = [
        Payment.InitializationStatus.INITIALIZING,
        Payment.InitializationStatus.INITIALIZED,
    ]
    unresolved = Payment.objects.filter(
        is_paid=False,
        payment_date__lte=timezone.now() - timedelta(minutes=min_age_minutes),
    ).filter(initialization_status__in=attempts)
    if include_legacy:
        unresolved = Payment.objects.filter(
            is_paid=False,
            payment_date__lte=timezone.now() - timedelta(minutes=min_age_minutes),
        ).filter(Q(initialization_status__in=attempts) | Q(initialization_status__isnull=True))
    return unresolved.order_by("payment_date", "pk")


class Command(BaseCommand):
    help = "List unresolved payment attempts, or verify and recover them with --apply."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Query Paystack and apply only outcomes accepted by the shared payment service.",
        )
        parser.add_argument(
            "--include-legacy",
            action="store_true",
            help="Include unresolved payments without initialization status (legacy rows).",
        )
        parser.add_argument(
            "--min-age-minutes",
            type=int,
            default=10,
            help="Only include attempts at least this old (default: 10 minutes).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Process at most this many attempts, ordered oldest first.",
        )

    def handle(self, *args, **options):
        min_age = options["min_age_minutes"]
        limit = options.get("limit")
        if min_age < 1:
            raise CommandError("--min-age-minutes must be at least 1.")
        if limit is not None and limit < 1:
            raise CommandError("--limit must be a positive integer.")
        if options["apply"] and not os.getenv("PAYSTACK_SECRET_KEY"):
            raise CommandError("PAYSTACK_SECRET_KEY is required when using --apply.")

        unresolved = unresolved_payment_queryset(
            min_age_minutes=min_age,
            include_legacy=options["include_legacy"],
        )
        if limit is not None:
            unresolved = unresolved[:limit]

        if not options["apply"]:
            self.stdout.write(
                f"Payment reconciliation preview (read only): candidates={unresolved.count()}, "
                f"min_age_minutes={min_age}, include_legacy={options['include_legacy']}"
            )
            return

        outcomes = Counter()
        checked = 0
        for payment in unresolved.only("pk", "transaction_id").iterator():
            checked += 1
            result = verify_and_process_payment(payment.transaction_id)
            category = "duplicate_charge" if result.duplicate_charge else result.status
            outcomes[category] += 1

        summary = [f"checked={checked}"]
        summary.extend(f"{name}={count}" for name, count in sorted(outcomes.items()))
        self.stdout.write("Payment reconciliation: " + ", ".join(summary))

