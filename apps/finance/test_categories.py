from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction as db_transaction
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User

from .categorizing import assign_category, assign_fixed_amount, plan_splits, set_splits
from .models import Account, Category, Transaction, TransactionSplit

PASSWORD = 'a-long-unique-pass-9'
D = Decimal


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a@example.com', PASSWORD)
        self.account = Account.objects.create(owner=self.user, name='Main')
        self.food = Category.objects.create(owner=self.user, name='Groceries')
        self.fuel = Category.objects.create(owner=self.user, name='Fuel')
        self.client.force_login(self.user)

    def tx(self, amount, description='Shop', day=date(2025, 1, 3), account=None):
        return Transaction.objects.create(account=account or self.account, date=day, description=description, amount=D(amount))


class PlanSplitsTests(Base):
    def test_expense_amounts_are_typed_positive_and_stored_negative(self):
        plan = plan_splits(self.tx('-150.00'), [(self.food, D('100')), (self.fuel, D('50'))])
        self.assertEqual(plan, [(self.food, D('-100')), (self.fuel, D('-50'))])

    def test_income_keeps_its_positive_sign(self):
        self.assertEqual(plan_splits(self.tx('1000'), [(self.food, D('400'))]), [(self.food, D('400'))])

    def test_row_without_amount_gets_the_remainder(self):
        plan = plan_splits(self.tx('-149.50'), [(self.food, D('100.10')), (self.fuel, None)])
        self.assertEqual(plan, [(self.food, D('-100.10')), (self.fuel, D('-49.40'))])

    def test_a_single_category_without_amount_takes_everything(self):
        self.assertEqual(plan_splits(self.tx('-80'), [(self.food, None)]), [(self.food, D('-80'))])

    def test_empty_rows_mean_no_splits(self):
        self.assertEqual(plan_splits(self.tx('-80'), [(None, None), (None, None)]), [])

    def test_partial_split_is_allowed(self):
        self.assertEqual(plan_splits(self.tx('-150'), [(self.food, D('100'))]), [(self.food, D('-100'))])

    def test_errors(self):
        t = self.tx('-100')
        cases = {
            'more than the transaction': [(self.food, D('60')), (self.fuel, D('60'))],
            'Choose a category': [(None, D('10'))],
            'used more than once': [(self.food, D('10')), (self.food, D('20'))],
            'zero': [(self.food, D('0'))],
            'Only one row': [(self.food, None), (self.fuel, None)],
            'Nothing is left': [(self.food, D('100')), (self.fuel, None)],
        }
        for fragment, rows in cases.items():
            with self.assertRaisesMessage(ValidationError, fragment):
                plan_splits(t, rows)

    def test_zero_transaction_cannot_be_categorized(self):
        with self.assertRaises(ValidationError):
            plan_splits(self.tx('0'), [(self.food, None)])


class ModelTests(Base):
    def test_uncategorized_amount_is_the_remainder(self):
        t = self.tx('-150')
        self.assertEqual(t.uncategorized_amount, D('-150'))
        set_splits(t, [(self.food, D('-100'))])
        t = Transaction.objects.get(pk=t.pk)
        self.assertEqual((t.assigned_amount, t.uncategorized_amount), (D('-100'), D('-50')))
        set_splits(t, [(self.food, D('-100')), (self.fuel, D('-50'))])
        self.assertEqual(Transaction.objects.get(pk=t.pk).uncategorized_amount, D('0'))

    def test_set_splits_replaces_and_can_clear(self):
        t = self.tx('-100')
        set_splits(t, [(self.food, D('-100'))])
        set_splits(t, [(self.fuel, D('-60'))])
        self.assertEqual(list(t.splits.values_list('category__name', 'amount')), [('Fuel', D('-60.00'))])
        set_splits(t, [])
        self.assertEqual(t.splits.count(), 0)

    def test_split_clean_rejects_wrong_sign_overflow_and_foreign_category(self):
        t = self.tx('-100')
        stranger = Category.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='X')
        for split in (
            TransactionSplit(transaction=t, category=self.food, amount=D('50')),
            TransactionSplit(transaction=t, category=self.food, amount=D('-150')),
            TransactionSplit(transaction=t, category=stranger, amount=D('-50')),
        ):
            with self.assertRaises(ValidationError):
                split.full_clean()
        TransactionSplit(transaction=t, category=self.food, amount=D('-100')).full_clean()

    def test_database_constraints(self):
        t = self.tx('-100')
        TransactionSplit.objects.create(transaction=t, category=self.food, amount=D('-10'))
        for kwargs in ({'category': self.food, 'amount': D('-5')}, {'category': self.fuel, 'amount': D('0')}):
            with self.assertRaises(IntegrityError), db_transaction.atomic():
                TransactionSplit.objects.create(transaction=t, **kwargs)
        with self.assertRaises(IntegrityError), db_transaction.atomic():
            Category.objects.create(owner=self.user, name='groceries')  # case-insensitive duplicate

    def test_used_category_cannot_be_deleted_by_accident(self):
        set_splits(self.tx('-10'), [(self.food, D('-10'))])
        from django.db.models import ProtectedError

        with self.assertRaises(ProtectedError):
            self.food.delete()

    def test_deleting_a_transaction_removes_its_splits(self):
        t = self.tx('-10')
        set_splits(t, [(self.food, D('-10'))])
        t.delete()
        self.assertEqual(TransactionSplit.objects.count(), 0)


