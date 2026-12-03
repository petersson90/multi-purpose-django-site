from datetime import date
from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User

from .models import Account, Category, Transaction
from .parsing import parse_amount

PASSWORD = 'a-long-unique-pass-9'


class ParseAmountTests(SimpleTestCase):
    def test_formats(self):
        cases = {
            '1 234,56': '1234.56',
            '1 234,56': '1234.56',
            '-1.234,56': '-1234.56',
            '1,234.56': '1234.56',
            '−250,00': '-250.00',
            '250,00-': '-250.00',
            '(250.00)': '-250.00',
            '+12': '12.00',
            '1 200 kr': '1200.00',
            -6156.74: '-6156.74',
            5: '5.00',
        }
        for raw, expected in cases.items():
            self.assertEqual(parse_amount(raw), Decimal(expected), raw)

    def test_explicit_separator_resolves_ambiguity(self):
        self.assertEqual(parse_amount('1,234', ','), Decimal('1.23'))
        self.assertEqual(parse_amount('1,234', '.'), Decimal('1234.00'))

    def test_empty_is_none_and_garbage_raises(self):
        self.assertIsNone(parse_amount(''))
        self.assertIsNone(parse_amount(None))
        for bad in ('abc', 'NaN', 'Infinity', True):
            with self.assertRaises(ValueError, msg=bad):
                parse_amount(bad)


class FinanceViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a@example.com', PASSWORD)
        self.account = Account.objects.create(owner=self.user, name='Main')
        self.client.force_login(self.user)

    def add(self, day, description, amount, account=None):
        return Transaction.objects.create(
            account=account or self.account, date=day, description=description, amount=Decimal(amount)
        )

    def test_pages_require_login(self):
        self.client.logout()
        for name in ('dashboard', 'transactions', 'account_create', 'transaction_create'):
            response = self.client.get(reverse(f'finance:{name}'))
            self.assertEqual(response.status_code, 302, name)
            self.assertIn('/accounts/login/', response['Location'])

    def test_dashboard_total_starts_from_an_opening_balance_transaction(self):
        self.add(date(2025, 1, 1), 'Opening balance', '1000.00')
        self.add(date(2025, 1, 3), 'Kiosk', '-30.00')
        self.add(date(2025, 1, 4), 'Salary', '1030.50')
        empty = Account.objects.create(owner=self.user, name='Empty')
        accounts = {a.name: a for a in self.client.get(reverse('finance:dashboard')).context['accounts']}
        self.assertEqual(accounts['Main'].total, Decimal('2000.50'))
        self.assertEqual(accounts['Main'].transaction_count, 3)
        self.assertEqual(accounts['Main'].last_date, date(2025, 1, 4))
        self.assertEqual((accounts['Empty'].total, accounts['Empty'].transaction_count), (Decimal('0'), 0))
        self.assertEqual(empty.transactions.count(), 0)

    def test_users_only_see_their_own_data(self):
        self.add(date(2025, 1, 3), 'Kiosk', '-30.00')
        self.client.force_login(User.objects.create_user('b@example.com', PASSWORD))
        self.assertEqual(self.client.get(reverse('finance:transactions')).context['page'].paginator.count, 0)
        self.assertEqual(len(self.client.get(reverse('finance:dashboard')).context['accounts']), 0)

    def test_transaction_list_filters(self):
        other = Account.objects.create(owner=self.user, name='Card')
        self.add(date(2025, 1, 2), 'Kiosk', '-30.00')
        self.add(date(2025, 1, 3), 'Kiosk', '-30.00')
        self.add(date(2025, 1, 3), 'Salary', '1000.00', account=other)
        url = reverse('finance:transactions')
        self.assertEqual(self.client.get(url).context['page'].paginator.count, 3)
        self.assertEqual(self.client.get(url, {'q': 'kiosk'}).context['page'].paginator.count, 2)
        self.assertEqual(self.client.get(url, {'account': other.pk}).context['total'], Decimal('1000.00'))
        self.assertEqual(self.client.get(url, {'date_from': '2025-01-03'}).context['total'], Decimal('970.00'))
        self.assertEqual(self.client.get(url, {'date_to': '2025-01-02'}).context['total'], Decimal('-30.00'))

    def test_transaction_list_is_paginated(self):
        for day in range(1, 61):
            self.add(date(2025, 1, 1), f'Row {day}', '1.00')
        context = self.client.get(reverse('finance:transactions'), {'page': 2}).context
        self.assertEqual((context['page'].paginator.num_pages, len(context['page'].object_list)), (2, 10))

    def test_new_account(self):
        self.client.post(reverse('finance:account_create'), {'name': 'Savings', 'kind': 'bank', 'currency': 'sek'})
        savings = Account.objects.get(name='Savings')
        self.assertEqual((savings.owner, savings.currency), (self.user, 'SEK'))
        duplicate = self.client.post(
            reverse('finance:account_create'), {'name': 'savings', 'kind': 'bank', 'currency': 'SEK'}
        )
        self.assertContains(duplicate, 'already have an account')

    def test_two_users_can_use_the_same_account_name(self):
        self.client.force_login(User.objects.create_user('b@example.com', PASSWORD))
        self.client.post(reverse('finance:account_create'), {'name': 'Main', 'kind': 'bank', 'currency': 'SEK'})
        self.assertEqual(Account.objects.filter(name='Main').count(), 2)

    def test_manual_transaction_accepts_swedish_and_english_amounts(self):
        url = reverse('finance:transaction_create')
        for raw, expected in (('2 500,00', '2500.00'), ('-149,50', '-149.50'), ('12.5', '12.50')):
            self.client.post(url, {'account': self.account.pk, 'date': '2025-01-01', 'description': 'x', 'amount': raw})
            self.assertTrue(Transaction.objects.filter(amount=Decimal(expected)).exists(), raw)
        bad = self.client.post(url, {'account': self.account.pk, 'date': '2025-01-01', 'description': 'x', 'amount': 'lots'})
        self.assertContains(bad, 'Enter a number')
        self.assertEqual(Transaction.objects.count(), 3)

    def test_cannot_add_a_transaction_to_someone_elses_account(self):
        theirs = Account.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='Theirs')
        response = self.client.post(
            reverse('finance:transaction_create'),
            {'account': theirs.pk, 'date': '2025-01-01', 'description': 'x', 'amount': '1'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors['account'])
        self.assertEqual(Transaction.objects.count(), 0)


class OpeningBalanceTickTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('o@example.com', 'a-long-unique-pass-9')
        self.account = Account.objects.create(owner=self.user, name='Main')
        self.client.force_login(self.user)

    def post(self, **extra):
        data = {'account': self.account.pk, 'date': '2024-12-31', 'description': 'Start', 'amount': '7 780,89', **extra}
        return self.client.post(reverse('finance:transaction_create'), data)

    def test_tick_files_it_under_a_transfer_category(self):
        self.post(is_opening_balance='on')
        t = Transaction.objects.get()
        category = Category.objects.get(name='Opening balance')
        self.assertTrue(category.is_transfer)
        self.assertEqual(t.uncategorized_amount, 0)
        self.assertEqual(t.splits.get().category, category)

    def test_without_tick_it_stays_uncategorized(self):
        self.post()
        self.assertEqual(Transaction.objects.get().uncategorized_amount, Decimal('7780.89'))
        self.assertFalse(Category.objects.exists())

    def test_reuses_the_category_and_refuses_a_clashing_non_transfer(self):
        self.post(is_opening_balance='on')
        self.post(is_opening_balance='on', description='Again')
        self.assertEqual(Category.objects.filter(name='Opening balance').count(), 1)
        Category.objects.filter(name='Opening balance').update(is_transfer=False)
        response = self.post(is_opening_balance='on', description='Third')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Transaction.objects.count(), 2)
