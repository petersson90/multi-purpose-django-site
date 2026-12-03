from datetime import date
from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User

from . import reports
from .categorizing import set_splits
from .models import Account, Category, Transaction

PASSWORD = 'a-long-unique-pass-9'
D = Decimal
JAN, DEC = date(2025, 1, 1), date(2025, 12, 1)


class MonthListTests(SimpleTestCase):
    def test_months_are_inclusive_and_cross_years(self):
        self.assertEqual(len(reports.month_list(date(2025, 1, 17), date(2025, 12, 3))), 12)
        self.assertEqual(
            reports.month_list(date(2024, 11, 5), date(2025, 2, 28)),
            [date(2024, 11, 1), date(2024, 12, 1), date(2025, 1, 1), date(2025, 2, 1)],
        )
        self.assertEqual(reports.month_list(date(2025, 3, 31), date(2025, 3, 1)), [date(2025, 3, 1)])

    def test_month_end(self):
        self.assertEqual(reports.month_end(date(2024, 2, 10)), date(2024, 2, 29))
        self.assertEqual(reports.month_end(date(2025, 12, 1)), date(2025, 12, 31))


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a@example.com', PASSWORD)
        self.account = Account.objects.create(owner=self.user, name='Main')
        self.card = Account.objects.create(owner=self.user, name='Card', kind='card')
        self.housing = self.cat('Housing')
        self.rent = self.cat('Rent', self.housing)
        self.insurance = self.cat('Home insurance', self.housing)
        self.food = self.cat('Food')
        self.client.force_login(self.user)

    def cat(self, name, parent=None, **kwargs):
        return Category.objects.create(owner=self.user, name=name, parent=parent, **kwargs)

    def put(self, amount, category, day, account=None, description='x'):
        t = Transaction.objects.create(account=account or self.account, date=day, description=description, amount=D(amount))
        if category:
            set_splits(t, [(category, D(amount))])
        return t

    def report(self, first=JAN, last=DEC, account=None):
        return reports.monthly_report(self.user, first, last, account)

    def row(self, report, name, direct=False):
        return next(r for r in report.rows + report.transfer_rows if r.label == name and r.direct == direct)


class AverageTests(Base):
    def test_a_yearly_payment_is_spread_over_the_whole_period(self):
        self.put('-1200', self.insurance, date(2025, 3, 10))  # one payment in a year
        row = self.row(self.report(), 'Home insurance')
        self.assertEqual(row.total, D('-1200'))
        self.assertEqual(row.average, D('-100.00'))  # 1200 / 12 months, not 1200 / 1 month
        self.assertEqual(row.cells[2], D('-1200'))
        self.assertEqual(sum(1 for c in row.cells if c), 1)

    def test_quarterly_payments(self):
        for month in (1, 4, 7, 10):
            self.put('-600', self.insurance, date(2025, month, 5))
        self.assertEqual(self.row(self.report(), 'Home insurance').average, D('-200.00'))

    def test_average_is_rounded_to_cents_but_total_is_exact(self):
        self.put('-100', self.food, date(2025, 1, 5))
        row = self.row(self.report(JAN, date(2025, 3, 1)), 'Food')
        self.assertEqual((row.total, row.average), (D('-100'), D('-33.33')))

    def test_month_buckets_use_the_transactions_own_date(self):
        self.put('-10', self.food, date(2025, 1, 31))
        self.put('-20', self.food, date(2025, 2, 1))
        row = self.row(self.report(JAN, date(2025, 3, 1)), 'Food')
        self.assertEqual(row.cells, [D('-10'), D('-20'), D('0')])

    def test_only_the_chosen_months_count(self):
        self.put('-10', self.food, date(2024, 12, 31))
        self.put('-20', self.food, date(2025, 1, 1))
        self.put('-40', self.food, date(2025, 2, 28))
        self.put('-80', self.food, date(2025, 3, 1))
        row = self.row(self.report(JAN, date(2025, 2, 1)), 'Food')
        self.assertEqual((row.total, row.average), (D('-60'), D('-30.00')))

    def test_parents_roll_up_children_and_show_direct_money_separately(self):
        self.put('-700', self.rent, date(2025, 1, 1))
        self.put('-300', self.insurance, date(2025, 1, 2))
        self.put('-50', self.housing, date(2025, 2, 1))
        report = self.report(JAN, date(2025, 2, 1))
        rows = [(r.label, r.depth, r.direct, r.cells) for r in report.rows]
        self.assertEqual(rows, [
            ('Housing', 0, False, [D('-1000'), D('-50')]),
            ('Home insurance', 1, False, [D('-300'), D('0')]),
            ('Rent', 1, False, [D('-700'), D('0')]),
            ('Housing', 1, True, [D('0'), D('-50')]),
        ])

    def test_categories_without_any_money_in_the_period_are_hidden(self):
        self.put('-5', self.food, date(2025, 1, 1))
        labels = [r.label for r in self.report().rows]
        self.assertEqual(labels, ['Food'])

    def test_not_categorized_per_month_including_partial_splits(self):
        self.put('-100', None, date(2025, 1, 5))
        t = Transaction.objects.create(account=self.account, date=date(2025, 2, 5), description='x', amount=D('-150'))
        set_splits(t, [(self.food, D('-100'))])
        report = self.report(JAN, date(2025, 2, 1))
        self.assertEqual(report.uncategorized.cells, [D('-100'), D('-50')])
        self.assertEqual(report.uncategorized.average, D('-75.00'))