class AssignCategoryTests(Base):
    def test_only_what_is_left_is_changed_unless_overwriting(self):
        plain, part, full, zero = self.tx('-10'), self.tx('-20'), self.tx('-30'), self.tx('0')
        set_splits(part, [(self.fuel, D('-5'))])
        set_splits(full, [(self.fuel, D('-30'))])
        qs = Transaction.objects.filter(account=self.account)
        self.assertEqual(assign_category(qs, self.food), (2, 2))
        self.assertEqual(list(plain.splits.values_list('category__name', 'amount')), [('Groceries', D('-10.00'))])
        self.assertEqual(dict(part.splits.values_list('category__name', 'amount')), {'Fuel': D('-5'), 'Groceries': D('-15')})
        self.assertEqual(list(full.splits.values_list('category__name', flat=True)), ['Fuel'])
        self.assertEqual(zero.splits.count(), 0)

        self.assertEqual(assign_category(qs, self.fuel, overwrite=True), (3, 1))
        self.assertEqual(list(part.splits.values_list('category__name', 'amount')), [('Fuel', D('-20.00'))])
        self.assertEqual(TransactionSplit.objects.count(), 3)


class DetailViewTests(Base):
    def post_rows(self, t, rows, **extra):
        data = {'form-TOTAL_FORMS': str(len(rows)), 'form-INITIAL_FORMS': '0', 'form-MIN_NUM_FORMS': '0', 'form-MAX_NUM_FORMS': '1000'}
        for i, (category, amount) in enumerate(rows):
            data[f'form-{i}-category'] = category.pk if category else ''
            data[f'form-{i}-amount'] = amount
        data.update(extra)
        return self.client.post(reverse('finance:transaction_detail', args=[t.pk]), data)

    def test_split_a_transaction_into_two_categories(self):
        t = self.tx('-150')
        response = self.post_rows(t, [(self.food, '100,10'), (self.fuel, '')], next='/finance/transactions/?q=Shop')
        self.assertRedirects(response, '/finance/transactions/?q=Shop', fetch_redirect_response=False)
        self.assertEqual(
            list(t.splits.order_by('id').values_list('category__name', 'amount')),
            [('Groceries', D('-100.10')), ('Fuel', D('-49.90'))],
        )

    def test_page_shows_existing_splits_and_raw_bank_data(self):
        t = self.tx('-150')
        t.raw = {'Merchant Category': 'SUPERMARKETS'}
        t.save()
        set_splits(t, [(self.food, D('-100'))])
        page = self.client.get(reverse('finance:transaction_detail', args=[t.pk]))
        forms = page.context['formset'].forms
        self.assertEqual((forms[0].initial['category'], forms[0].initial['amount']), (self.food.pk, '100.00'))
        self.assertContains(page, 'SUPERMARKETS')
        self.assertContains(page, 'Not categorized right now: -50.00')

    def test_invalid_rows_show_an_error_and_save_nothing(self):
        t = self.tx('-100')
        response = self.post_rows(t, [(self.food, '70'), (self.fuel, '70')])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'more than the transaction')
        self.assertEqual(t.splits.count(), 0)
        bad = self.post_rows(t, [(self.food, 'abc')])
        self.assertContains(bad, 'Enter a number')

    def test_clearing_all_rows_removes_the_categorization(self):
        t = self.tx('-100')
        set_splits(t, [(self.food, D('-100'))])
        self.post_rows(t, [(None, ''), (None, '')])
        self.assertEqual(t.splits.count(), 0)

    def test_external_next_url_is_ignored(self):
        t = self.tx('-100')
        response = self.post_rows(t, [(self.food, '')], next='https://evil.example/steal')
        self.assertRedirects(response, reverse('finance:transactions'), fetch_redirect_response=False)

    def test_other_users_transaction_and_category_are_off_limits(self):
        other = User.objects.create_user('b@example.com', PASSWORD)
        theirs = self.tx('-100', account=Account.objects.create(owner=other, name='Theirs'))
        self.assertEqual(self.client.get(reverse('finance:transaction_detail', args=[theirs.pk])).status_code, 404)
        stranger = Category.objects.create(owner=other, name='Secret')
        mine = self.tx('-100')
        response = self.post_rows(mine, [(stranger, '10')])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mine.splits.count(), 0)


