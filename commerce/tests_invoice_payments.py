"""Tests: Zahlungsstatus von Rechnungsverkäufen (Sale.payment_method=INVOICE).

    docker exec -e DJANGO_SETTINGS_MODULE=stock_keeper.settings.test stock_keeper_web \
        python manage.py test commerce.tests_invoice_payments
"""
import datetime
import json
from decimal import Decimal

from django.test import TestCase, override_settings

from commerce import invoice_reference as ir
from commerce import utils
from commerce.invoice_payments import match_bookings, match_by_name
from commerce.models import Sale

TOKEN = 'test-accounting-token'
AUTH = {'HTTP_AUTHORIZATION': f'Token {TOKEN}'}


def invoice_sale(total='130.00', first='Viviane', last='Sprecher', **kw):
    defaults = dict(payment_method=Sale.PaymentMethod.INVOICE, total_amount_gross=Decimal(total),
                    customer_first_name=first, customer_last_name=last, customer_city='Küsnacht')
    defaults.update(kw)
    return Sale.objects.create(**defaults)


class ReferenceTests(TestCase):
    def test_referenz_ist_gueltige_iso11649(self):
        ref = ir.scor_reference(957)
        self.assertTrue(ref.startswith('RF'))
        self.assertTrue(ref.endswith('SE0000000957'))
        self.assertTrue(ir.is_valid(ref))
        self.assertEqual(ir.sale_id_from_reference(ref), 957)

    def test_falsche_pruefziffer_und_fremde_referenzen(self):
        ref = ir.scor_reference(957)
        broken = ref[:2] + ('00' if ref[2:4] != '00' else '01') + ref[4:]
        self.assertIsNone(ir.sale_id_from_reference(broken))
        self.assertIsNone(ir.sale_id_from_reference('RF93RD20260001'))   # Workbench-Rechnung
        self.assertIsNone(ir.sale_id_from_reference(''))

    def test_leerzeichen_und_kleinbuchstaben(self):
        ref = ir.scor_reference(984)
        self.assertEqual(ir.sale_id_from_reference(ir.format_reference(ref).lower()), 984)
        self.assertEqual(ir.format_reference('RF49SE0000000984'), 'RF49 SE00 0000 0984')

    def test_qr_zahlteil_mit_scor_referenz(self):
        sale = invoice_sale()
        payload = utils.format_swiss_qr_content(sale, sale.customer_data_dict()).split('\n')
        i = payload.index('SCOR')
        self.assertEqual(payload[i + 1], ir.scor_reference(sale.id))
        self.assertNotIn('NON', payload)
        self.assertEqual(payload[i + 2], f'Rechnung {sale.id}')


class PaymentStateTests(TestCase):
    def test_lebenszyklus(self):
        sale = invoice_sale()
        self.assertEqual(sale.invoice_payment_state, 'open')
        sale.paid_on = datetime.date(2026, 12, 16)
        self.assertEqual(sale.invoice_payment_state, 'paid')
        sale.status = Sale.Status.REFUNDED
        self.assertEqual(sale.invoice_payment_state, 'refunded')
        cash = Sale(payment_method=Sale.PaymentMethod.CASH)
        self.assertEqual(cash.invoice_payment_state, 'na')


