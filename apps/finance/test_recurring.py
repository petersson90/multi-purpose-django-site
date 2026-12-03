from datetime import date
from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User

from . import recurring
from .categorizing import set_splits
from .models import Account, Category, Transaction, TransactionSplit

D = Decimal
PASSWORD = 'a-long-unique-pass-9'


class KeyTests(SimpleTestCase):
    def test_digits_punctuation_and_case_are_ignored(self):
        self.assertEqual(recurring.description_key('ICA MAXI 1234 STOCKHOLM'), 'ica maxi stockholm')
        self.assertEqual(recurring.description_key('ica maxi  5678-Stockholm'), 'ica maxi stockholm')
        self.assertEqual(recurring.description_key('Köp 25-01-03 Åhléns'), 'köp åhléns')
        self.assertEqual(recurring.description_key('12345'), recurring.EMPTY_KEY)  # short numbers are noise
        self.assertEqual(recurring.description_key(None), recurring.EMPTY_KEY)


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a@example.com', PASSWORD)
        self.account = Account.objects.create(owner=self.user, name='Main')
        self.food = Category.objects.create(owner=self.user, name='Groceries')
        self.rest = Category.objects.create(owner=self.user, name='Other')
        self.client.force_login(self.user)

    def tx(self, amount, description, day=date(2025, 1, 3), account=None):
        return Transaction.objects.create(account=account or self.account, date=day, description=description, amount=D(amount))


class GroupTests(Base):
    def test_groups_by_payee_with_counts_and_ranges(self):
        self.tx('-100', 'ICA MAXI 1', date(2025, 1, 1))
        self.tx('-250', 'ICA Maxi 22', date(2025, 3, 1))
        self.tx('-50', 'Circle K')
        groups = recurring.find_groups(self.user, min_count=1)
        self.assertEqual([g.count for g in groups], [2, 1])
        ica = groups[0]
        self.assertEqual((ica.total, ica.smallest, ica.largest), (D('-350'), D('100'), D('250')))
        self.assertEqual((ica.first, ica.last), (date(2025, 1, 1), date(2025, 3, 1)))
        self.assertEqual([g.key for g in recurring.find_groups(self.user)], ['ica maxi'])

    def test_money_in_and_out_are_separate_groups(self):
        self.tx('-100', 'Shop'); self.tx('-20', 'Shop'); self.tx('30', 'Shop')
        groups = recurring.find_groups(self.user, min_count=1)
        self.assertEqual(sorted((g.direction, g.count) for g in groups), [('in', 1), ('out', 2)])

    def test_categorized_partly_split_and_zero_are_left_out(self):
        done = self.tx('-100', 'Shop'); set_splits(done, [(self.food, D('-100'))])
        part = self.tx('-100', 'Shop'); set_splits(part, [(self.food, D('-40'))])
        self.tx('0', 'Shop'); self.tx('-5', 'Shop')
        (group,) = recurring.find_groups(self.user, min_count=1)
        self.assertEqual(group.count, 2)  # the partly split one (60 left) and the 5
        self.assertEqual((group.total, group.largest), (D('-65'), D('60')))
        self.assertNotIn(done.pk, group.ids)

    def test_a_partly_sorted_group_can_be_sorted_again(self):
        for _ in range(2):
            self.tx('-1000', 'Mortgage')
        self.client.post(reverse('finance:recurring_apply'), {'key': 'mortgage', 'direction': 'out', 'category': self.food.pk, 'amount': '50'})
        self.client.post(reverse('finance:recurring_apply'), {'key': 'mortgage', 'direction': 'out', 'category': self.rest.pk, 'amount': '100'})
        for t in Transaction.objects.filter(description='Mortgage'):
            self.assertEqual({s.category.name: s.amount for s in t.splits.all()}, {'Groceries': D('-50'), 'Other': D('-100')})

    def test_only_own_data_and_account_filter(self):
        other = User.objects.create_user('b@example.com', PASSWORD)
        self.tx('-1', 'Shop', account=Account.objects.create(owner=other, name='Theirs'))
        card = Account.objects.create(owner=self.user, name='Card')
        self.tx('-1', 'Shop'); self.tx('-1', 'Shop', account=card)
        self.assertEqual(recurring.find_groups(self.user, min_count=1)[0].count, 2)
        self.assertEqual(recurring.find_groups(self.user, card, min_count=1)[0].count, 1)


