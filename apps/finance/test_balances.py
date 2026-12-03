from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import ProtectedError
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User

from . import balances
from .categorizing import set_splits
from .forms import CategoryForm, TransactionForm, UploadForm
from .models import Account, Category, Transaction, Valuation

PASSWORD = 'a-long-unique-pass-9'
D = Decimal


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a@example.com', PASSWORD)
        self.bank = Account.objects.create(owner=self.user, name='Main')
        self.loan = Account.objects.create(owner=self.user, name='Mortgage', kind=Account.Kind.LOAN)
        self.flat = Account.objects.create(owner=self.user, name='Apartment', kind=Account.Kind.ASSET)
        self.interest = Category.objects.create(owner=self.user, name='Mortgage interest')
        self.amortization = Category.objects.create(owner=self.user, name='Mortgage amortization', linked_account=self.loan)
        self.client.force_login(self.user)

    def tx(self, account, amount, day=date(2025, 1, 25), description='x'):
        return Transaction.objects.create(account=account, date=day, description=description, amount=D(amount))

    def account(self, account):
        return balances.accounts_with_balances(self.user).get(pk=account.pk)

    def pay_mortgage(self, day, interest, amortization):
        payment = self.tx(self.bank, -(D(interest) + D(amortization)), day, 'SBAB payment')
        set_splits(payment, [(self.interest, -D(interest)), (self.amortization, -D(amortization))])
        return payment


class MortgageScenarioTests(Base):
    def setUp(self):
        super().setUp()
        self.tx(self.loan, '-2000000', date(2025, 1, 1), 'Opening debt')

    def test_a_split_payment_lowers_the_debt_by_the_amortization_only(self):
        self.pay_mortgage(date(2025, 1, 25), '7000', '3000')
        self.assertEqual(self.account(self.loan).total, D('-1997000'))
        self.assertEqual(self.account(self.bank).total, D('-10000'))

    def test_each_month_lowers_it_further_and_the_interest_is_just_a_cost(self):
        for month in (1, 2, 3):
            self.pay_mortgage(date(2025, month, 25), '6990.50', '3009.50')
        self.assertEqual(self.account(self.loan).total, D('-1990971.50'))
        self.assertEqual(self.account(self.bank).total, D('-30000'))

    def test_uncategorized_and_unlinked_payments_do_not_touch_the_loan(self):
        self.tx(self.bank, '-500')
        set_splits(self.tx(self.bank, '-300'), [(self.interest, D('-300'))])
        self.assertEqual(self.account(self.loan).total, D('-2000000'))

    def test_money_flowing_the_other_way_increases_the_debt(self):
        draw = self.tx(self.bank, '50000', description='Loan increase paid out')
        set_splits(draw, [(self.amortization, D('50000'))])
        self.assertEqual(self.account(self.loan).total, D('-2050000'))

    def test_changing_or_clearing_the_split_updates_the_balance(self):
        payment = self.pay_mortgage(date(2025, 1, 25), '7000', '3000')
        set_splits(payment, [(self.interest, D('-6000')), (self.amortization, D('-4000'))])
        self.assertEqual(self.account(self.loan).total, D('-1996000'))
        set_splits(payment, [])
        self.assertEqual(self.account(self.loan).total, D('-2000000'))

    def test_deleting_the_payment_takes_the_movement_away(self):
        self.pay_mortgage(date(2025, 1, 25), '7000', '3000').delete()
        self.assertEqual(self.account(self.loan).total, D('-2000000'))

    def test_statement_interleaves_own_and_derived_rows_with_running_balance(self):
        self.pay_mortgage(date(2025, 1, 25), '7000', '3000')
        self.pay_mortgage(date(2025, 2, 25), '6900', '3100')
        rows = balances.statement(self.loan)
        self.assertEqual([(r['date'], r['amount'], r['balance'], r['source']) for r in rows], [
            (date(2025, 2, 25), D('3100'), D('-1993900'), 'Main'),
            (date(2025, 1, 25), D('3000'), D('-1997000'), 'Main'),
            (date(2025, 1, 1), D('-2000000'), D('-2000000'), ''),
        ])
        self.assertEqual(rows[0]['description'], 'Mortgage amortization: SBAB payment')
        self.assertEqual(rows[0]['balance'], self.account(self.loan).total)

    def test_statement_page_and_dashboard(self):
        self.pay_mortgage(date(2025, 1, 25), '7000', '3000')
        page = self.client.get(reverse('finance:account_detail', args=[self.loan.pk]))
        self.assertContains(page, '-1,997,000.00')
        self.assertContains(page, 'Mortgage amortization: SBAB payment')
        self.assertContains(page, 'Mortgage amortization')  # the linked-category note
        dashboard = self.client.get(reverse('finance:dashboard'))
        self.assertEqual({a.name: a.total for a in dashboard.context['accounts']}['Mortgage'], D('-1997000'))


