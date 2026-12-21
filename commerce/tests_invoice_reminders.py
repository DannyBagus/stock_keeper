"""Tests: automatische Zahlungserinnerungen für offene Rechnungen.

    docker exec -e DJANGO_SETTINGS_MODULE=stock_keeper.settings.test stock_keeper_web \
        python manage.py test commerce.tests_invoice_reminders
"""
import datetime
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.test import TestCase

from commerce import invoice_reminders as ir
from commerce.models import Sale

TODAY = datetime.date(2026, 12, 22)


def sale(days_ago, level=0, last_days_ago=None, email='kundin@example.ch', **kw):
    when = datetime.datetime.combine(TODAY - datetime.timedelta(days=days_ago), datetime.time(10),
                                     tzinfo=datetime.timezone.utc)
    s = Sale.objects.create(payment_method=Sale.PaymentMethod.INVOICE, total_amount_gross=Decimal('60.00'),
                            date=when, customer_first_name='Anna', customer_last_name='Muster',
                            customer_email=email, reminder_level=level, **kw)
    if last_days_ago is not None:
        s.last_reminder_at = datetime.datetime.combine(TODAY - datetime.timedelta(days=last_days_ago),
                                                       datetime.time(8), tzinfo=datetime.timezone.utc)
        s.save()
    return s


class DueTests(TestCase):
    def test_erste_erinnerung_nach_30_tagen(self):
        self.assertIsNone(ir.due_level(sale(30), TODAY))
        self.assertEqual(ir.due_level(sale(31), TODAY), 1)

    def test_zweite_nach_45_dritte_nach_50(self):
        self.assertIsNone(ir.due_level(sale(45, level=1, last_days_ago=15), TODAY))
        self.assertEqual(ir.due_level(sale(46, level=1, last_days_ago=15), TODAY), 2)
        self.assertIsNone(ir.due_level(sale(50, level=2, last_days_ago=5), TODAY))
        self.assertEqual(ir.due_level(sale(51, level=2, last_days_ago=5), TODAY), 3)

    def test_nach_der_dritten_nichts_mehr(self):
        self.assertIsNone(ir.due_level(sale(200, level=3, last_days_ago=100), TODAY))

    def test_mindestabstand_fuer_altbestand(self):
        # Rechnung vom Januar: heute die erste, die zweite frühestens 5 Tage später.
        self.assertEqual(ir.due_level(sale(300), TODAY), 1)
        self.assertIsNone(ir.due_level(sale(300, level=1, last_days_ago=1), TODAY))
        self.assertIsNone(ir.due_level(sale(300, level=1, last_days_ago=4), TODAY))
        self.assertEqual(ir.due_level(sale(300, level=1, last_days_ago=5), TODAY), 2)

    def test_nur_offene_rechnungen_mit_mail(self):
        self.assertIsNone(ir.due_level(sale(40, email=''), TODAY))
        self.assertIsNone(ir.due_level(sale(40, paid_on=TODAY), TODAY))
        self.assertIsNone(ir.due_level(sale(40, status=Sale.Status.REFUNDED), TODAY))
        cash = Sale.objects.create(payment_method=Sale.PaymentMethod.CASH, total_amount_gross=Decimal('5'),
                                   date=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc))
        self.assertIsNone(ir.due_level(cash, TODAY))