@override_settings(ACCOUNTING_API_TOKEN=TOKEN)
class InvoiceApiTests(TestCase):
    def setUp(self):
        self.sale = invoice_sale()

    def get(self, sale_id, **auth):
        return self.client.get(f'/api/invoices/{sale_id}', **(auth or AUTH))

    def pay(self, sale_id, amount='130.00', tx_ref='klara-bank-tx:13053', paid_on='2026-12-16'):
        return self.client.post(f'/api/invoices/{sale_id}/mark-paid', content_type='application/json',
                                data=json.dumps({'amount': amount, 'paid_on': paid_on, 'tx_ref': tx_ref}), **AUTH)

    def test_token_pflicht(self):
        self.assertEqual(self.client.get(f'/api/invoices/{self.sale.id}').status_code, 401)
        self.assertEqual(self.get(self.sale.id, HTTP_AUTHORIZATION='Token falsch').status_code, 401)

    @override_settings(ACCOUNTING_API_TOKEN='')
    def test_ohne_konfigurierten_token_gesperrt(self):
        self.assertEqual(self.get(self.sale.id).status_code, 401)

    def test_rechnung_lesen(self):
        body = self.get(self.sale.id).json()
        self.assertEqual(body['sale_id'], self.sale.id)
        self.assertEqual(body['total_gross'], '130.00')
        self.assertEqual(body['payment_state'], 'open')
        self.assertEqual(body['customer_last_name'], 'Sprecher')
        self.assertEqual(body['reference'], ir.scor_reference(self.sale.id))

    def test_kein_rechnungsverkauf_404(self):
        cash = Sale.objects.create(payment_method=Sale.PaymentMethod.CASH, total_amount_gross=Decimal('5'))
        self.assertEqual(self.get(cash.id).status_code, 404)
        self.assertEqual(self.get(999999).status_code, 404)
        self.assertEqual(self.pay(cash.id).status_code, 404)

    def test_als_bezahlt_markieren(self):
        resp = self.pay(self.sale.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['status'], 'marked_paid')
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.paid_on, datetime.date(2026, 12, 16))
        self.assertEqual(self.sale.paid_amount, Decimal('130.00'))
        self.assertEqual(self.sale.payment_reference, 'klara-bank-tx:13053')

    def test_gleiche_zahlung_nochmals_ist_idempotent(self):
        self.pay(self.sale.id)
        resp = self.pay(self.sale.id)
        self.assertEqual((resp.status_code, resp.json()['status']), (200, 'already_paid'))

    def test_andere_zahlung_auf_bezahlte_rechnung_409(self):
        self.pay(self.sale.id)
        resp = self.pay(self.sale.id, tx_ref='klara-bank-tx:99999')
        self.assertEqual((resp.status_code, resp.json()['status']), (409, 'already_paid_other'))
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.payment_reference, 'klara-bank-tx:13053')

    def test_betrag_falsch_409(self):
        resp = self.pay(self.sale.id, amount='120.00')
        self.assertEqual((resp.status_code, resp.json()['status']), (409, 'amount_mismatch'))
        self.sale.refresh_from_db()
        self.assertIsNone(self.sale.paid_on)

    def test_stornierte_rechnung_409(self):
        Sale.objects.filter(pk=self.sale.pk).update(status=Sale.Status.REFUNDED)
        resp = self.pay(self.sale.id)
        self.assertEqual((resp.status_code, resp.json()['status']), (409, 'refunded'))

    def test_ungueltige_anfrage_400(self):
        resp = self.client.post(f'/api/invoices/{self.sale.id}/mark-paid', content_type='application/json',
                                data=json.dumps({'amount': 'x', 'paid_on': '2026-12-16', 'tx_ref': 'a'}), **AUTH)
        self.assertEqual(resp.status_code, 400)
        resp = self.pay(self.sale.id, tx_ref='')
        self.assertEqual(resp.status_code, 400)
        resp = self.pay(self.sale.id, paid_on='16.12.2026')
        self.assertEqual(resp.status_code, 400)


def booking(id, title, amount, date='2026-12-16'):
    return {'id': id, 'title': title, 'totalAmount': amount, 'bookingDate': date}