class ListAndBulkTests(Base):
    def setUp(self):
        super().setUp()
        self.a = self.tx('-100', 'ICA Maxi')
        self.b = self.tx('-200', 'ICA Nära')
        self.c = self.tx('-300', 'Circle K')
        set_splits(self.c, [(self.fuel, D('-300'))])
        self.url = reverse('finance:transactions')

    def descriptions(self, **params):
        context = self.client.get(self.url, params).context
        return {t.description for t in context['page'].object_list}

    def test_category_filters(self):
        self.assertEqual(self.descriptions(category='none'), {'ICA Maxi', 'ICA Nära'})
        self.assertEqual(self.descriptions(category=self.fuel.pk), {'Circle K'})
        self.assertEqual(self.descriptions(category=self.food.pk), set())

    def test_partly_split_transaction_counts_as_not_categorized_for_the_rest(self):
        set_splits(self.a, [(self.food, D('-40'))])
        self.assertIn('ICA Maxi', self.descriptions(category='none'))
        page = self.client.get(self.url, {'q': 'Maxi'})
        self.assertContains(page, 'Groceries -40.00')
        self.assertContains(page, 'Not categorized -60.00')

    def test_float_noise_does_not_create_a_phantom_remainder(self):
        # 0.10 + 0.20 is 0.30000000000000004 in floating point, which is how SQLite adds decimals.
        t = self.tx('-0.30', 'Sum check')
        set_splits(t, [(self.food, D('-0.10')), (self.fuel, D('-0.20'))])
        self.assertNotIn('Sum check', self.descriptions(category='none'))
        context = self.client.get(reverse('finance:categories')).context
        self.assertEqual(context['uncategorized']['count'], 2)  # only the two ICA rows

    def test_bulk_apply_to_ticked_skips_already_categorized(self):
        response = self.client.post(
            reverse('finance:categorize'),
            {'category': self.food.pk, 'scope': 'selected', 'ids': [self.a.pk, self.c.pk], 'next': self.url},
            follow=True,
        )
        self.assertEqual(list(self.a.splits.values_list('category__name', flat=True)), ['Groceries'])
        self.assertEqual(list(self.c.splits.values_list('category__name', flat=True)), ['Fuel'])
        self.assertContains(response, 'Put 1 transaction in Groceries.')
        self.assertContains(response, 'Left 1 unchanged')

    def test_bulk_apply_to_everything_matching_the_filter(self):
        self.client.post(
            reverse('finance:categorize'),
            {'category': self.food.pk, 'scope': 'filter', 'filter_qs': 'q=ICA', 'next': self.url},
        )
        self.assertEqual(self.a.splits.count() + self.b.splits.count(), 2)
        self.assertEqual(list(self.c.splits.values_list('category__name', flat=True)), ['Fuel'])

    def test_bulk_overwrite_replaces_existing_categories(self):
        self.client.post(
            reverse('finance:categorize'),
            {'category': self.food.pk, 'scope': 'filter', 'filter_qs': '', 'overwrite': 'on', 'next': self.url},
        )
        self.assertEqual(TransactionSplit.objects.filter(category=self.food).count(), 3)
        self.assertEqual(TransactionSplit.objects.filter(category=self.fuel).count(), 0)

    def test_bulk_needs_a_selection_and_a_readable_filter(self):
        url = reverse('finance:categorize')
        self.assertContains(self.client.post(url, {'category': self.food.pk, 'scope': 'selected', 'next': self.url}, follow=True), 'Tick at least one')
        bad = self.client.post(url, {'category': self.food.pk, 'scope': 'filter', 'filter_qs': 'date_from=garbage'}, follow=True)
        self.assertContains(bad, 'nothing was changed')
        self.assertEqual(TransactionSplit.objects.count(), 1)

    def test_bulk_cannot_touch_other_users_data_or_use_their_category(self):
        other = User.objects.create_user('b@example.com', PASSWORD)
        theirs = self.tx('-5', account=Account.objects.create(owner=other, name='Theirs'))
        url = reverse('finance:categorize')
        self.client.post(url, {'category': self.food.pk, 'scope': 'selected', 'ids': [theirs.pk]})
        self.assertEqual(theirs.splits.count(), 0)
        stranger = Category.objects.create(owner=other, name='Secret')
        self.client.post(url, {'category': stranger.pk, 'scope': 'selected', 'ids': [self.a.pk]})
        self.assertEqual(self.a.splits.count(), 0)

    def test_bulk_requires_post_and_login(self):
        self.assertEqual(self.client.get(reverse('finance:categorize')).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.post(reverse('finance:categorize'), {}).status_code, 302)


