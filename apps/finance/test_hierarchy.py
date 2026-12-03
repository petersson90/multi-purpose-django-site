from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction as db_transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User

from .categorizing import set_splits
from .forms import BulkCategorizeForm, CategoryForm, SplitForm
from .models import Account, Category, Transaction
from .tree import Tree

PASSWORD = 'a-long-unique-pass-9'
D = Decimal


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('a@example.com', PASSWORD)
        self.account = Account.objects.create(owner=self.user, name='Main')
        self.housing = self.cat('Housing')
        self.rent = self.cat('Rent', self.housing)
        self.insurance = self.cat('Home insurance', self.housing)
        self.food = self.cat('Food')
        self.client.force_login(self.user)

    def cat(self, name, parent=None, **kwargs):
        return Category.objects.create(owner=self.user, name=name, parent=parent, **kwargs)

    def tx(self, amount, description='x', day=date(2025, 1, 3)):
        return Transaction.objects.create(account=self.account, date=day, description=description, amount=D(amount))


class TreeTests(Base):
    def test_paths_order_and_subtrees(self):
        tree = Tree.for_owner(self.user)
        self.assertEqual(
            [label for _, label in tree.options()],
            ['Food', 'Housing', 'Housing › Home insurance', 'Housing › Rent'],
        )
        self.assertEqual(tree.path(self.insurance), 'Housing › Home insurance')
        self.assertEqual(tree.subtree_ids(self.housing.pk), {self.housing.pk, self.rent.pk, self.insurance.pk})
        self.assertEqual(tree.subtree_ids(self.food.pk), {self.food.pk})

    def test_depth_is_unlimited(self):
        deep = self.cat('Deep', self.rent)
        tree = Tree.for_owner(self.user)
        self.assertEqual(tree.path(deep), 'Housing › Rent › Deep')
        self.assertIn(deep.pk, tree.subtree_ids(self.housing.pk))
        self.assertEqual([(c.name, d) for c, d in tree.walk()][1:4], [('Housing', 0), ('Home insurance', 1), ('Rent', 1)])

    def test_options_can_leave_things_out(self):
        tree = Tree.for_owner(self.user)
        self.assertEqual([l for _, l in tree.options(exclude_ids=tree.subtree_ids(self.housing.pk))], ['Food'])


class RuleTests(Base):
    def test_cannot_be_its_own_ancestor(self):
        self.housing.parent = self.rent
        with self.assertRaisesMessage(ValidationError, 'under itself'):
            self.housing.full_clean()
        self.housing.parent = self.housing
        with self.assertRaisesMessage(ValidationError, 'under itself'):
            self.housing.full_clean()

    def test_deep_loop_is_caught_too(self):
        deep = self.cat('Deep', self.rent)
        self.housing.parent = deep
        with self.assertRaises(ValidationError):
            self.housing.full_clean()

    def test_other_users_category_cannot_be_a_parent(self):
        stranger = Category.objects.create(owner=User.objects.create_user('b@example.com', PASSWORD), name='Theirs')
        self.food.parent = stranger
        with self.assertRaises(ValidationError):
            self.food.full_clean()

    def test_transfers_are_top_level_and_cannot_have_children(self):
        with self.assertRaisesMessage(ValidationError, 'must be top-level'):
            Category(owner=self.user, name='Card payment', parent=self.food, is_transfer=True).full_clean()
        card = self.cat('Card payment', is_transfer=True)
        with self.assertRaisesMessage(ValidationError, 'cannot have subcategories'):
            Category(owner=self.user, name='Sub', parent=card).full_clean()
        loan = Account.objects.create(owner=self.user, name='Loan', kind='loan')
        with self.assertRaisesMessage(ValidationError, 'must be top-level'):
            Category(owner=self.user, name='Amort', parent=self.food, linked_account=loan).full_clean()

    def test_a_category_with_subcategories_cannot_become_a_transfer(self):
        self.housing.is_transfer = True
        with self.assertRaisesMessage(ValidationError, 'subcategories cannot be a transfer'):
            self.housing.full_clean()

    def test_parent_with_children_cannot_be_deleted(self):
        with self.assertRaises(ProtectedError):
            self.housing.delete()

    def test_names_stay_unique_across_the_whole_tree(self):
        with self.assertRaises(IntegrityError), db_transaction.atomic():
            self.cat('rent', self.food)


