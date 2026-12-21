"""Automatische Zahlungserinnerungen für offene Rechnungen (Daniel, 21.12.2026).

Eine Rechnung (Sale mit payment_method=INVOICE) im Zahlungsstatus „offen“ bekommt
  1. Zahlungserinnerung, wenn das Rechnungsdatum mehr als 30 Tage zurückliegt,
  2. Zahlungserinnerung nach mehr als 45 Tagen,
  3. (letzte) Zahlungserinnerung nach mehr als 50 Tagen.
Zwischen zwei Erinnerungen liegen mindestens MIN_GAP_DAYS Tage, damit alte Rechnungen nicht
an drei Tagen hintereinander drei Erinnerungen erhalten. Pro Lauf höchstens eine Stufe.

Versand wie die Rechnung (gleiche PDF-Vorlage mit QR-Zahlteil, Titel „Zahlungserinnerung“),
Kopie an info@mileja.ch. Bezahlt-Status kommt vom Bankabgleich (commerce/invoice_payments.py).
Cron: python manage.py send_invoice_reminders (siehe dort).
"""
import datetime

from django.utils import timezone

from . import utils
from .models import Sale

THRESHOLD_DAYS = {1: 30, 2: 45, 3: 50}
MAX_LEVEL = 3
MIN_GAP_DAYS = 5
PAY_WITHIN_DAYS = 10
TITLE = 'Zahlungserinnerung'


def today() -> datetime.date:
    return timezone.localdate()


def due_level(sale: Sale, on: datetime.date):
    """Fällige Erinnerungsstufe (1–3) oder None."""
    if sale.invoice_payment_state != 'open' or not (sale.customer_email or '').strip():
        return None
    level = (sale.reminder_level or 0) + 1
    if level > MAX_LEVEL:
        return None
    age = (on - timezone.localtime(sale.date).date()).days
    if age <= THRESHOLD_DAYS[level]:
        return None
    if sale.last_reminder_at and (on - timezone.localtime(sale.last_reminder_at).date()).days < MIN_GAP_DAYS:
        return None
    return level


def reminder_context(sale: Sale, level: int, on: datetime.date) -> dict:
    label = f'{level}. {TITLE}'
    invoice_date = timezone.localtime(sale.date).strftime('%d.%m.%Y')
    last = ' Dies ist unsere letzte Zahlungserinnerung.' if level == MAX_LEVEL else ''
    return {
        'level': level,
        'title': TITLE,
        'label': label,
        'date': on.strftime('%d.%m.%Y'),
        'invoice_date': invoice_date,
        'pay_within_days': PAY_WITHIN_DAYS,
        # Kurz halten: der QR-Zahlteil steht fix am Seitenende (Platz wie bei der Rechnung).
        'text': (f'Unsere Rechnung #{sale.id} vom {invoice_date} ist noch offen. Bitte bezahlen Sie innert '
                 f'{PAY_WITHIN_DAYS} Tagen.{last} Bereits bezahlt? Dann betrachten Sie dies als gegenstandslos.'),
    }


def send_reminder(sale: Sale, level: int, on: datetime.date = None):
    """Versendet die Erinnerung (ohne den Status zu ändern). Rückgabe: (ok, info)."""
    ctx = reminder_context(sale, level, on or today())
    return utils.send_sale_document(
        sale, sale.customer_data_dict(),
        subject=f'{ctx["label"]} – Rechnung #{sale.id} - Mileja GmbH',
        mail_template='commerce/reminder_mail.html',
        filename=f'{TITLE}_{sale.id}.pdf',
        reminder=ctx,
    )