@mock.patch('commerce.utils.generate_invoice_pdf', return_value=b'%PDF-FAKE')
class SendTests(TestCase):
    def test_mail_mit_kopie_pdf_und_text(self, pdf):
        s = sale(40)
        ok, info = ir.send_reminder(s, 1)
        self.assertTrue(ok, info)
        m = mail.outbox[0]
        self.assertEqual(m.to, ['kundin@example.ch'])
        self.assertEqual(m.cc, ['info@mileja.ch'])
        self.assertIn('Zahlungserinnerung', m.subject)
        self.assertIn(f'#{s.id}', m.subject)
        self.assertEqual(m.attachments[0][0], f'Zahlungserinnerung_{s.id}.pdf')
        self.assertIn('Zahlungserinnerung', m.body)
        self.assertEqual(m.extra_headers['X-Stock-Keeper-Sale-Id'], str(s.id))
        # Gleiche Vorlage wie die Rechnung, nur mit Erinnerungs-Kontext
        reminder = pdf.call_args[1]['reminder']
        self.assertEqual((reminder['level'], reminder['title']), (1, 'Zahlungserinnerung'))

    def test_dritte_heisst_letzte(self, pdf):
        ir.send_reminder(sale(60, level=2, last_days_ago=10), 3)
        self.assertIn('3. Zahlungserinnerung', mail.outbox[0].subject)
        self.assertIn('letzte', mail.outbox[0].body.lower())

    def test_rechnungsmail_unveraendert(self, pdf):
        from commerce.utils import send_invoice_email
        s = sale(1)
        ok, _ = send_invoice_email(s, s.customer_data_dict())
        self.assertTrue(ok)
        self.assertEqual(mail.outbox[0].subject, f'Rechnung #{s.id} - Mileja GmbH')
        self.assertEqual(mail.outbox[0].attachments[0][0], f'Rechnung_{s.id}.pdf')
        self.assertIsNone(pdf.call_args[1].get('reminder'))


class PdfTests(TestCase):
    def test_vorlage_rendert_erinnerung(self):
        from commerce import utils
        s = sale(40)
        html = utils.invoice_pdf_html(s, s.customer_data_dict(), reminder=ir.reminder_context(s, 2, TODAY))
        self.assertIn('2. Zahlungserinnerung', html)
        self.assertIn(f'Rechnung #{s.id}', html)
        self.assertIn('innert 10 Tagen', html)
        self.assertIn('22.12.2026', html)

    def test_rechnung_ohne_erinnerungstext(self):
        from commerce import utils
        s = sale(1)
        html = utils.invoice_pdf_html(s, s.customer_data_dict())
        self.assertNotIn('Zahlungserinnerung', html)
        self.assertIn('Zahlbar innert 30 Tagen', html)


@mock.patch('commerce.utils.generate_invoice_pdf', return_value=b'%PDF-FAKE')
class CommandTests(TestCase):
    def run_cmd(self, *args):
        out = StringIO()
        with mock.patch('commerce.invoice_reminders.today', return_value=TODAY):
            call_command('send_invoice_reminders', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_sendet_nichts(self, pdf):
        s = sale(40)
        out = self.run_cmd('--dry-run')
        self.assertEqual(mail.outbox, [])
        s.refresh_from_db()
        self.assertEqual(s.reminder_level, 0)
        self.assertIn(f'würde senden: 1. Zahlungserinnerung Rechnung {s.id}', out)

    def test_sendet_und_merkt_sich_stufe(self, pdf):
        s = sale(40)
        self.run_cmd()
        s.refresh_from_db()
        self.assertEqual(s.reminder_level, 1)
        self.assertIsNotNone(s.last_reminder_at)
        self.assertEqual(len(mail.outbox), 1)
        # Gleicher Tag nochmals: nichts
        self.run_cmd()
        self.assertEqual(len(mail.outbox), 1)

    def test_fehler_beim_senden_stufe_bleibt(self, pdf):
        s = sale(40)
        with mock.patch('commerce.invoice_reminders.send_reminder', return_value=(False, 'SMTP down')):
            out = self.run_cmd()
        s.refresh_from_db()
        self.assertEqual(s.reminder_level, 0)
        self.assertIn('SMTP down', out)
        self.assertIn('SMTP down', s.invoice_last_error)

    def test_bezahlte_bekommen_keine(self, pdf):
        sale(40, paid_on=TODAY)
        self.run_cmd()
        self.assertEqual(mail.outbox, [])


class AdminLabelTests(TestCase):
    def test_spalte_zeigt_mahnstufe(self):
        from django.contrib.admin.sites import site
        admin = site._registry[Sale]
        self.assertEqual(admin.invoice_payment(sale(40)), 'offen')
        self.assertEqual(admin.invoice_payment(sale(60, level=2, last_days_ago=3)), 'offen · 2. Erinnerung')