class TransferTests(Base):
    def test_transfers_are_separate_and_net_leaves_them_out(self):
        card_payment = self.cat('Card payment', is_transfer=True)
        self.put('-500', card_payment, date(2025, 1, 25), account=self.account)  # from the bank ...
        self.put('500', card_payment, date(2025, 1, 25), account=self.card)  # ... into the card
        self.put('-80', self.food, date(2025, 1, 10), account=self.card)
        self.put('2000', None, date(2025, 1, 28))
        report = self.report(JAN, JAN)
        self.assertEqual([r.label for r in report.transfer_rows], [])  # nets to zero, so hidden
        self.assertEqual(report.net.total, D('1920'))  # -80 spending + 2000 uncategorized income
        self.assertEqual(report.everything.total, D('1920'))

    def test_net_plus_transfers_equals_everything_each_month(self):
        savings = self.cat('To savings', is_transfer=True)
        self.put('-300', savings, date(2025, 1, 25))
        self.put('-70', self.food, date(2025, 1, 12))
        self.put('-40', self.food, date(2025, 2, 12))
        self.put('-15', None, date(2025, 2, 13))
        report = self.report(JAN, date(2025, 2, 1))
        transfers = [sum(r.cells[i] for r in report.transfer_rows) for i in range(2)]
        self.assertEqual(transfers, [D('-300'), D('0')])
        for i in range(2):
            self.assertEqual(report.net.cells[i] + transfers[i], report.everything.cells[i])
        self.assertEqual(report.net.cells, [D('-70'), D('-55')])

    def test_linked_mortgage_amortization_is_a_transfer_not_spending(self):
        loan = Account.objects.create(owner=self.user, name='Mortgage', kind='loan')
        amortization = self.cat('Mortgage amortization', linked_account=loan)
        interest = self.cat('Mortgage interest', self.housing)
        payment = Transaction.objects.create(account=self.account, date=date(2025, 1, 25), description='SBAB', amount=D('-10000'))
        set_splits(payment, [(interest, D('-7000')), (amortization, D('-3000'))])
        report = self.report(JAN, JAN)
        self.assertEqual(self.row(report, 'Mortgage interest').total, D('-7000'))
        self.assertEqual(self.row(report, 'Mortgage amortization').total, D('-3000'))
        self.assertEqual(report.net.total, D('-7000'))  # only the interest is a cost
        self.assertEqual(report.everything.total, D('-10000'))


