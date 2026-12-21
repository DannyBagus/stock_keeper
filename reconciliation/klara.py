"""
KLARA REST-Client für die Umsatzbuchung eines SumUp-Abgleichs (Engine v2).

Gebucht wird nur nach Freigabe in Stock Keeper (SSO-Login + Berechtigung
reconciliation.post_to_klara) und nur, wenn der Abgleich vollständig aufgeht.

  POST /core/v1/bookings                                 Buchung erfassen
  GET  /core/v1/accounting/accounts/{code}/statement     Kontoblatt (Duplikat-Sperre)
  GET  /core/v1/bank-transactions                        offene (nicht abgeglichene) Bankbewegungen
  POST /core/v1/bank-transactions/{id}/reconciliation    Bankbewegung abgleichen (mode BOOKING)

Die Gutschrift (1020 / 1101) wird seit 19.12.2026 per API im Bankabgleich auf 1101
zugeordnet. Der Beleg-Upload per API-Key ist KLARA-seitig defekt
(Stand 10.11.2026) → PDF wird in KLARA von Hand angehängt.
"""

import logging
from datetime import timedelta
from decimal import Decimal

import requests
from django.conf import settings

logger = logging.getLogger(__name__)


class KlaraError(Exception):
    pass


class KlaraClient:
    def __init__(self):
        self.base = getattr(settings, 'KLARA_API_BASE', 'https://api.klara.ch/core/v1').rstrip('/')
        key = getattr(settings, 'KLARA_API_KEY', '')
        if not key:
            raise KlaraError("KLARA_API_KEY ist nicht konfiguriert")
        self.session = requests.Session()
        self.session.headers.update({
            'X-API-KEY': key,
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        })

    def _request(self, method, path, **kwargs):
        try:
            resp = self.session.request(method, f"{self.base}{path}", timeout=30, **kwargs)
        except requests.RequestException as e:
            raise KlaraError(f"KLARA nicht erreichbar: {e}")
        if resp.status_code >= 400:
            try:
                body = resp.json()
                parts = [body.get('message'), body.get('detail'),
                         f"[{body['code']}]" if body.get('code') else None]
                detail = ' – '.join(x for x in parts if x) or resp.text
            except (ValueError, AttributeError):
                detail = resp.text
            raise KlaraError(f"KLARA HTTP {resp.status_code}: {str(detail)[:500]}")
        return resp.json() if resp.content else {}

    def statement_lines(self, account_code: int, date_from, date_to) -> list[dict]:
        lines, offset = [], 0
        while True:
            data = self._request('GET', f"/accounting/accounts/{account_code}/statement", params={
                'date-from': date_from.isoformat(), 'date-to': date_to.isoformat(),
                'limit': 100, 'offset': offset,
            })
            batch = data.get('lines') or []
            lines.extend(batch)
            if len(batch) < 100:
                return lines
            offset += 100

    def create_booking(self, booking: dict, internal_comment: str) -> int:
        day = f"{booking['date'].isoformat()}T00:00:00Z"
        payload = {
            'documentDate': day,
            'bookingDate': day,
            'internalComment': internal_comment,
            'bookingStatus': 'BOOKED',  # Pflichtfeld seit Dez. 2026 (BOOKED | PLANNED)
            'bookingDetails': [
                {
                    'seq': n,
                    'accountCode': line['account'],
                    'crdrType': line['side'],
                    'amount': float(line['amount']),
                    'description': line['text'],
                    'tags': line['tag'],
                    'bookingTypeCode': 'GENERAL_LEDGER',
                }
                for n, line in enumerate(booking['lines'], start=1)
            ],
        }
        data = self._request('POST', '/bookings', json=payload)
        booking_id = data.get('id') or (data.get('booking') or {}).get('id')
        if not booking_id:
            raise KlaraError(f"KLARA hat keine Buchungs-ID geliefert: {str(data)[:300]}")
        return int(booking_id)


    def get_booking(self, booking_id: int) -> dict:
        return self._request('GET', f"/bookings/{int(booking_id)}")

    def search_bookings(self, search_key: str, date_from, amount=None,
                        page_size: int = 100, max_pages: int = 100) -> list[dict]:
        """Buchungsjournal-Suche (nur Kopf: id, bookingDate, title, totalAmount), neueste zuerst."""
        out = []
        params = {'search-key': search_key, 'booking-date-from': date_from.isoformat(), 'limit': page_size}
        if amount is not None:
            params.update({'amount-from': str(amount), 'amount-to': str(amount)})
        for page in range(max_pages):
            data = self._request('GET', '/bookings', params={**params, 'offset': page * page_size})
            batch = data if isinstance(data, list) else []
            out.extend(batch)
            if len(batch) < page_size:
                return out
        raise KlaraError(f"Mehr als {max_pages * page_size} Buchungen für '{search_key}' – Notbremse")

    def open_bank_transactions(self) -> list[dict]:
        """Offene Bankbewegungen (KLARA liefert nur noch nicht abgeglichene)."""
        data = self._request('GET', '/bank-transactions')
        return data if isinstance(data, list) else (data.get('items') or data.get('content') or [])

    def reconcile_bank_transaction(self, transaction_id: int, lines: list[dict]) -> dict:
        """Gleicht eine Bankbewegung mit einer neuen Gegenbuchung ab (Bankseite setzt KLARA)."""
        payload = {
            'mode': 'BOOKING',
            'booking': {
                'lines': [
                    {
                        'accountCode': line['account'],
                        'amount': float(line['amount']),
                        'description': line['text'],
                        'tags': line['tag'],
                        'bookingTypeCode': 'GENERAL_LEDGER',  # Pflicht (wie bei /bookings)
                    }
                    for line in lines
                ],
            },
        }
        return self._request('POST', f"/bank-transactions/{transaction_id}/reconciliation", json=payload)