class FormTests(Base):
    def test_parent_choices_exclude_self_descendants_and_transfers(self):
        self.cat('Card payment', is_transfer=True)
        form = CategoryForm(self.user, instance=self.housing)
        labels = [label for _, label in form.fields['parent'].choices if label != '— top level —']
        self.assertEqual(labels, ['Food'])
        labels = [label for _, label in CategoryForm(self.user).fields['parent'].choices if label != '— top level —']
        self.assertEqual(labels, ['Food', 'Housing', 'Housing › Home insurance', 'Housing › Rent'])

    def test_a_loop_cannot_be_submitted(self):
        form = CategoryForm(self.user, {'name': 'Housing', 'parent': self.rent.pk}, instance=self.housing)
        self.assertFalse(form.is_valid())
        self.assertIn('parent', form.errors)

    def test_selectors_show_the_path_in_tree_order(self):
        tree = Tree.for_owner(self.user)
        expected = ['Food', 'Housing', 'Housing › Home insurance', 'Housing › Rent']
        labels = lambda field: [label for value, label in field.choices if value]
        self.assertEqual(labels(SplitForm(tree=tree).fields['category']), expected)
        self.assertEqual(labels(BulkCategorizeForm(self.user).fields['category']), expected)

    def test_subcategory_can_be_created_and_moved_through_the_pages(self):
        self.client.post(reverse('finance:category_create'), {'name': 'Water', 'parent': self.housing.pk})
        water = Category.objects.get(name='Water')
        self.assertEqual(water.parent, self.housing)
        self.client.post(reverse('finance:category_edit', args=[water.pk]), {'name': 'Water', 'parent': ''})
        water.refresh_from_db()
        self.assertIsNone(water.parent)

    def test_list_filter_and_bulk_menu_show_paths(self):
        page = self.client.get(reverse('finance:transactions'))
        self.assertIn('Housing › Rent', [label for _, label in page.context['filters'].fields['category'].choices])
        self.tx('-5')
        self.assertContains(self.client.get(reverse('finance:transactions')), 'Housing › Rent')


class BehaviourTests(Base):
    def test_filtering_on_a_parent_includes_its_subcategories_once(self):
        both = self.tx('-100', 'Both')
        set_splits(both, [(self.rent, D('-60')), (self.insurance, D('-40'))])
        set_splits(self.tx('-30', 'Direct'), [(self.housing, D('-30'))])
        set_splits(self.tx('-20', 'Other'), [(self.food, D('-20'))])
        self.tx('-1', 'Nothing')
        url = reverse('finance:transactions')
        names = lambda **p: sorted(t.description for t in self.client.get(url, p).context['page'].object_list)
        self.assertEqual(names(category=self.housing.pk), ['Both', 'Direct'])  # 'Both' once, not twice
        self.assertEqual(names(category=self.rent.pk), ['Both'])
        self.assertEqual(names(category=self.food.pk), ['Other'])
        self.assertEqual(self.client.get(url, {'category': self.housing.pk}).context['page'].paginator.count, 2)

    def test_overview_rolls_children_into_parents_and_adds_up(self):
        set_splits(self.tx('-100', 'Both'), [(self.rent, D('-60')), (self.insurance, D('-40'))])
        set_splits(self.tx('-30', 'Direct'), [(self.housing, D('-30'))])
        set_splits(self.tx('-20', 'Other'), [(self.food, D('-20'))])
        self.tx('-5', 'Nothing')
        context = self.client.get(reverse('finance:categories')).context
        rows = [(r['category'].name, r['depth'], r.get('direct', False), r['count'], r['total']) for r in context['rows']]
        self.assertEqual(rows, [
            ('Food', 0, False, 1, D('-20')),
            ('Housing', 0, False, 2, D('-130')),  # 2 transactions, not 3 entries
            ('Home insurance', 1, False, 1, D('-40')),
            ('Rent', 1, False, 1, D('-60')),
            ('Housing', 1, True, 1, D('-30')),  # 'directly in Housing'
        ])
        top = sum(r['total'] for r in context['rows'] if r['depth'] == 0)
        self.assertEqual(top + context['uncategorized']['total'], context['everything']['total'])
        self.assertEqual(context['uncategorized'], {'count': 1, 'total': D('-5')})

    def test_transfers_are_listed_separately_and_still_add_up(self):
        card = self.cat('Card payment', is_transfer=True)
        set_splits(self.tx('-500', 'Pay card'), [(card, D('-500'))])
        set_splits(self.tx('-20'), [(self.food, D('-20'))])
        context = self.client.get(reverse('finance:categories')).context
        self.assertEqual([r['category'].name for r in context['rows']], ['Food', 'Housing', 'Home insurance', 'Rent'])
        self.assertEqual([(r['category'].name, r['total']) for r in context['transfer_rows']], [('Card payment', D('-500'))])
        self.assertEqual(context['everything']['total'], D('-520'))

    def test_bulk_and_split_editor_accept_a_subcategory(self):
        t = self.tx('-50')
        self.client.post(reverse('finance:categorize'), {'category': self.rent.pk, 'scope': 'selected', 'ids': [t.pk]})
        self.assertEqual(list(t.splits.values_list('category__name', flat=True)), ['Rent'])

    def test_deleting_a_parent_through_the_page_is_refused(self):
        response = self.client.post(reverse('finance:category_delete', args=[self.housing.pk]), follow=True)
        self.assertTrue(Category.objects.filter(pk=self.housing.pk).exists())
        self.assertContains(response, 'has subcategories')
        for child in (self.rent, self.insurance):
            self.client.post(reverse('finance:category_delete', args=[child.pk]))
        self.client.post(reverse('finance:category_delete', args=[self.housing.pk]))
        self.assertFalse(Category.objects.filter(pk=self.housing.pk).exists())
