"""QR-Referenz (SCOR, ISO 11649) für SupportElle-Rechnungen.

Jede Rechnung (Sale mit payment_method=INVOICE) trägt im QR-Zahlteil die
Gläubigerreferenz ``RF`` + 2 Prüfziffern + ``SE`` + Sale-ID (10-stellig), z. B.
``RF18SE0000000984``. Die Bank liefert sie unverändert im Referenzfeld der
Gutschrift (Typ SCOR). Der Bankabgleich im API-Repo (build_api/supportelle_invoices.py)
erkennt daran eindeutig eine SupportElle-Rechnung und fragt hier nach.

Rechnungen vor 21.12.2026 hatten keine Referenz, nur die Mitteilung „Rechnung <ID>“.
"""
import re

KIND = 'SE'
_REF_RE = re.compile(r'^RF\d{2}SE(\d{10})$')


def _numeric(text: str) -> int:
    return int(''.join(str(int(c, 36)) for c in text))


def scor_reference(sale_id: int) -> str:
    body = f'{KIND}{int(sale_id):010d}'
    check = 98 - _numeric(body + 'RF00') % 97
    return f'RF{check:02d}{body}'


def is_valid(ref: str) -> bool:
    ref = (ref or '').upper().replace(' ', '')
    if not ref.startswith('RF') or len(ref) < 5 or not ref.isalnum():
        return False
    return _numeric(ref[4:] + ref[:4]) % 97 == 1


def sale_id_from_reference(ref: str):
    """Sale-ID aus einer gültigen SupportElle-Referenz, sonst None."""
    ref = (ref or '').upper().replace(' ', '')
    m = _REF_RE.match(ref)
    if not m or not is_valid(ref):
        return None
    return int(m.group(1))


def format_reference(ref: str) -> str:
    """'RF18SE0000000984' → 'RF18 SE00 0000 0984' (Darstellung auf dem Zahlteil)."""
    ref = (ref or '').upper().replace(' ', '')
    return ' '.join(ref[i:i + 4] for i in range(0, len(ref), 4))
