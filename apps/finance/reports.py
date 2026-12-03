"""Spending and income per category and month, and the average per month over a whole period.

The average divides by the number of calendar months in the period, counting months in which a
category had nothing. That is deliberate: a yearly insurance premium paid once in March is
1/12 of its amount per month, not one large 'month'. Transactions are placed in the month of
their own date.

Transfers between the user's own accounts (a card payment, a mortgage amortization) are listed
separately and left out of the net figure, since they only move money around.

The report is split in income, expenses and savings. A category belongs to income when its total
over the period is positive (a salary, a refund-heavy category) and to expenses otherwise; money
that is not categorized yet is split by direction. Savings are the categories marked as savings,
shown as the amount put aside (positive), with that as a percentage of the income.
"""
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal

from django.db.models import Exists, Max, Min, OuterRef, Q, Sum
from django.db.models.functions import TruncMonth

from .categorizing import HALF_CENT, with_uncategorized_gap
from .models import Category, Transaction, TransactionSplit
from .parsing import CENT
from .tree import Tree

ZERO = Decimal('0')
MAX_MONTHS = 360


def month_start(day):
    return day.replace(day=1)


def month_end(day):
    return day.replace(day=monthrange(day.year, day.month)[1])


def month_list(first, last):
    """First-of-month dates from first's month to last's month, inclusive."""
    months, current, last = [], month_start(first), month_start(last)
    while current <= last:
        months.append(current)
        current = date(current.year + (current.month == 12), current.month % 12 + 1, 1)
    return months


def data_range(user, account=None):
    """(first, last) date of real activity, or None when there are no transactions.

    Activity means money that is spending or income: a transaction with something in a normal
    category or something not categorized yet. A transaction only filed under transfers, such as
    an opening balance dated the day before the first statement, does not count, so it does not
    add an empty month to the default period. If there is nothing but transfers, all dates count.
    """
    everything = Transaction.objects.filter(account__owner=user)
    if account:
        everything = everything.filter(account=account)
    real = with_uncategorized_gap(everything).filter(
        Q(gap__gte=HALF_CENT)
        | Exists(TransactionSplit.objects.filter(transaction=OuterRef('pk'), category__is_transfer=False))
    )
    for queryset in (real, everything):
        found = queryset.aggregate(first=Min('date'), last=Max('date'))
        if found['first']:
            return found['first'], found['last']
    return None


@dataclass
class Row:
    label: str
    cells: list
    n_months: int
    depth: int = 0
    category: Category | None = None
    direct: bool = False  # money put straight into a parent category
    kind: str = ''  # '', 'uncategorized', 'net', 'everything'
    total: Decimal = field(init=False)
    average: Decimal = field(init=False)

    def __post_init__(self):
        self.total = sum(self.cells, ZERO)
        self.average = (self.total / self.n_months).quantize(CENT)

    @property
    def indent(self):
        return 0.6 + 1.5 * self.depth


@dataclass
class Rate:
    """A percentage per month and for the whole period; None where there is no income to compare with."""

    label: str
    cells: list
    total: Decimal | None
    kind: str = 'rate'


@dataclass
class Report:
    months: list
    rows: list  # the whole category tree, transfers left out, in tree order
    uncategorized: Row  # money in and out together
    net: Row  # income + expenses, i.e. what is left before savings
    transfer_rows: list  # every transfer root, savings included, as stored (money out is negative)
    everything: Row
    income_rows: list = field(default_factory=list)
    expense_rows: list = field(default_factory=list)
    savings_rows: list = field(default_factory=list)  # as amounts put aside (positive)
    other_transfer_rows: list = field(default_factory=list)
    uncategorized_in: Row | None = None
    uncategorized_out: Row | None = None
    income: Row | None = None
    expenses: Row | None = None
    saved: Row | None = None
    saved_rate: Rate | None = None

    @property
    def n_months(self):
        return len(self.months)


def _add(a, b):
    return [x + y for x, y in zip(a, b)]


def _negated(rows):
    return [replace(row, cells=[-x for x in row.cells]) for row in rows]


