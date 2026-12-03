import io
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User

from . import importing
from .models import Account, ImportBatch, ImportProfile, Transaction

PASSWORD = 'a-long-unique-pass-9'

# Mimics a Swedish bank export: a title line above the header, newest first, running balance,
# and two genuinely identical postings on the same day.
BANK_CSV = (
    '* Transaktioner Period 2025-01-01 2025-01-31\r\n'
    'Radnummer,Datum,Text,Belopp,Saldo\r\n'
    '1,2025-01-03,"Kiosk",-30.00,970.00\r\n'
    '2,2025-01-03,"Kiosk",-30.00,1000.00\r\n'
    '3,2025-01-02,"Lön",1030.50,1030.00\r\n'
)


def csv_upload(text, name='statement.csv', encoding='utf-8'):
    return SimpleUploadedFile(name, text.encode(encoding), content_type='text/csv')



class ParseDateTests(SimpleTestCase):
    def test_auto_and_explicit(self):
        self.assertEqual(importing.parse_date('2025-12-30'), date(2025, 12, 30))
        self.assertEqual(importing.parse_date('2025-12-30 14:03:00'), date(2025, 12, 30))
        self.assertEqual(importing.parse_date('30/12/2025', '%d/%m/%Y'), date(2025, 12, 30))
        self.assertEqual(importing.parse_date('12/30/2025', '%m/%d/%Y'), date(2025, 12, 30))

    def test_errors(self):
        for text, fmt in (('30/12/2025', 'auto'), ('2025-13-40', 'auto'), ('', 'auto'), ('2025-12-30', '%d/%m/%Y')):
            with self.assertRaises(ValueError, msg=text):
                importing.parse_date(text, fmt)


class ReadFileTests(SimpleTestCase):
    def read(self, text, suffix='.csv', encoding='utf-8'):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / f'file{suffix}'
            path.write_bytes(text.encode(encoding))
            return importing.read_rows(path)

    def test_header_row_is_found_below_a_title_line(self):
        rows = self.read(BANK_CSV)
        self.assertEqual(importing.guess_header_row(rows), 2)
        table = importing.extract_table(rows, 2)
        self.assertEqual(table.headers, ['Radnummer', 'Datum', 'Text', 'Belopp', 'Saldo'])
        self.assertEqual(len(table.rows), 3)

    def test_semicolon_file_with_decimal_commas_and_windows_encoding(self):
        text = 'Datum;Text;Belopp\n2025-01-02;Köp åäö;-1 234,50\n2025-01-03;Lön;20 000,00\n'
        rows = self.read(text, encoding='cp1252')
        self.assertEqual(rows[1], ['2025-01-02', 'Köp åäö', '-1 234,50'])

    def test_duplicate_and_blank_headers_are_made_unique(self):
        table = importing.extract_table([['A', 'A', ''], ['1', '2', '3']], 1)
        self.assertEqual(table.headers, ['A', 'A (2)', 'Column 3'])

    def test_unsupported_and_broken_files(self):
        with self.assertRaises(importing.ImportFileError):
            self.read('x', suffix='.pdf')
        with self.assertRaises(importing.ImportFileError):
            self.read('not a zip', suffix='.xlsx')

    def test_guess_mapping_handles_swedish_and_mis_encoded_headers(self):
        guess = importing.guess_mapping(
            ['Radnummer', 'Bokf�ringsdag', 'Transaktionsdag', 'Beskrivning', 'Belopp', 'Bokf�rt saldo']
        )
        self.assertEqual(guess['date_column'], 'Transaktionsdag')
        self.assertEqual(guess['description_column'], 'Beskrivning')
        self.assertEqual(guess['amount_column'], 'Belopp')
        self.assertEqual(guess['balance_column'], 'Bokf�rt saldo')


class ImportLogicTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a@example.com', PASSWORD)
        self.account = Account.objects.create(owner=self.user, name='Main')
        self.mapping = importing.Mapping(
            date_column='Datum', description_column='Text', amount_column='Belopp', balance_column='Saldo'
        )

    def parse(self, text, mapping=None):
        rows = [r for r in __import__('csv').reader(io.StringIO(text))]
        table = importing.extract_table(rows, importing.guess_header_row(rows))
        return importing.classify(self.account, importing.parse_rows(table, mapping or self.mapping))

    def test_identical_postings_in_one_file_are_all_kept(self):
        rows = self.parse(BANK_CSV)
        self.assertEqual(importing.summarise(rows)['new'], 3)
        importing.run_import(self.account, rows, 'a.csv')
        self.assertEqual(self.account.transactions.count(), 3)

    def test_identical_postings_are_kept_even_without_a_balance_column(self):
        mapping = importing.Mapping(date_column='Datum', description_column='Text', amount_column='Belopp')
        rows = self.parse(BANK_CSV, mapping)
        self.assertEqual(importing.summarise(rows)['new'], 3)
        importing.run_import(self.account, rows, 'a.csv')
        again = self.parse(BANK_CSV, mapping)
        self.assertEqual(importing.summarise(again), {'total': 3, 'new': 0, 'duplicate': 3, 'error': 0})

    def test_reimport_and_overlap_only_add_what_is_new(self):
        importing.run_import(self.account, self.parse(BANK_CSV), 'a.csv')
        self.assertEqual(importing.summarise(self.parse(BANK_CSV))['duplicate'], 3)
        longer = BANK_CSV + '4,2025-01-01,"Swish",-40.00,0.00\r\n'
        rows = self.parse(longer)
        self.assertEqual(importing.summarise(rows), {'total': 4, 'new': 1, 'duplicate': 3, 'error': 0})
        importing.run_import(self.account, rows, 'b.csv')
        self.assertEqual(self.account.transactions.count(), 4)

    def test_same_posting_on_another_account_is_not_a_duplicate(self):
        importing.run_import(self.account, self.parse(BANK_CSV), 'a.csv')
        other = Account.objects.create(owner=self.user, name='Other')
        rows = importing.classify(other, importing.parse_rows(
            importing.extract_table([['Datum', 'Text', 'Belopp', 'Saldo'], ['2025-01-03', 'Kiosk', '-30', '970']], 1), self.mapping
        ))
        self.assertEqual(rows[0].status, 'new')

    def test_bad_rows_are_reported_not_imported(self):
        rows = self.parse(BANK_CSV + '5,not a date,Oops,-1,0\r\n6,2025-01-05,No amount,,0\r\n')
        self.assertEqual(importing.summarise(rows), {'total': 5, 'new': 3, 'duplicate': 0, 'error': 2})
        batch = importing.run_import(self.account, rows, 'a.csv')
        self.assertEqual((batch.rows_imported, batch.rows_error), (3, 2))

    def test_debit_credit_columns_and_inverted_sign(self):
        text = 'Datum,Text,Ut,In\n2025-01-02,Rent,5000,\n2025-01-03,Salary,,20000\n'
        mapping = importing.Mapping(date_column='Datum', description_column='Text', debit_column='Ut', credit_column='In')
        rows = self.parse(text, mapping)
        self.assertEqual([r.amount for r in rows], [Decimal('-5000.00'), Decimal('20000.00')])
        inverted = importing.Mapping(date_column='Datum', description_column='Text', debit_column='Ut', credit_column='In', invert_sign=True)
        self.assertEqual([r.amount for r in self.parse(text, inverted)], [Decimal('5000.00'), Decimal('-20000.00')])

    def test_missing_column_is_a_clear_error(self):
        table = importing.extract_table([['Datum', 'Text'], ['2025-01-02', 'x']], 1)
        with self.assertRaisesMessage(importing.ImportFileError, 'Belopp'):
            importing.parse_rows(table, self.mapping)

    def test_raw_row_is_kept(self):
        importing.run_import(self.account, self.parse(BANK_CSV), 'a.csv')
        raw = self.account.transactions.get(description='Lön').raw
        self.assertEqual(raw['Radnummer'], '3')

    def test_deleting_a_batch_removes_its_transactions_only(self):
        manual = Transaction.objects.create(account=self.account, date=date(2025, 1, 1), amount=Decimal('500'))
        batch = importing.run_import(self.account, self.parse(BANK_CSV), 'a.csv')
        batch.delete()
        self.assertEqual(list(self.account.transactions.all()), [manual])


class ImportViewTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings_override = override_settings(FINANCE_UPLOAD_DIR=Path(folder.name))
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.folder = Path(folder.name)
        self.user = User.objects.create_user('a@example.com', PASSWORD)
        self.account = Account.objects.create(owner=self.user, name='Main')
        self.client.force_login(self.user)

    def upload(self, text=BANK_CSV, profile=None, **kwargs):
        return self.client.post(
            reverse('finance:import'),
            {'account': self.account.pk, 'profile': profile.pk if profile else '', 'file': csv_upload(text, **kwargs)},
        )

    def mapping_post(self, token, action='import', **overrides):
        data = {
            'action': action, 'header_row': '2', 'date_column': 'Datum', 'description_column': 'Text',
            'amount_column': 'Belopp', 'balance_column': 'Saldo', 'date_format': 'auto', 'decimal_separator': 'auto',
        }
        data.update(overrides)
        return self.client.post(reverse('finance:import_map', args=[token]), data, follow=True)

    def token_from(self, response):
        return response['Location'].rstrip('/').rsplit('/', 1)[-1]

    def test_import_requires_login(self):
        self.client.logout()
        for name in ('import',):
            response = self.client.get(reverse(f'finance:{name}'))
            self.assertEqual(response.status_code, 302, name)
            self.assertIn('/accounts/login/', response['Location'])

    def test_full_flow_with_preview_then_import(self):
        response = self.upload()
        self.assertEqual(response.status_code, 302)
        token = self.token_from(response)

        page = self.client.get(response['Location'])
        self.assertContains(page, 'value="2"')  # header row guessed below the title line
        self.assertEqual(page.context['form'].initial['amount_column'], 'Belopp')

        preview = self.mapping_post(token, action='preview')
        self.assertEqual(preview.context['summary']['new'], 3)
        self.assertEqual(Transaction.objects.count(), 0)  # preview saves nothing

        done = self.mapping_post(token)
        self.assertRedirects(done, f'{reverse('finance:transactions')}?account={self.account.pk}')
        self.assertEqual(Transaction.objects.count(), 3)
        self.assertEqual(list(self.folder.iterdir()), [])  # temp upload removed

    def test_import_twice_reports_nothing_new(self):
        for _ in range(2):
            token = self.token_from(self.upload())
            done = self.mapping_post(token)
        self.assertEqual(Transaction.objects.count(), 3)
        self.assertContains(done, 'Nothing new to import')

    def test_saved_profile_prefills_next_import(self):
        token = self.token_from(self.upload())
        self.mapping_post(token, save_profile_as='My bank', invert_sign='on')
        profile = ImportProfile.objects.get(name='My bank')
        self.assertEqual((profile.header_row, profile.amount_column, profile.invert_sign), (2, 'Belopp', True))
        self.assertEqual(ImportBatch.objects.get().profile, profile)

        response = self.upload(text=BANK_CSV.replace('Belopp', 'Sum'), profile=profile)
        page = self.client.get(response['Location'])
        self.assertContains(page, 'expects columns this file does not have')  # profile no longer fits

        response = self.upload(profile=profile)
        initial = self.client.get(response['Location']).context['form'].initial
        self.assertEqual((initial['header_row'], initial['date_column'], initial['invert_sign']), (2, 'Datum', True))

    def test_unreadable_upload_is_rejected_on_the_upload_page(self):
        response = self.client.post(
            reverse('finance:import'),
            {'account': self.account.pk, 'file': SimpleUploadedFile('x.xlsx', b'not a zip')},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'valid .xlsx')
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_wrong_extension_rejected(self):
        response = self.client.post(
            reverse('finance:import'), {'account': self.account.pk, 'file': SimpleUploadedFile('x.pdf', b'%PDF')}
        )
        self.assertContains(response, 'Upload a .csv or .xlsx file.')

    def test_xlsx_with_date_cells_imports(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(['TransactionDate', 'Text', 'Amount'])
        sheet.append([date(2025, 1, 3), 'Shop', -99.5])
        buffer = io.BytesIO()
        workbook.save(buffer)
        response = self.client.post(
            reverse('finance:import'),
            {'account': self.account.pk, 'file': SimpleUploadedFile('card.xlsx', buffer.getvalue())},
        )
        token = self.token_from(response)
        self.mapping_post(token, header_row='1', date_column='TransactionDate', description_column='Text', amount_column='Amount', balance_column='')
        transaction = Transaction.objects.get()
        self.assertEqual((transaction.date, transaction.amount), (date(2025, 1, 3), Decimal('-99.50')))

    def test_cancel_removes_the_upload(self):
        token = self.token_from(self.upload())
        self.assertEqual(len(list(self.folder.iterdir())), 1)
        self.client.post(reverse('finance:import_cancel', args=[token]))
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(self.client.get(reverse('finance:import_map', args=[token])).status_code, 404)

    def test_another_user_cannot_use_the_import_token_or_see_the_data(self):
        token = self.token_from(self.upload())
        self.mapping_post(token)
        token = self.token_from(self.upload(text=BANK_CSV.replace('Kiosk', 'Shop')))
        intruder = User.objects.create_user('b@example.com', PASSWORD)
        self.client.force_login(intruder)
        self.assertEqual(self.client.get(reverse('finance:import_map', args=[token])).status_code, 404)
        self.assertEqual(self.client.get(reverse('finance:transactions')).context['page'].paginator.count, 0)
        self.assertEqual(len(self.client.get(reverse('finance:dashboard')).context['accounts']), 0)

    def test_cannot_import_into_someone_elses_account(self):
        other = Account.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='Theirs')
        response = self.client.post(
            reverse('finance:import'), {'account': other.pk, 'file': csv_upload(BANK_CSV)}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors['account'])
