"""Zahlungsstatus von SupportElle-Rechnungen (Sale mit payment_method=INVOICE).

Token-API für den Bankabgleich im API-Repo (build_api/supportelle_invoices.py):

- ``GET  /api/invoices/<sale_id>``            Rechnung lesen (404, wenn keine Rechnung)
- ``POST /api/invoices/<sale_id>/mark-paid``  {amount, paid_on, tx_ref} → als bezahlt markieren

Auth: ``Authorization: Token <ACCOUNTING_API_TOKEN>``.

mark-paid ist idempotent auf ``tx_ref``: dieselbe Zahlung nochmals → 200 already_paid.
409 bei falschem Betrag, stornierter Rechnung oder wenn schon eine andere Zahlung
eingetragen ist. Der Aufrufer bucht in KLARA erst nach 200.

``match_bookings`` ordnet für die einmalige Nachführung (Management-Command
backfill_invoice_payments) bereits in KLARA verbuchte Gutschriften den Rechnungen zu:
Rechnungsnummer (oder SCOR-Referenz), exakter Betrag, Nachname im Banktext, nicht vor
dem Rechnungsdatum, jede Buchung und jede Rechnung höchstens einmal. Fehlt bei alten
Verkäufen der Name, muss ``confirm(booking)`` die Buchung bestätigen (Gegenzeile 3000
„Erlös SupportElle“, siehe backfill_invoice_payments).
"""
import datetime
import functools
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .invoice_reference import sale_id_from_reference, scor_reference
from .models import Sale


def accounting_token_required(view):
    @csrf_exempt
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        expected = getattr(settings, 'ACCOUNTING_API_TOKEN', '')
        header = request.headers.get('Authorization', '')
        provided = header[6:].strip() if header[:6].lower() == 'token ' else ''
        if not expected or not provided or not constant_time_compare(provided, expected):
            return JsonResponse({'error': 'unauthorized'}, status=401)
        return view(request, *args, **kwargs)
    return wrapper


def _invoice_or_none(sale_id, lock=False):
    qs = Sale.objects.filter(pk=sale_id, payment_method=Sale.PaymentMethod.INVOICE)
    if lock:
        qs = qs.select_for_update()
    return qs.first()


def _as_dict(sale: Sale) -> dict:
    return {
        'sale_id': sale.id,
        'date': sale.date.date().isoformat(),
        'total_gross': f'{sale.total_amount_gross:.2f}',
        'status': sale.status,
        'payment_state': sale.invoice_payment_state,
        'customer_first_name': sale.customer_first_name,
        'customer_last_name': sale.customer_last_name,
        'customer_city': sale.customer_city,
        'reference': scor_reference(sale.id),
        'paid_on': sale.paid_on.isoformat() if sale.paid_on else None,
        'paid_amount': f'{sale.paid_amount:.2f}' if sale.paid_amount is not None else None,
        'payment_reference': sale.payment_reference,
    }


@accounting_token_required
@require_GET
def invoice_detail(request, sale_id):
    sale = _invoice_or_none(sale_id)
    if sale is None:
        return JsonResponse({'error': 'invoice not found'}, status=404)
    return JsonResponse(_as_dict(sale))


@accounting_token_required
@require_POST
def invoice_mark_paid(request, sale_id):
    try:
        data = json.loads(request.body or b'{}')
        amount = Decimal(str(data.get('amount'))).quantize(Decimal('0.01'))
        paid_on = datetime.date.fromisoformat(str(data.get('paid_on') or ''))
    except (ValueError, TypeError, InvalidOperation):
        return JsonResponse({'error': 'amount (Dezimalzahl) und paid_on (YYYY-MM-DD) nötig'}, status=400)
    tx_ref = str(data.get('tx_ref') or '').strip()[:200]
    if not tx_ref:
        return JsonResponse({'error': 'tx_ref nötig'}, status=400)

    with transaction.atomic():
        sale = _invoice_or_none(sale_id, lock=True)
        if sale is None:
            return JsonResponse({'error': 'invoice not found'}, status=404)
        if sale.paid_on:
            if sale.payment_reference == tx_ref:
                return JsonResponse({'status': 'already_paid', 'invoice': _as_dict(sale)})
            return JsonResponse({'status': 'already_paid_other', 'invoice': _as_dict(sale)}, status=409)
        if sale.status == Sale.Status.REFUNDED:
            return JsonResponse({'status': 'refunded', 'invoice': _as_dict(sale)}, status=409)
        if amount != sale.total_amount_gross:
            return JsonResponse({'status': 'amount_mismatch', 'invoice': _as_dict(sale)}, status=409)
        sale.paid_on, sale.paid_amount, sale.payment_reference = paid_on, amount, tx_ref
        sale.save(update_fields=['paid_on', 'paid_amount', 'payment_reference'])
    return JsonResponse({'status': 'marked_paid', 'invoice': _as_dict(sale)})


