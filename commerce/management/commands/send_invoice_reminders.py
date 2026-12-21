"""
Täglich: Zahlungserinnerungen für offene Rechnungen versenden (commerce/invoice_reminders.py).

Läuft nach dem Bankabgleich (API-Repo, 07:30) und der Nachführung aus KLARA
(backfill_invoice_payments --apply, 08:15), damit bezahlte Rechnungen keine Erinnerung bekommen.

Cron (Host, täglich 08:30 CH-Zeit):
  30 6,7 * * * /home/daniel/mileja/workbench/run_at_swiss_time.sh 08:30 \\
      docker exec stock_keeper_web python manage.py send_invoice_reminders >> /home/daniel/stock_keeper_cron.log 2>&1

    python manage.py send_invoice_reminders --dry-run      # nur anzeigen
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from commerce import invoice_reminders as ir
from commerce.models import Sale


class Command(BaseCommand):
    help = 'Zahlungserinnerungen (30/45/50 Tage) für offene Rechnungen versenden'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='nichts senden, nur anzeigen')
        parser.add_argument('--limit', type=int, default=None, help='höchstens N Erinnerungen in diesem Lauf')

    def handle(self, *args, dry_run=False, limit=None, **options):
        on = ir.today()
        candidates = Sale.objects.filter(payment_method=Sale.PaymentMethod.INVOICE, paid_on__isnull=True,
                                         status=Sale.Status.COMPLETED).order_by('date')
        sent = failed = 0
        for sale in candidates:
            level = ir.due_level(sale, on)
            if level is None:
                continue
            if limit is not None and sent + failed >= limit:
                break
            line = f'{level}. Zahlungserinnerung Rechnung {sale.id} ({sale.date:%d.%m.%Y}, CHF {sale.total_amount_gross}, ' \
                   f'{sale.customer_email})'
            if dry_run:
                self.stdout.write(f'würde senden: {line}')
                sent += 1
                continue
            with transaction.atomic():
                locked = Sale.objects.select_for_update().get(pk=sale.pk)
                if ir.due_level(locked, on) != level:      # parallel bezahlt/gesendet
                    continue
                ok, info = ir.send_reminder(locked, level, on)
                if ok:
                    locked.reminder_level = level
                    locked.last_reminder_at = timezone.now()
                    locked.save(update_fields=['reminder_level', 'last_reminder_at'])
                    sent += 1
                    self.stdout.write(f'gesendet: {line}')
                else:
                    locked.invoice_last_error = f'{level}. Zahlungserinnerung: {info}'[:1000]
                    locked.save(update_fields=['invoice_last_error'])
                    failed += 1
                    self.stdout.write(self.style.ERROR(f'FEHLER: {line}: {info}'))
        prefix = 'DRY RUN ' if dry_run else ''
        self.stdout.write(f'{prefix}{timezone.localtime():%d.%m.%Y %H:%M} Zahlungserinnerungen: '
                          f'{sent} {"fällig" if dry_run else "gesendet"}, {failed} Fehler')