class PageTests(Base):
    def post(self, **extra):
        data = {'key': 'ica maxi', 'direction': 'out', 'category': self.food.pk, **extra}
        return self.client.post(reverse('finance:recurring_apply'), data, follow=True)

    def setUp(self):
        super().setUp()
        self.a = self.tx('-100', 'ICA MAXI 1'); self.b = self.tx('-200', 'ICA Maxi 2')
        self.income = self.tx('50', 'ICA Maxi refund')
        self.other = self.tx('-10', 'Circle K')

    def test_page_lists_groups(self):
        page = self.client.get(reverse('finance:recurring'))
        self.assertContains(page, 'ICA Maxi 2')  # the latest wording represents the group
        self.assertEqual([g.count for g in page.context['groups']], [2])
        self.assertEqual(page.context['total_left'], 4)
        self.assertContains(self.client.get(reverse('finance:recurring') + '?min=1'), 'Circle K')

    def test_apply_sorts_the_whole_group_and_nothing_else(self):
        response = self.post()
        self.assertEqual(TransactionSplit.objects.filter(category=self.food).count(), 2)
        self.assertEqual(self.income.splits.count() + self.other.splits.count(), 0)
        self.assertContains(response, 'Put 2 transactions in Groceries.')

    def test_never_overwrites_existing_categories(self):
        set_splits(self.a, [(self.rest, D('-100'))])
        self.post()
        self.assertEqual(list(self.a.splits.values_list('category__name', flat=True)), ['Other'])
        self.assertEqual(self.b.splits.get().category, self.food)

    def test_fixed_amount_with_rest(self):
        self.post(amount='60', rest_category=self.rest.pk)
        self.assertEqual({s.category.name: s.amount for s in self.b.splits.all()}, {'Groceries': D('-60'), 'Other': D('-140')})

    def test_bad_input_and_other_users_category(self):
        stranger = Category.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='Secret')
        self.post(category=stranger.pk)
        self.post(category='')
        self.post(direction='sideways')
        self.assertEqual(TransactionSplit.objects.count(), 0)

    def test_apply_needs_post_and_login(self):
        self.assertEqual(self.client.get(reverse('finance:recurring_apply')).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('finance:recurring')).status_code, 302)
        self.assertEqual(self.client.post(reverse('finance:recurring_apply'), {}).status_code, 302)

    def test_account_filter_limits_the_apply(self):
        card = Account.objects.create(owner=self.user, name='Card')
        c = self.tx('-9', 'ICA Maxi', account=card)
        self.post(account=card.pk)
        self.assertEqual(c.splits.count(), 1)
        self.assertEqual(self.a.splits.count(), 0)


class IncludeCategorizedTests(PageTests):
    def test_groups_can_include_categorized_and_show_where_they_are(self):
        set_splits(self.a, [(self.rest, D('-100'))])
        groups = recurring.find_groups(self.user, include_categorized=True)
        ica = next(g for g in groups if g.key == 'ica maxi' and g.direction == 'out')
        self.assertEqual(ica.count, 2)
        self.assertEqual(dict(ica.current), {'Other': 1, 'Not categorized': 1})
        page = self.client.get(reverse('finance:recurring') + '?all=1')
        self.assertContains(page, 'Other (1)')
        self.assertContains(page, 'Existing categories on those transactions are replaced')

    def test_default_page_offers_the_switch_and_hides_categorized(self):
        set_splits(self.a, [(self.rest, D('-100'))])
        self.assertEqual(recurring.find_groups(self.user, min_count=1)[0].count, 1)
        self.assertContains(self.client.get(reverse('finance:recurring')), 'include transactions that already have a category')

    def test_apply_with_overwrite_replaces_existing_categories(self):
        set_splits(self.a, [(self.rest, D('-100'))])
        self.post(overwrite='on')
        self.assertEqual(self.a.splits.get().category, self.food)
        self.assertEqual(self.b.splits.get().category, self.food)

    def test_apply_with_overwrite_and_amount(self):
        set_splits(self.a, [(self.rest, D('-100'))])
        self.post(overwrite='on', amount='30', rest_category=self.rest.pk)
        self.assertEqual({s.category.name: s.amount for s in self.a.splits.all()}, {'Groceries': D('-30'), 'Other': D('-70')})