class LinkedCategoryTests(Base):
    def test_linking_makes_a_category_a_transfer(self):
        self.assertTrue(self.amortization.is_transfer)
        self.assertFalse(self.interest.is_transfer)
        self.amortization.linked_account = None
        self.amortization.is_transfer = False
        self.amortization.save()
        self.assertFalse(Category.objects.get(pk=self.amortization.pk).is_transfer)

    def test_cannot_link_an_asset_or_someone_elses_account(self):
        stranger = Account.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='Theirs')
        for target in (self.flat, stranger):
            with self.assertRaises(ValidationError):
                Category(owner=self.user, name='Bad', linked_account=target).full_clean()

    def test_form_only_offers_own_non_asset_accounts(self):
        Account.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='Theirs')
        names = set(CategoryForm(self.user).fields['linked_account'].queryset.values_list('name', flat=True))
        self.assertEqual(names, {'Main', 'Mortgage'})

    def test_category_can_be_linked_through_the_page(self):
        response = self.client.post(
            reverse('finance:category_create'), {'name': 'Savings transfer', 'linked_account': self.loan.pk}
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Category.objects.get(name='Savings transfer').is_transfer)
        overview = self.client.get(reverse('finance:categories'))
        self.assertContains(overview, 'Transfers between your own accounts')
        self.assertContains(overview, '→ Mortgage')

    def test_a_linked_account_cannot_be_deleted_from_under_its_category(self):
        with self.assertRaises(ProtectedError):
            self.loan.delete()


class AssetTests(Base):
    def value(self, day, amount):
        return Valuation.objects.create(account=self.flat, date=day, value=D(amount))

    def test_balance_is_the_latest_valuation_by_date(self):
        self.assertEqual(self.account(self.flat).total, D('0'))
        self.value(date(2025, 6, 1), '3500000')
        self.value(date(2024, 1, 1), '3000000')  # added later but older: must not win
        account = self.account(self.flat)
        self.assertEqual((account.total, account.valued_on), (D('3500000'), date(2025, 6, 1)))

    def test_add_and_delete_valuations_on_the_account_page(self):
        url = reverse('finance:account_detail', args=[self.flat.pk])
        self.client.post(url, {'date': '2025-06-01', 'value': '3 400 000'})
        valuation = Valuation.objects.get()
        self.assertEqual(valuation.value, D('3400000.00'))
        duplicate = self.client.post(url, {'date': '2025-06-01', 'value': '3500000'})
        self.assertContains(duplicate, 'already a valuation for this date')
        self.assertContains(self.client.post(url, {'date': '2025-07-01', 'value': 'lots'}), 'Enter a number')
        self.client.post(reverse('finance:valuation_delete', args=[self.flat.pk, valuation.pk]))
        self.assertEqual(Valuation.objects.count(), 0)

    def test_valuations_only_for_assets(self):
        with self.assertRaises(ValidationError):
            Valuation(account=self.bank, date=date(2025, 1, 1), value=D('1')).full_clean()

    def test_assets_cannot_receive_transactions_or_imports(self):
        names = lambda form: set(form.fields['account'].queryset.values_list('name', flat=True))
        self.assertEqual(names(TransactionForm(self.user)), {'Main', 'Mortgage'})
        self.assertEqual(names(UploadForm(self.user)), {'Main', 'Mortgage'})
        response = self.client.post(
            reverse('finance:transaction_create'),
            {'account': self.flat.pk, 'date': '2025-01-01', 'description': 'x', 'amount': '1'},
        )
        self.assertTrue(response.context['form'].errors['account'])

    def test_other_users_account_pages_are_off_limits(self):
        theirs = Account.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='Theirs')
        self.assertEqual(self.client.get(reverse('finance:account_detail', args=[theirs.pk])).status_code, 404)
        valuation = Valuation.objects.create(
            account=Account.objects.create(owner=theirs.owner, name='Flat', kind='asset'), date=date(2025, 1, 1), value=D('1')
        )
        response = self.client.post(reverse('finance:valuation_delete', args=[valuation.account_id, valuation.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Valuation.objects.filter(pk=valuation.pk).exists())

    def test_account_pages_require_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('finance:account_detail', args=[self.flat.pk])).status_code, 302)


class NetWorthTests(Base):
    def test_net_worth_adds_assets_and_subtracts_debts_per_currency(self):
        self.tx(self.bank, '25000')
        card = Account.objects.create(owner=self.user, name='Card', kind=Account.Kind.CARD)
        self.tx(card, '-4000')
        self.tx(self.loan, '-2000000')
        Valuation.objects.create(account=self.flat, date=date(2025, 6, 1), value=D('3400000'))
        euro = Account.objects.create(owner=self.user, name='Euro', currency='EUR')
        self.tx(euro, '100')
        context = self.client.get(reverse('finance:dashboard')).context
        self.assertEqual(
            context['net_worth'],
            [('EUR', D('100'), D('0'), D('100')), ('SEK', D('3425000'), D('-2004000'), D('1421000'))],
        )
        self.assertContains(self.client.get(reverse('finance:dashboard')), 'Net worth (SEK)')

    def test_a_payment_into_the_loan_improves_net_worth_only_by_the_interest_cost(self):
        self.tx(self.bank, '100000')
        self.tx(self.loan, '-2000000')
        before = balances.net_worth_by_currency(balances.accounts_with_balances(self.user))[0][3]
        self.pay_mortgage(date(2025, 1, 25), '7000', '3000')
        after = balances.net_worth_by_currency(balances.accounts_with_balances(self.user))[0][3]
        self.assertEqual(before - after, D('7000'))  # amortization just moves value from cash to less debt