# ---------------------------------------------------------------------------
# Nachführung: bereits in KLARA verbuchte Zahlungen
# ---------------------------------------------------------------------------

_UMLAUTS = str.maketrans({'Ä': 'AE', 'Ö': 'OE', 'Ü': 'UE', 'ß': 'SS'})


def _compact_variants(text: str) -> set:
    """Grossbuchstaben ohne Leerzeichen/Satzzeichen, Umlaute als AE und als A."""
    up = (text or '').upper()
    plain = unicodedata.normalize('NFKD', up).encode('ascii', 'ignore').decode()
    return {re.sub(r'[^A-Z0-9]', '', v) for v in (up.translate(_UMLAUTS), plain)}


def name_in_text(last_name: str, text: str) -> bool:
    """Nachname (oder ein Teil eines Doppelnamens, ab 3 Zeichen) im Banktext."""
    parts = [last_name] + re.split(r'[\s\-]+', last_name or '')
    names = {n for p in parts for n in _compact_variants(p) if len(n) >= 3}
    texts = _compact_variants(text)
    return bool(names) and any(n in t for n in names for t in texts)


def _scor_ids(title: str) -> set:
    """Sale-IDs aus gültigen SupportElle-Referenzen im Text (mit oder ohne Vierergruppen)."""
    compact = re.sub(r'\s+', '', (title or '').upper())
    return {sid for m in re.findall(r'RF\d{2}SE\d{10}', compact) if (sid := sale_id_from_reference(m))}


def _text_ids(title: str) -> set:
    upper = (title or '').upper()
    return {int(m) for m in re.findall(r'RECHNUNG\s*(?:NR\.?|#)?\s*:?\s*(\d+)(?!\d)', upper)}


def match_bookings(sales, bookings, confirm=None):
    """(eindeutige Paare [(sale, booking)], unklare [(sale, [bookings], grund)])."""
    open_sales = {s.id: s for s in sales if s.invoice_payment_state == 'open'}
    candidates = {}
    for b in bookings:
        title = b.get('title') or ''
        if 'SAMMELGUTSCHRIFT' in title.upper():
            continue
        for sid in _scor_ids(title) | _text_ids(title):
            if sid in open_sales:
                candidates.setdefault(sid, []).append(b)

    matched, unclear, used = [], [], set()
    for sid, found in sorted(candidates.items()):
        sale = open_sales[sid]
        ok = []
        for b in found:
            amount = Decimal(str(b.get('totalAmount'))).quantize(Decimal('0.01'))
            on = datetime.date.fromisoformat(b['bookingDate'][:10])
            # Referenz ist eindeutig; die blosse Nummer im Text braucht zusätzlich den Namen.
            if amount != sale.total_amount_gross or on < sale.date.date():
                continue
            if sid in _scor_ids(b['title']) or name_in_text(sale.customer_last_name, b['title']):
                ok.append(b)
            elif not sale.customer_last_name.strip() and confirm is not None and confirm(b):
                ok.append(b)
        if len(ok) == 1 and ok[0]['id'] not in used:
            used.add(ok[0]['id'])
            matched.append((sale, ok[0]))
        else:
            reason = 'mehrere passende Zahlungen' if len(ok) > 1 else 'Betrag/Name/Datum passen nicht'
            unclear.append((sale, found, reason))
    return matched, unclear


def match_by_name(sale, bookings, used_ids, confirm):
    """Zweiter Durchgang ohne Rechnungsnummer: (booking, '') oder (None, grund).

    Nachname im Banktext, exakter Betrag, nicht vor dem Rechnungsdatum, Buchung noch keiner
    Rechnung zugeordnet und von ``confirm`` bestätigt (Gegenzeile 3000 „Erlös SupportElle“).
    """
    if not sale.customer_last_name.strip():
        return None, 'kein Name in Stock Keeper'
    found = []
    for b in bookings:
        if b['id'] in used_ids:
            continue
        amount = Decimal(str(b.get('totalAmount'))).quantize(Decimal('0.01'))
        on = datetime.date.fromisoformat(b['bookingDate'][:10])
        if amount == sale.total_amount_gross and on >= sale.date.date() \
                and name_in_text(sale.customer_last_name, b.get('title') or ''):
            found.append(b)
    if not found:
        return None, 'keine Zahlung mit Name + Betrag'
    if len(found) > 1:
        return None, f'mehrere Zahlungen mit Name + Betrag ({", ".join(str(b["id"]) for b in found)})'
    if not confirm(found[0]):
        return None, f'Zahlung #{found[0]["id"]} nicht auf 3000 „Erlös SupportElle“ gebucht'
    return found[0], ''