class BackfillMatchTests(TestCase):
    def setUp(self):
        self.s957 = invoice_sale('130.00', 'Viviane', 'Sprecher', date=datetime.datetime(2026, 12, 5, 15, 10,
                                                                                         tzinfo=datetime.timezone.utc))
        self.s984 = invoice_sale('19.95', 'Katarina', 'Aleksic', date=datetime.datetime(2026, 12, 17, 10, 1,
                                                                                        tzinfo=datetime.timezone.utc))
        self.sales = [self.s957, self.s984]

    def text(self, name, nr):
        return f'GUTSCHRIFT AUFTRAGGEBER: {name} BASEL MITTEILUNGEN: RECHNUNG {nr} REFERENZEN: NOTPROVIDED'

    def test_nummer_betrag_name(self):
        bookings = [booking(1, self.text('VIVIANE PATRICIA SPRECHER', self.s957.id), 130.0),
                    booking(2, self.text('ALEKSIC KATARINA', self.s984.id), 19.95, '2026-12-18')]
        matched, unclear = match_bookings(self.sales, bookings)
        self.assertEqual({(s.id, b['id']) for s, b in matched}, {(self.s957.id, 1), (self.s984.id, 2)})
        self.assertEqual(unclear, [])

    def test_umlaute_und_zerstueckelter_name(self):
        sale = invoice_sale('99.00', 'Jürg', 'Müller',
                            date=datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc))
        matched, _ = match_bookings([sale], [booking(3, self.text('JUERG MU ELLER', sale.id), 99.0)])
        self.assertEqual(len(matched), 1)

    def test_doppelname_ein_teil_genuegt(self):
        sale = invoice_sale('159.00', 'Anna', 'Cajacob-Bamatter',
                            date=datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc))
        matched, _ = match_bookings([sale], [booking(9, self.text('ANNA BAMATTER', sale.id), 159.0, '2026-06-29')])
        self.assertEqual(len(matched), 1)

    def test_betrag_oder_name_falsch_nur_unklar(self):
        bookings = [booking(1, self.text('VIVIANE SPRECHER', self.s957.id), 120.0),
                    booking(2, self.text('ANNA ANDERE', self.s984.id), 19.95)]
        matched, unclear = match_bookings(self.sales, bookings)
        self.assertEqual(matched, [])
        self.assertEqual(len(unclear), 2)

    def test_nummer_muss_ganz_passen(self):
        title = self.text('VIVIANE SPRECHER', f'{self.s957.id}1')
        matched, _ = match_bookings(self.sales, [booking(1, title, 130.0)])
        self.assertEqual(matched, [])

    def test_zahlung_vor_rechnung_und_sammelgutschrift_ignoriert(self):
        early = booking(1, self.text('VIVIANE SPRECHER', self.s957.id), 130.0, '2026-12-01')
        sammel = booking(2, 'SAMMELGUTSCHRIFT ' + self.text('VIVIANE SPRECHER', self.s957.id), 130.0)
        matched, _ = match_bookings(self.sales, [early, sammel])
        self.assertEqual(matched, [])

    def test_doppelte_zahlung_wird_nicht_doppelt_zugeordnet(self):
        t = self.text('VIVIANE SPRECHER', self.s957.id)
        matched, unclear = match_bookings(self.sales, [booking(1, t, 130.0), booking(2, t, 130.0)])
        self.assertEqual(matched, [])
        self.assertEqual(len(unclear), 1)

    def test_scor_referenz_im_text(self):
        ref = ir.format_reference(ir.scor_reference(self.s984.id))
        title = f'GUTSCHRIFT AUFTRAGGEBER: IRGENDWER REFERENZEN: {ref}'
        matched, _ = match_bookings(self.sales, [booking(5, title, 19.95, '2026-12-18')])
        self.assertEqual([(s.id, b['id']) for s, b in matched], [(self.s984.id, 5)])

    def test_ohne_namen_nur_mit_bestaetigung(self):
        sale = invoice_sale('159.00', '', '', date=datetime.datetime(2026, 1, 10, tzinfo=datetime.timezone.utc))
        b = booking(7, f'GUTSCHRIFT AUFTRAGGEBER: LANI MESSNER MITTEILUNGEN: RECHNUNG {sale.id}', 159.0, '2026-01-20')
        self.assertEqual(match_bookings([sale], [b])[0], [])
        self.assertEqual(match_bookings([sale], [b], confirm=lambda bk: False)[0], [])
        matched, _ = match_bookings([sale], [b], confirm=lambda bk: bk['id'] == 7)
        self.assertEqual([(s.id, bk['id']) for s, bk in matched], [(sale.id, 7)])

    def test_mit_namen_keine_bestaetigung_statt_name(self):
        b = booking(1, self.text('ANNA ANDERE', self.s957.id), 130.0)
        self.assertEqual(match_bookings(self.sales, [b], confirm=lambda bk: True)[0], [])

    def test_bezahlte_und_stornierte_uebersprungen(self):
        self.s957.paid_on = datetime.date(2026, 12, 16)
        self.s957.save()
        Sale.objects.filter(pk=self.s984.pk).update(status=Sale.Status.REFUNDED)
        sales = list(Sale.objects.filter(pk__in=[self.s957.pk, self.s984.pk]))
        bookings = [booking(1, self.text('VIVIANE SPRECHER', self.s957.id), 130.0),
                    booking(2, self.text('ALEKSIC KATARINA', self.s984.id), 19.95)]
        matched, _ = match_bookings(sales, bookings)
        self.assertEqual(matched, [])


