"""
Einmalige Nachführung: Zahlungseingang alter Rechnungen aus KLARA übernehmen.

Bis 21.12.2026 hatten Rechnungsverkäufe keinen Zahlungsstatus. Bezahlte
Rechnungen sind in KLARA als Bankgutschrift (1020 an 3000 „Erlös SupportElle“)
verbucht, mit „RECHNUNG <Sale-ID>“ im Banktext. Dieser Befehl sucht diese Buchungen
über die Buchungsjournal-Suche und setzt paid_on/paid_amount/payment_reference
(``klara-booking:<id>``), wenn Nummer, Betrag, Name und Datum eindeutig passen
(commerce/invoice_payments.py:match_bookings). Fehlt bei alten Verkäufen der Name, gilt
die Zahlung nur, wenn die KLARA-Buchung eine Gegenzeile 3000 mit Tag „Erlös SupportElle“
hat (so hat die Sachbearbeitung Rechnungszahlungen verbucht).

Zweiter Durchgang für die danach noch offenen Rechnungen mit Namen: Suche nach Nachname +
exaktem Betrag ab Rechnungsdatum (Zahlung ohne Rechnungsnummer im Text). Gilt nur, wenn genau
eine passende, noch nicht zugeordnete Buchung auf 3000 „Erlös SupportElle“ liegt.
Alles andere wird nur gelistet.

Neue Zahlungen trägt der tägliche Bankabgleich im API-Repo ein (/api/invoices/<id>/mark-paid).

    docker exec stock_keeper_web python manage.py backfill_invoice_payments           # Vorschau
    docker exec stock_keeper_web python manage.py backfill_invoice_payments --apply
"""
import datetime
import re
import time

from django.core.management.base import BaseCommand
from django.db import transaction

from commerce.invoice_payments import match_bookings, match_by_name
from commerce.models import Sale
from reconciliation.klara import KlaraClient


def is_supportelle_receipt(booking: dict) -> bool:
    """Bankgutschrift 1020 an 3000 mit Tag „Erlös SupportElle“."""
    lines = booking.get('lines') or []
    bank = any(l.get('accountCode') == 1020 and l.get('side') == 'DEBIT' for l in lines)
    revenue = any(l.get('accountCode') == 3000 and l.get('side') == 'CREDIT'
                  and 'Erlös SupportElle' in (l.get('tags') or []) for l in lines)
    return bank and revenue


class Command(BaseCommand):
    help = 'Zahlungseingang alter Rechnungen aus KLARA-Buchungen nachführen (Default: Vorschau)'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Zahlungen wirklich eintragen')

    def handle(self, *args, apply=False, **options):
        sales = list(Sale.objects.filter(payment_method=Sale.PaymentMethod.INVOICE).order_by('id'))
        open_sales = [s for s in sales if s.invoice_payment_state == 'open']
        if not open_sales:
            self.stdout.write('Keine offenen Rechnungen.')
            return
        since = min(s.date for s in open_sales).date()
        client = KlaraClient()
        bookings = client.search_bookings('RECHNUNG', since)

        def confirm(booking):
            time.sleep(0.2)   # KLARA-API schonen
            return is_supportelle_receipt(client.get_booking(booking['id']))

        matched, unclear = match_bookings(open_sales, bookings, confirm=confirm)

        # 2. Durchgang: Name + Betrag (Zahlung ohne Rechnungsnummer im Text)
        # Buchungsnummer am Anfang; dahinter darf eine Notiz stehen.
        used = {int(m.group(1)) for s in sales
                if (m := re.match(r'klara-booking:(\d+)', s.payment_reference))}
        used |= {b['id'] for _, b in matched}
        done = {s.id for s, _ in matched} | {s.id for s, _, _ in unclear}
        by_name, not_found = [], []
        for sale in open_sales:
            if sale.id in done:
                continue
            if not sale.customer_last_name.strip():
                not_found.append((sale, 'kein Name in Stock Keeper'))
                continue
            time.sleep(0.2)
            # Nur nach Betrag suchen, den Namen prüft match_by_name: Die KLARA-Suche vergleicht
            # exakt, die Bank schreibt Umlaute aber als UE/U (Grünhölzli → GRUENHOELZLI).
            candidates = client.search_bookings('', sale.date.date(), amount=sale.total_amount_gross)
            found, reason = match_by_name(sale, candidates, used, confirm)
            if found:
                used.add(found['id'])
                by_name.append((sale, found))
            else:
                not_found.append((sale, reason))
        matched += by_name

        self.stdout.write(f'Rechnungen: {len(sales)}, davon offen: {len(open_sales)}, '
                          f'KLARA-Buchungen mit „RECHNUNG“ seit {since:%d.%m.%Y}: {len(bookings)}')
        self.stdout.write(f'Eindeutig bezahlt: {len(matched)} (davon über Name + Betrag: {len(by_name)}), '
                          f'unklar: {len(unclear)}, ohne gefundene Zahlung: {len(not_found)}')
        for sale, found, reason in unclear:
            ids = ', '.join(f"#{b['id']} {b['bookingDate']} {b['totalAmount']}" for b in found)
            self.stdout.write(f'  unklar: Rechnung {sale.id} ({sale.total_amount_gross} '
                              f'{sale.customer_last_name}) – {reason}: {ids}')

        for sale, reason in not_found:
            self.stdout.write(f'  offen: Rechnung {sale.id} {sale.date:%d.%m.%Y} {sale.total_amount_gross} '
                              f'{sale.customer_first_name} {sale.customer_last_name} – {reason}')
        for sale, b in by_name:
            self.stdout.write(f'  über Name: Rechnung {sale.id} {sale.customer_last_name} {sale.total_amount_gross} '
                              f'← KLARA #{b["id"]} {b["bookingDate"]} {b["title"][:80]}')

        if not apply:
            for sale, b in matched:
                self.stdout.write(f'  würde eintragen: Rechnung {sale.id} ← KLARA #{b["id"]} {b["bookingDate"]}')
            self.stdout.write('Vorschau – nichts geschrieben (--apply zum Eintragen).')
            return

        with transaction.atomic():
            for sale, b in matched:
                sale.paid_on = datetime.date.fromisoformat(b['bookingDate'][:10])
                sale.paid_amount = sale.total_amount_gross
                sale.payment_reference = f"klara-booking:{b['id']}"
                sale.save(update_fields=['paid_on', 'paid_amount', 'payment_reference'])
        self.stdout.write(self.style.SUCCESS(f'{len(matched)} Rechnung(en) als bezahlt eingetragen.'))