class FilterAndPageTests(Base):
    def test_account_filter(self):
        self.put('-10', self.food, date(2025, 1, 5), account=self.account)
        self.put('-90', self.food, date(2025, 1, 6), account=self.card)
        self.assertEqual(self.row(self.report(account=self.card), 'Food').total, D('-90'))
        self.assertEqual(self.row(self.report(account=self.account), 'Food').total, D('-10'))
        self.assertEqual(self.row(self.report(), 'Food').total, D('-100'))

    def test_default_period_is_first_to_last_month_of_the_data(self):
        self.put('-10', self.food, date(2025, 2, 14))
        self.put('-10', self.food, date(2025, 4, 30))
        context = self.client.get(reverse('finance:monthly')).context
        self.assertEqual((context['first'], context['last']), (date(2025, 2, 1), date(2025, 4, 1)))
        self.assertEqual(context['report'].n_months, 3)
        self.assertEqual(context['form']['month_from'].value(), '2025-02')
        self.assertEqual(context['form']['month_to'].value(), '2025-04')

    def test_opening_balance_dated_before_the_data_does_not_stretch_the_period(self):
        self.put('5000', self.cat('Opening balance', is_transfer=True), date(2024, 12, 31))
        self.put('-10', self.food, date(2025, 1, 14))
        self.put('-10', self.food, date(2025, 2, 3))
        context = self.client.get(reverse('finance:monthly')).context
        self.assertEqual((context['first'], context['last']), (date(2025, 1, 1), date(2025, 2, 1)))

    def test_period_falls_back_to_all_dates_when_there_are_only_transfers(self):
        self.put('5000', self.cat('Opening balance', is_transfer=True), date(2024, 12, 31))
        self.assertEqual(reports.data_range(self.user), (date(2024, 12, 31), date(2024, 12, 31)))

    def test_uncategorized_money_counts_as_activity(self):
        self.put('-10', None, date(2025, 3, 5))
        self.assertEqual(reports.data_range(self.user), (date(2025, 3, 5), date(2025, 3, 5)))

    def test_explicit_months_and_page_text(self):
        self.put('-1200', self.insurance, date(2025, 3, 10))
        self.put('-1', self.food, date(2025, 12, 31))
        page = self.client.get(reverse('finance:monthly'), {'month_from': '2025-01', 'month_to': '2025-12'})
        self.assertEqual(page.context['report'].n_months, 12)
        self.assertContains(page, '12 months')
        self.assertContains(page, '-100.00')  # the insurance average
        self.assertContains(page, 'Income minus expenses')

    def test_from_after_to_is_an_error_not_a_report(self):
        self.put('-1', self.food, date(2025, 1, 1))
        page = self.client.get(reverse('finance:monthly'), {'month_from': '2025-06', 'month_to': '2025-02'})
        self.assertIsNone(page.context['report'])
        self.assertContains(page, 'must not be after')

    def test_garbage_month_is_an_error_not_a_crash(self):
        self.put('-1', self.food, date(2025, 1, 1))
        page = self.client.get(reverse('finance:monthly'), {'month_from': 'nonsense'})
        self.assertEqual(page.status_code, 200)
        self.assertIsNone(page.context['report'])

    def test_warns_when_the_ends_of_the_period_are_cut_off(self):
        self.put('-1', self.food, date(2025, 1, 20))
        self.put('-1', self.food, date(2025, 3, 8))
        page = self.client.get(reverse('finance:monthly'))
        self.assertTrue(page.context['partial_first'])
        self.assertTrue(page.context['partial_last'])
        self.assertContains(page, 'last month looks incomplete')
        trimmed = self.client.get(reverse('finance:monthly'), {'month_from': '2025-02', 'month_to': '2025-02'})
        self.assertFalse(trimmed.context['partial_first'] or trimmed.context['partial_last'])

    def test_complete_months_give_no_warning(self):
        self.put('-1', self.food, date(2025, 1, 1))
        self.put('-1', self.food, date(2025, 2, 28))
        page = self.client.get(reverse('finance:monthly'))
        self.assertFalse(page.context['partial_first'] or page.context['partial_last'])

    def test_empty_state(self):
        page = self.client.get(reverse('finance:monthly'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'no transactions yet')

    def test_other_users_data_is_not_included(self):
        other = User.objects.create_user('b@example.com', PASSWORD)
        theirs = Category.objects.create(owner=other, name='Secret')
        t = Transaction.objects.create(account=Account.objects.create(owner=other, name='O'), date=date(2025, 1, 1), description='x', amount=D('-999'))
        set_splits(t, [(theirs, D('-999'))])
        self.put('-1', self.food, date(2025, 1, 1))
        report = self.client.get(reverse('finance:monthly')).context['report']
        self.assertEqual(report.everything.total, D('-1'))
        self.assertNotIn('Secret', [r.label for r in report.rows])

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('finance:monthly')).status_code, 302)

    def test_too_long_a_period_is_refused(self):
        self.put('-1', self.food, date(1990, 1, 1))
        self.put('-1', self.food, date(2025, 1, 1))
        page = self.client.get(reverse('finance:monthly'))
        self.assertIsNone(page.context['report'])
        self.assertContains(page, 'at most 360 months')