class MatchByNameTests(TestCase):
    """Zweiter Durchgang: Zahlung ohne Rechnungsnummer, gefunden über Nachname + Betrag."""

    def setUp(self):
        self.sale = invoice_sale('99.00', 'Monika', 'Chilf',
                                 date=datetime.datetime(2026, 7, 23, tzinfo=datetime.timezone.utc))
        self.ok = lambda b: True

    def b(self, id, name='MONIKA CHILF', amount=99.0, date='2026-07-30'):
        return booking(id, f'GUTSCHRIFT AUFTRAGGEBER: {name} OBERWIL MITTEILUNGEN: MILCHPUMPE', amount, date)

    def test_eindeutig(self):
        self.assertEqual(match_by_name(self.sale, [self.b(1)], set(), self.ok), (self.b(1), ''))

    def test_bestaetigung_noetig(self):
        found, reason = match_by_name(self.sale, [self.b(1)], set(), lambda b: False)
        self.assertIsNone(found)
        self.assertIn('Erlös SupportElle', reason)

    def test_schon_verwendet_falscher_name_betrag_datum(self):
        self.assertIsNone(match_by_name(self.sale, [self.b(1)], {1}, self.ok)[0])
        self.assertIsNone(match_by_name(self.sale, [self.b(2, name='ANNA ANDERE')], set(), self.ok)[0])
        self.assertIsNone(match_by_name(self.sale, [self.b(3, amount=98.0)], set(), self.ok)[0])
        self.assertIsNone(match_by_name(self.sale, [self.b(4, date='2026-07-01')], set(), self.ok)[0])

    def test_mehrdeutig(self):
        found, reason = match_by_name(self.sale, [self.b(1), self.b(2, date='2026-08-02')], set(), self.ok)
        self.assertIsNone(found)
        self.assertIn('mehrere', reason)

    def test_ohne_namen_nicht(self):
        sale = invoice_sale('99.00', '', '')
        self.assertIsNone(match_by_name(sale, [self.b(1)], set(), self.ok)[0])


@override_settings(WEBSHOP_API_TOKEN='test-webshop-token')
class WebshopReferenceTests(TestCase):
    def test_webshop_rechnung_liefert_scor_referenz(self):
        from unittest import mock
        sale = invoice_sale(transaction_id='SE-1')
        with mock.patch('commerce.webshop_api._find_existing_sale', return_value=sale), \
                mock.patch('commerce.webshop_api.utils.generate_invoice_pdf', return_value=b'%PDF'):
            resp = self.client.post('/api/webshop/invoices', data=json.dumps({'order_number': 'SE-1'}),
                                    content_type='application/json',
                                    HTTP_AUTHORIZATION='Token test-webshop-token')
        self.assertEqual(resp.json()['qr_reference'], ir.format_reference(ir.scor_reference(sale.id)))