class OverviewAndCategoryPageTests(Base):
    def test_overview_rows_add_up_to_the_total(self):
        set_splits(self.tx('-150'), [(self.food, D('-100')), (self.fuel, D('-30'))])  # 20 left over
        set_splits(self.tx('1000', 'Salary'), [(Category.objects.create(owner=self.user, name='Pay'), D('1000'))])
        self.tx('-40', 'Mystery')
        context = self.client.get(reverse('finance:categories')).context
        totals = {row['category'].name: (row['count'], row['total']) for row in context['rows']}
        self.assertEqual(totals['Groceries'], (1, D('-100')))
        self.assertEqual(totals['Fuel'], (1, D('-30')))
        self.assertEqual(totals['Pay'], (1, D('1000')))
        self.assertEqual(context['uncategorized'], {'count': 2, 'total': D('-60')})
        self.assertEqual(context['everything']['total'], D('810'))
        self.assertEqual(sum(r['total'] for r in context['rows']) + context['uncategorized']['total'], D('810'))

    def test_overview_filters_by_period_and_account(self):
        other = Account.objects.create(owner=self.user, name='Card')
        set_splits(self.tx('-10', day=date(2025, 1, 5)), [(self.food, D('-10'))])
        set_splits(self.tx('-20', day=date(2025, 2, 5)), [(self.food, D('-20'))])
        set_splits(self.tx('-40', account=other, day=date(2025, 2, 6)), [(self.food, D('-40'))])
        url = reverse('finance:categories')
        food = lambda ctx: next(r for r in ctx['rows'] if r['category'] == self.food)['total']
        self.assertEqual(food(self.client.get(url, {'date_from': '2025-02-01'}).context), D('-60'))
        self.assertEqual(food(self.client.get(url, {'date_from': '2025-02-01', 'account': other.pk}).context), D('-40'))
        self.assertEqual(food(self.client.get(url, {'date_to': '2025-01-31'}).context), D('-10'))

    def test_overview_only_shows_own_data(self):
        other = User.objects.create_user('b@example.com', PASSWORD)
        theirs = Category.objects.create(owner=other, name='Theirs')
        set_splits(self.tx('-5', account=Account.objects.create(owner=other, name='O')), [(theirs, D('-5'))])
        context = self.client.get(reverse('finance:categories')).context
        self.assertNotIn('Theirs', [r['category'].name for r in context['rows']])
        self.assertEqual(context['everything']['n'], 0)

    def test_create_edit_delete_category(self):
        self.client.post(reverse('finance:category_create'), {'name': 'Salary', 'is_transfer': ''})
        salary = Category.objects.get(name='Salary')
        self.assertEqual((salary.owner, salary.is_transfer), (self.user, False))
        duplicate = self.client.post(reverse('finance:category_create'), {'name': 'salary'})
        self.assertContains(duplicate, 'already have a category')
        self.client.post(reverse('finance:category_edit', args=[salary.pk]), {'name': 'Pay', 'is_transfer': 'on'})
        salary.refresh_from_db()
        self.assertEqual((salary.name, salary.is_transfer), ('Pay', True))
        self.client.post(reverse('finance:category_edit', args=[salary.pk]), {'name': 'Pay'})  # keeping its own name is fine
        self.client.post(reverse('finance:category_delete', args=[salary.pk]))
        self.assertFalse(Category.objects.filter(pk=salary.pk).exists())

    def test_category_in_use_is_not_deleted(self):
        set_splits(self.tx('-10'), [(self.food, D('-10'))])
        response = self.client.post(reverse('finance:category_delete', args=[self.food.pk]), follow=True)
        self.assertTrue(Category.objects.filter(pk=self.food.pk).exists())
        self.assertContains(response, 'is used by 1 transaction')

    def test_other_users_category_is_off_limits(self):
        theirs = Category.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='Theirs')
        self.assertEqual(self.client.get(reverse('finance:category_edit', args=[theirs.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('finance:category_delete', args=[theirs.pk])).status_code, 404)
        self.assertTrue(Category.objects.filter(pk=theirs.pk).exists())

    def test_pages_require_login(self):
        self.client.logout()
        for name in ('categories', 'category_create'):
            self.assertEqual(self.client.get(reverse(f'finance:{name}')).status_code, 302)


class BulkFixedAmountTests(Base):
    def setUp(self):
        super().setUp()
        self.amort = Category.objects.create(owner=self.user, name='Amortization')
        self.interest = Category.objects.create(owner=self.user, name='Interest')
        self.a = self.tx('-8000', 'Mortgage Jan')
        self.b = self.tx('-7500.50', 'Mortgage Feb')
        self.url = reverse('finance:transactions')

    def post(self, **extra):
        data = {'category': self.amort.pk, 'scope': 'filter', 'filter_qs': 'q=Mortgage', 'next': self.url, **extra}
        return self.client.post(reverse('finance:categorize'), data, follow=True)

    def parts(self, t):
        return {s.category.name: s.amount for s in t.splits.all()}

    def test_amount_goes_in_the_category_and_the_rest_in_the_other(self):
        response = self.post(amount='3 000,00', rest_category=self.interest.pk)
        self.assertEqual(self.parts(self.a), {'Amortization': D('-3000'), 'Interest': D('-5000')})
        self.assertEqual(self.parts(self.b), {'Amortization': D('-3000'), 'Interest': D('-4500.50')})
        self.assertContains(response, 'Put 3000.00 of 2 transactions in Amortization and the rest in Interest.')

    def test_without_a_rest_category_the_rest_stays_not_categorized(self):
        self.post(amount='3000')
        self.assertEqual(self.parts(self.a), {'Amortization': D('-3000')})
        self.assertEqual(Transaction.objects.get(pk=self.a.pk).uncategorized_amount, D('-5000'))

    def test_income_keeps_its_positive_sign(self):
        t = self.tx('5000', 'Mortgage refund')
        self.post(amount='3000', rest_category=self.interest.pk)
        self.assertEqual(self.parts(t), {'Amortization': D('3000'), 'Interest': D('2000')})

    def test_smaller_transactions_are_left_alone_and_reported(self):
        small = self.tx('-2000', 'Mortgage small')
        response = self.post(amount='3000')
        self.assertEqual(small.splits.count(), 0)
        self.assertContains(response, '1 had less than 3000.00 left to categorize and was left unchanged')

    def test_exact_amount_leaves_no_zero_row(self):
        self.post(amount='8000', rest_category=self.interest.pk)
        self.assertEqual(self.parts(self.a), {'Amortization': D('-8000')})

    def test_existing_categories_are_kept_unless_overwriting(self):
        set_splits(self.a, [(self.food, D('-8000'))])
        self.post(amount='3000')
        self.assertEqual(self.parts(self.a), {'Groceries': D('-8000')})
        self.post(amount='3000', overwrite='on')
        self.assertEqual(self.parts(self.a), {'Amortization': D('-3000')})

    def test_bad_input_changes_nothing(self):
        for extra, text in [
            ({'amount': 'abc'}, 'Enter a number'),
            ({'amount': '0'}, 'must not be zero'),
            ({'rest_category': self.interest.pk}, 'Enter an amount'),
            ({'amount': '100', 'rest_category': self.amort.pk}, 'different category'),
        ]:
            self.assertContains(self.post(**extra), text)
        self.assertEqual(TransactionSplit.objects.count(), 0)

    def test_other_users_category_cannot_be_used_for_the_rest(self):
        other = User.objects.create_user('b@example.com', PASSWORD)
        theirs = Category.objects.create(owner=other, name='Secret')
        self.post(amount='3000', rest_category=theirs.pk)
        self.assertEqual(TransactionSplit.objects.count(), 0)

    def test_function_directly(self):
        qs = Transaction.objects.filter(pk=self.a.pk)
        self.assertEqual(assign_fixed_amount(qs, self.amort, D('3000'), self.interest), (1, 0, 0))


class SortInSeveralRoundsTests(Base):
    """Part of an amount to one category now, another part to another category later."""

    def setUp(self):
        super().setUp()
        self.amort = Category.objects.create(owner=self.user, name='Amortization')
        self.interest = Category.objects.create(owner=self.user, name='Interest')
        self.ts = [self.tx('-1000', 'Mortgage'), self.tx('-1200', 'Mortgage')]
        self.qs = Transaction.objects.filter(pk__in=[t.pk for t in self.ts])

    def parts(self, t):
        return {s.category.name: s.amount for s in t.splits.all()}

    def test_second_round_uses_what_is_left(self):
        self.assertEqual(assign_fixed_amount(self.qs, self.amort, D('50')), (2, 0, 0))
        self.assertEqual(assign_fixed_amount(self.qs, self.interest, D('100')), (2, 0, 0))
        for t in self.ts:
            self.assertEqual(self.parts(t), {'Amortization': D('-50'), 'Interest': D('-100')})
        self.assertEqual(Transaction.objects.get(pk=self.ts[0].pk).uncategorized_amount, D('-850'))

    def test_without_amount_the_rest_goes_to_the_category(self):
        assign_fixed_amount(self.qs, self.amort, D('50'))
        self.assertEqual(assign_category(self.qs, self.interest), (2, 0))
        self.assertEqual(self.parts(self.ts[0]), {'Amortization': D('-50'), 'Interest': D('-950')})
        self.assertEqual(self.parts(self.ts[1]), {'Amortization': D('-50'), 'Interest': D('-1150')})

    def test_same_category_again_adds_to_its_split(self):
        assign_fixed_amount(self.qs, self.amort, D('50'))
        assign_fixed_amount(self.qs, self.amort, D('25'))
        self.assertEqual(self.parts(self.ts[0]), {'Amortization': D('-75')})
        self.assertEqual(self.ts[0].splits.count(), 1)

    def test_stops_when_nothing_is_left(self):
        assign_fixed_amount(self.qs, self.amort, D('1000'))
        self.assertEqual(self.parts(self.ts[0]), {'Amortization': D('-1000')})  # exactly used up
        self.assertEqual(assign_fixed_amount(self.qs, self.interest, D('10')), (1, 1, 0))  # only the 1200 one has 200 left
        self.assertEqual(self.parts(self.ts[1]), {'Amortization': D('-1000'), 'Interest': D('-10')})

    def test_too_little_left_is_reported_not_forced(self):
        assign_fixed_amount(self.qs, self.amort, D('950'))
        self.assertEqual(assign_fixed_amount(self.qs, self.interest, D('100')), (1, 0, 1))  # 50 left on one, 250 on the other
        self.assertEqual(self.ts[0].splits.count(), 1)

    def test_rest_category_gets_what_remains_after_earlier_rounds(self):
        assign_fixed_amount(self.qs, self.amort, D('50'))
        assign_fixed_amount(self.qs, self.interest, D('100'), self.food)
        self.assertEqual(self.parts(self.ts[0]), {'Amortization': D('-50'), 'Interest': D('-100'), 'Groceries': D('-850')})

    def test_through_the_bulk_bar(self):
        url = reverse('finance:categorize')
        base = {'scope': 'filter', 'filter_qs': 'q=Mortgage', 'next': reverse('finance:transactions')}
        self.client.post(url, {**base, 'category': self.amort.pk, 'amount': '50'})
        response = self.client.post(url, {**base, 'category': self.interest.pk, 'amount': '100'}, follow=True)
        self.assertEqual(self.parts(self.ts[0]), {'Amortization': D('-50'), 'Interest': D('-100')})
        self.assertContains(response, 'Put 100.00 of 2 transactions in Interest')
        self.assertNotContains(response, 'Left')