def find_payout_bank_transaction(client: KlaraClient, payout) -> dict | None:
    """
    Die offene KLARA-Bankbewegung dieser Auszahlung: Gutschrift, exakter Betrag und
    PID der SumUp-Referenz in der Bankmitteilung. None = nicht (mehr) offen.
    """
    pid = payout_marker(payout).strip('()')
    if not pid:
        raise KlaraError("Abgleich hat keine SumUp-Referenz — Bankbewegung nicht eindeutig.")
    hits = [
        t for t in client.open_bank_transactions()
        if t.get('direction') == 'CREDIT'
        and Decimal(str(t.get('amount'))) == payout.bank_credit_amount
        and pid in ' '.join(str(t.get(k) or '') for k in
                            ('remittanceText', 'paymentReference', 'additionalInfo'))
    ]
    if len(hits) > 1:
        raise KlaraError(f"Mehrere offene Bankbewegungen passen zu {pid}: "
                         f"{', '.join(str(t['id']) for t in hits)}")
    return hits[0] if hits else None


def find_bank_booking_id(client: KlaraClient, payout, clearing_account: int = 1101) -> int | None:
    """Buchungs-ID des Bankabgleichs: Haben-Zeile auf 1101 am Gutschriftstag mit PID im Text."""
    pid = payout_marker(payout).strip('()')
    day = payout.bank_credit_date
    for line in client.statement_lines(clearing_account, day, day):
        if (pid and pid in (line.get('description') or '')
                and Decimal(str(line.get('creditAmount') or 0)) == payout.bank_credit_amount):
            return line.get('bookingId')
    return None


def payout_marker(payout) -> str:
    """Kennung im Buchungstext, z. B. '(PID1871758)'."""
    ref = payout.sumup_reference or ''
    parts = ref.split()
    return f"({parts[1]})" if ref.startswith('SUMUP ') and len(parts) > 1 else ref


def find_existing_bookings(client: KlaraClient, payout, bookings, clearing_account: int) -> list[int]:
    """Bereits in KLARA vorhandene Umsatzbuchungen dieser Auszahlung (Duplikat-Sperre)."""
    if not bookings:
        return []
    marker = payout_marker(payout)
    dates = [b['date'] for b in bookings]
    lines = client.statement_lines(clearing_account, min(dates) - timedelta(days=1),
                                   max(dates) + timedelta(days=1))
    return sorted({l.get('bookingId') for l in lines
                   if marker and marker in (l.get('description') or '')})