class BackfillCommandTests(TestCase):
    def setUp(self):
        self.sale = invoice_sale('130.00', date=datetime.datetime(2026, 12, 5, tzinfo=datetime.timezone.utc))
        self.bookings = [booking(25700, f'GUTSCHRIFT AUFTRAGGEBER: VIVIANE SPRECHER MITTEILUNGEN: '
                                        f'RECHNUNG {self.sale.id}', 130.0)]
        self.details = {}
        self.by_name = {}   # Suche mit Suchbegriff (exakt wie KLARA: kein Umlaut-Abgleich)

    def by_amount(self, amount):
        # Suche ohne Suchbegriff, nur nach Betrag: alle Buchungen mit diesem Betrag
        return [b for found in self.by_name.values() for b in found
                if amount is not None and Decimal(str(b['totalAmount'])) == Decimal(str(amount))]

    def call(self, *args):
        from io import StringIO
        from unittest import mock
        from django.core.management import call_command
        out = StringIO()
        with mock.patch('commerce.management.commands.backfill_invoice_payments.KlaraClient') as client, \
                mock.patch('commerce.management.commands.backfill_invoice_payments.time.sleep'):
            client.return_value.search_bookings.side_effect = (
                lambda key, since, **kw: self.bookings if key == 'RECHNUNG'
                else self.by_name.get(key, []) if key else self.by_amount(kw.get('amount')))
            client.return_value.get_booking.side_effect = lambda i: self.details.get(i, {})
            call_command('backfill_invoice_payments', *args, stdout=out)
        self.sale.refresh_from_db()
        return out.getvalue()

    def test_vorschau_schreibt_nichts(self):
        out = self.call()
        self.assertIn('Eindeutig bezahlt: 1', out)
        self.assertIsNone(self.sale.paid_on)

    def test_ohne_namen_ueber_erloes_supportelle(self):
        anon = invoice_sale('99.00', '', '', date=datetime.datetime(2026, 1, 13, tzinfo=datetime.timezone.utc))
        other = invoice_sale('60.00', '', '', date=datetime.datetime(2026, 1, 13, tzinfo=datetime.timezone.utc))
        self.bookings += [booking(19532, f'GUTSCHRIFT X MITTEILUNGEN: RECHNUNG {anon.id}', 99.0, '2026-01-14'),
                          booking(19533, f'GUTSCHRIFT Y MITTEILUNGEN: RECHNUNG {other.id}', 60.0, '2026-01-14')]
        line = lambda acc, side, tags: {'accountCode': acc, 'side': side, 'tags': tags}
        self.details = {
            19532: {'lines': [line(1020, 'DEBIT', ['Bankabgleich']), line(3000, 'CREDIT', ['Erlös SupportElle'])]},
            19533: {'lines': [line(1020, 'DEBIT', ['Bankabgleich']), line(3000, 'CREDIT', ['Akupunktur'])]},
        }
        out = self.call('--apply')
        anon.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(anon.payment_reference, 'klara-booking:19532')
        self.assertIsNone(other.paid_on)
        self.assertIn('Eindeutig bezahlt: 2', out)

    def test_zweiter_durchgang_ueber_namen(self):
        late = invoice_sale('99.00', 'Monika', 'Chilf',
                            date=datetime.datetime(2026, 7, 23, tzinfo=datetime.timezone.utc))
        line = lambda acc, side, tags: {'accountCode': acc, 'side': side, 'tags': tags}
        self.by_name = {'Chilf': [booking(22994, 'GUTSCHRIFT AUFTRAGGEBER: MONIKA CHILF MITTEILUNGEN: PUMPE',
                                          99.0, '2026-07-30')]}
        self.details = {22994: {'lines': [line(1020, 'DEBIT', []), line(3000, 'CREDIT', ['Erlös SupportElle'])]}}
        out = self.call('--apply')
        late.refresh_from_db()
        self.assertEqual(late.payment_reference, 'klara-booking:22994')
        self.assertIn('über Name + Betrag: 1', out)

    def test_zweiter_durchgang_umlaute_und_abkuerzung(self):
        # Bank schreibt ü/ö als UE/OE, Mitteilung nur „RG <Nr>“. Die KLARA-Suche mit dem
        # Nachnamen findet nichts, deshalb nach Betrag suchen und den Namen selbst prüfen.
        sale = invoice_sale('99.00', 'Lea', 'Grünhölzli',
                            date=datetime.datetime(2026, 9, 1, tzinfo=datetime.timezone.utc))
        line = lambda acc, side, tags: {'accountCode': acc, 'side': side, 'tags': tags}
        title = (f'GUTSCHRIFT AUFTRAGGEBER: LEA GRUENHOELZLI MUSTERWEG 1 CH 4000 BASEL '
                 f'MITTEILUNGEN: RG {sale.id} REFERENZEN: NOTPROVIDED RF180001')
        self.by_name = {'LEA GRUENHOELZLI': [booking(23543, title, 99.0, '2026-09-07')],
                        'ANDERE': [booking(23544, 'GUTSCHRIFT AUFTRAGGEBER: ANNA ANDERE', 99.0, '2026-09-08')]}
        self.details = {23543: {'lines': [line(1020, 'DEBIT', []), line(3000, 'CREDIT', ['Erlös SupportElle'])]},
                        23544: {'lines': [line(1020, 'DEBIT', []), line(3000, 'CREDIT', ['Erlös SupportElle'])]}}
        self.call('--apply')
        sale.refresh_from_db()
        self.assertEqual(sale.payment_reference, 'klara-booking:23543')
        self.assertEqual(sale.paid_on, datetime.date(2026, 9, 7))

    def test_referenz_mit_notiz_bricht_nicht_ab(self):
        # Rechnung 83 trug eine Notiz hinter der Buchungsnummer → ValueError, Lauf 22.12. abgebrochen.
        noted = invoice_sale('60.00', 'Anna', 'Notiz', date=datetime.datetime(2026, 2, 1, tzinfo=datetime.timezone.utc))
        noted.paid_on = datetime.date(2026, 2, 3)
        noted.paid_amount = Decimal('60.00')
        noted.payment_reference = 'klara-booking:19781 (Doppelbuchung #20186 in KLARA prüfen)'
        noted.save()
        self.assertIn('Eindeutig bezahlt: 1', self.call())

    def test_apply_traegt_ein(self):
        self.call('--apply')
        self.assertEqual(self.sale.paid_on, datetime.date(2026, 12, 16))
        self.assertEqual(self.sale.payment_reference, 'klara-booking:25700')
        self.assertEqual(self.sale.invoice_payment_state, 'paid')