class IncomeExpenseSavingsTests(Base):
    FEB = date(2025, 2, 1)

    def setUp(self):
        super().setUp()
        self.salary = self.cat('Salary')
        self.savings = self.cat('Savings', is_savings=True)
        for month in (1, 2):
            self.put('30000', self.salary, date(2025, month, 25))
            self.put('-5000', self.food, date(2025, month, 3))
            self.put('-3000', self.savings, date(2025, month, 26))
        self.put('100', None, date(2025, 1, 10))  # not categorized, money in
        self.put('-50', None, date(2025, 2, 10))  # not categorized, money out

    def test_categories_are_sorted_into_income_and_expenses(self):
        report = self.report(JAN, self.FEB)
        self.assertEqual([r.label for r in report.income_rows], ['Salary'])
        self.assertEqual([r.label for r in report.expense_rows], ['Food'])
        self.assertEqual(report.uncategorized_in.cells, [D('100'), D('0')])
        self.assertEqual(report.uncategorized_out.cells, [D('0'), D('-50')])
        self.assertEqual(report.income.cells, [D('30100'), D('30000')])
        self.assertEqual(report.expenses.cells, [D('-5000'), D('-5050')])
        self.assertEqual(report.net.cells, [D('25100'), D('24950')])  # income minus expenses

    def test_savings_are_shown_as_amounts_put_aside_with_their_share_of_income(self):
        report = self.report(JAN, self.FEB)
        self.assertEqual([(r.label, r.cells) for r in report.savings_rows], [('Savings', [D('3000'), D('3000')])])
        self.assertEqual(report.saved.cells, [D('3000'), D('3000')])
        self.assertEqual(report.saved.total, D('6000'))
        self.assertEqual(report.saved_rate.cells, [D('10.0'), D('10.0')])
        self.assertEqual(report.saved_rate.total, D('10.0'))  # 6000 of 60100 is 9.98 %, shown with one decimal
        self.assertEqual(report.other_transfer_rows, [])

    def test_savings_stay_out_of_income_and_expenses_and_everything_reconciles(self):
        report = self.report(JAN, self.FEB)
        self.assertNotIn('Savings', [r.label for r in report.income_rows + report.expense_rows])
        transfers = [sum(r.cells[i] for r in report.transfer_rows) for i in range(2)]
        self.assertEqual(transfers, [D('-3000'), D('-3000')])
        for i in range(2):
            self.assertEqual(report.net.cells[i] + transfers[i], report.everything.cells[i])

    def test_the_period_rate_is_total_over_total_not_an_average_of_monthly_rates(self):
        self.put('30000', self.salary, date(2025, 2, 15))  # a bonus: February income 60 000
        self.put('-6000', self.savings, date(2025, 2, 27))  # and February saved 9 000
        report = self.report(JAN, self.FEB)
        self.assertEqual(report.saved_rate.cells, [D('10.0'), D('15.0')])
        self.assertEqual(report.saved_rate.total, D('13.3'))  # 12 000 / 90 100; the mean of 10 and 15 would be 12.5
        self.assertEqual(report.saved.average, D('6000.00'))

    def test_no_income_means_no_percentage(self):
        report = self.report(date(2025, 3, 1), date(2025, 3, 1))
        self.assertEqual(report.saved_rate.cells, [None])
        self.assertIsNone(report.saved_rate.total)

    def test_other_transfers_are_not_savings(self):
        self.put('-700', self.cat('Card payment', is_transfer=True), date(2025, 1, 28))
        report = self.report(JAN, self.FEB)
        self.assertEqual([r.label for r in report.other_transfer_rows], ['Card payment'])
        self.assertEqual(report.saved.total, D('6000'))

    def test_a_linked_amortization_can_count_as_savings(self):
        loan = Account.objects.create(owner=self.user, name='Mortgage', kind='loan')
        amort = self.cat('Amortization', is_savings=True, linked_account=loan)
        self.put('-1000', amort, date(2025, 1, 25))
        self.assertEqual(self.report(JAN, self.FEB).saved.cells, [D('4000'), D('3000')])

    def test_page_shows_the_sections_and_the_percentage(self):
        page = self.client.get(reverse('finance:monthly'), {'month_from': '2025-01', 'month_to': '2025-02'})
        for text in ('Total income', 'Total expenses', 'Income minus expenses', 'Saved, % of income', 'Savings (amounts put aside)', '10.0 %'):
            self.assertContains(page, text)

    def test_page_without_savings_has_no_savings_section(self):
        Category.objects.filter(is_savings=True).update(is_savings=False)
        page = self.client.get(reverse('finance:monthly'), {'month_from': '2025-01', 'month_to': '2025-02'})
        self.assertNotContains(page, 'Savings (amounts put aside)')


class SavingsCategoryTests(Base):
    def test_savings_implies_transfer(self):
        category = self.cat('Savings', is_savings=True)
        category.refresh_from_db()
        self.assertTrue(category.is_transfer)

    def test_savings_cannot_be_nested_or_have_children(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            Category(owner=self.user, name='Buffer', parent=self.food, is_savings=True).full_clean()
        savings = self.cat('Savings', is_savings=True)
        with self.assertRaises(ValidationError):
            Category(owner=self.user, name='Buffer', parent=savings).full_clean()

    def test_form_saves_the_flag(self):
        response = self.client.post(reverse('finance:category_create'), {'name': 'Buffer', 'is_savings': 'on'})
        self.assertEqual(response.status_code, 302)
        buffer = Category.objects.get(name='Buffer')
        self.assertTrue(buffer.is_savings and buffer.is_transfer)