def monthly_report(user, first_month, last_month, account=None):
    months = month_list(first_month, last_month)
    n = len(months)
    column = {month: i for i, month in enumerate(months)}
    transactions = Transaction.objects.filter(
        account__owner=user, date__gte=month_start(first_month), date__lte=month_end(last_month)
    )
    if account:
        transactions = transactions.filter(account=account)

    everything = [ZERO] * n
    for item in transactions.annotate(month=TruncMonth('date')).values('month').annotate(total=Sum('amount')):
        everything[column[item['month']]] = item['total']

    direct = defaultdict(lambda: [ZERO] * n)
    splits = TransactionSplit.objects.filter(transaction__in=transactions)
    for item in (
        splits.annotate(month=TruncMonth('transaction__date')).values('category', 'month').annotate(total=Sum('amount'))
    ):
        direct[item['category']][column[item['month']]] += item['total']

    # What is not categorized yet, by direction: the part of each transaction no split covers.
    unc_in, unc_out = [ZERO] * n, [ZERO] * n
    left_over = with_uncategorized_gap(transactions).filter(gap__gte=HALF_CENT)
    for day, amount, gap in left_over.values_list('date', 'amount', 'gap'):
        left = Decimal(str(gap)).quantize(CENT)
        i = column[month_start(day)]
        if amount > 0:
            unc_in[i] += left
        else:
            unc_out[i] -= left

    tree = Tree.for_owner(user)

    def rows_for(category, depth):
        """Rows for the category and everything below it, plus the category's rolled-up figures."""
        rolled, below = list(direct[category.pk]), []
        for child in tree.children[category.pk]:
            child_rows, child_total = rows_for(child, depth + 1)
            below += child_rows
            rolled = _add(rolled, child_total)
        rows = []
        if any(rolled) or below:
            rows.append(Row(category.name, rolled, n, depth, category))
        rows += below
        if tree.children[category.pk] and any(direct[category.pk]):
            rows.append(Row(category.name, list(direct[category.pk]), n, depth + 1, category, direct=True))
        return rows, rolled

    spending_rows, spending = [], [ZERO] * n
    income_rows, income_cells = [], list(unc_in)
    expense_rows, expense_cells = [], list(unc_out)
    transfer_rows, savings_rows, other_rows = [], [], []
    savings = [ZERO] * n
    for root in tree.roots():
        rows, rolled = rows_for(root, 0)
        if root.is_transfer:
            transfer_rows += rows
            if root.is_savings:
                savings_rows += rows
                savings = _add(savings, rolled)
            else:
                other_rows += rows
        else:
            spending_rows += rows
            spending = _add(spending, rolled)
            if sum(rolled, ZERO) > 0:
                income_rows += rows
                income_cells = _add(income_cells, rolled)
            else:
                expense_rows += rows
                expense_cells = _add(expense_cells, rolled)

    saved_cells = [-x for x in savings]
    saved = Row('Saved', saved_cells, n, kind='saved')
    income = Row('Total income', income_cells, n, kind='subtotal')

    def percent(part, whole):
        return (part / whole * 100).quantize(Decimal('0.1')) if whole > 0 else None

    rate = Rate('Saved, % of income', [percent(a, b) for a, b in zip(saved_cells, income_cells)], percent(saved.total, income.total))

    uncategorized = _add(unc_in, unc_out)
    return Report(
        months=months,
        rows=spending_rows,
        uncategorized=Row('Not categorized', uncategorized, n, kind='uncategorized'),
        net=Row('Income minus expenses', _add(spending, uncategorized), n, kind='net'),
        transfer_rows=transfer_rows,
        everything=Row('All transactions', everything, n, kind='everything'),
        income_rows=income_rows,
        expense_rows=expense_rows,
        savings_rows=_negated(savings_rows),
        other_transfer_rows=other_rows,
        uncategorized_in=Row('Not categorized (money in)', unc_in, n, kind='uncategorized'),
        uncategorized_out=Row('Not categorized (money out)', unc_out, n, kind='uncategorized'),
        income=income,
        expenses=Row('Total expenses', expense_cells, n, kind='subtotal'),
        saved=saved,
        saved_rate=rate,
    )