class MatchModeTests(Base):
    def swish(self, number, amount='-100', day=date(2025, 1, 3)):
        return self.tx(amount, f'Swish betalning +{number}', day)

    def test_payee_mode_keeps_long_numbers_so_swish_contacts_are_separate(self):
        self.assertEqual(recurring.description_key('Swish betalning +46701234567'), 'swish betalning 46701234567')
        self.assertNotEqual(recurring.description_key('Swish +46701234567'), recurring.description_key('Swish +46709876543'))
        self.assertEqual(recurring.description_key('Swish +46701234567', recurring.BROAD), 'swish')
        self.assertEqual(recurring.description_key('ICA MAXI 1234', recurring.PAYEE), 'ica maxi')

    def test_default_grouping_separates_people_loose_grouping_joins_them(self):
        for number in ('46701234567', '46701234567', '46701234567', '46709876543', '46709876543'):
            self.swish(number)
        self.assertEqual([g.count for g in recurring.find_groups(self.user)], [3, 2])
        (loose,) = recurring.find_groups(self.user, match=recurring.BROAD)
        self.assertEqual(loose.count, 5)

    def test_amount_mode_splits_a_payee_by_amount(self):
        for amount in ('-8000', '-8000', '-8000', '-7500.50', '-7500.50', '-12'):
            self.tx(amount, 'Bolån betalning')
        groups = recurring.find_groups(self.user, match=recurring.AMOUNT)
        self.assertEqual([(g.count, g.largest) for g in groups], [(3, D('8000')), (2, D('7500.50'))])
        self.assertTrue(all(g.same_amount for g in groups))

    def test_amount_mode_ignores_the_sign_but_not_the_direction(self):
        self.tx('-50', 'Shop'); self.tx('-50', 'Shop'); self.tx('50', 'Shop')
        groups = recurring.find_groups(self.user, min_count=1, match=recurring.AMOUNT)
        self.assertEqual(sorted((g.direction, g.count) for g in groups), [('in', 1), ('out', 2)])


class MatchModePageTests(Base):
    def setUp(self):
        super().setUp()
        self.a1, self.a2 = self.tx('-100', 'Swish +46701234567'), self.tx('-50', 'Swish +46701234567')
        self.b1 = self.tx('-70', 'Swish +46709876543')
        self.b2 = self.tx('-30', 'Swish +46709876543')

    def apply(self, key, **extra):
        return self.client.post(reverse('finance:recurring_apply'), {'key': key, 'direction': 'out', 'category': self.food.pk, **extra}, follow=True)

    def test_page_defaults_to_payee_and_offers_the_choices(self):
        page = self.client.get(reverse('finance:recurring'))
        self.assertEqual(len(page.context['groups']), 2)
        self.assertContains(page, 'Loosely (ignore all numbers)')
        self.assertEqual(page.context['match'], 'payee')
        self.assertEqual(len(self.client.get(reverse('finance:recurring') + '?match=broad').context['groups']), 1)
        self.assertEqual(self.client.get(reverse('finance:recurring') + '?match=nonsense').context['match'], 'payee')

    def test_applying_one_group_leaves_the_other_person_alone(self):
        self.apply('swish 46701234567')
        self.assertEqual(self.a1.splits.count() + self.a2.splits.count(), 2)
        self.assertEqual(self.b1.splits.count() + self.b2.splits.count(), 0)

    def test_the_apply_uses_the_same_match_mode_as_the_page(self):
        self.apply('swish', match='broad')
        self.assertEqual(TransactionSplit.objects.count(), 4)
        self.apply('swish 46701234567', match='broad', category=self.rest.pk)  # no such group in broad mode
        self.assertEqual(TransactionSplit.objects.filter(category=self.rest).count(), 0)

    def test_amount_mode_through_the_page(self):
        c = self.tx('-100', 'Swish +46701234567')
        page = self.client.get(reverse('finance:recurring') + '?match=amount')
        (group,) = page.context['groups']
        self.apply(group.key, match='amount')
        self.assertEqual({a.pk for a in (self.a1, c) if a.splits.exists()}, {self.a1.pk, c.pk})
        self.assertEqual(self.a2.splits.count(), 0)
