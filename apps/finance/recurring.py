"""Finding transactions that keep coming back, so a whole group can be categorized at once.

Bank descriptions of the same payee vary in the details ('ICA MAXI 1234 STOCKHOLM', 'ICA MAXI 5678
STOCKHOLM'), so a description is boiled down to its letters: lower case, digits and punctuation
removed, spaces collapsed. Money out and money in are kept apart, since a refund from a shop is
usually not categorized like a purchase there. Only transactions with something not categorized
yet are grouped, and the amounts shown are that not-categorized part (for a partly split one, what
is left).
"""
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from django.db.models import Exists, OuterRef

from .categorizing import HALF_CENT, with_uncategorized_gap
from .parsing import CENT
from .models import Transaction, TransactionSplit

OUT, IN = 'out', 'in'
EMPTY_KEY = '(no text)'


PAYEE, BROAD, AMOUNT = 'payee', 'broad', 'amount'
MATCH_CHOICES = [
    (PAYEE, 'Same payee (phone and account numbers count)'),
    (BROAD, 'Loosely (ignore all numbers)'),
    (AMOUNT, 'Same payee and same amount'),
]
LONG_NUMBER = 6  # digit runs this long identify someone (a phone or account number); shorter ones are noise


def description_key(text, match=PAYEE):
    """What makes two descriptions 'the same payee'.

    PAYEE: lower case, punctuation removed, short numbers (a store number, a date part) dropped,
    long numbers kept, so 'Swish mottagen +46701234567' and '+46709876543' are different people.
    BROAD: all digits dropped, so every Swish payment is one group.
    """
    text = str(text or '').casefold()
    keep = LONG_NUMBER if match != BROAD else 10**9
    text = re.sub(r'\d+', lambda m: m.group() if len(m.group()) >= keep else ' ', text)
    return re.sub(r'[\W_]+', ' ', text).strip()[:200] or EMPTY_KEY


def group_key(description, amount, match=PAYEE):
    """The key of a transaction's group; with AMOUNT the amount is part of it."""
    key = description_key(description, match)
    if match == AMOUNT:
        key += f' | {abs(Decimal(str(amount))).quantize(CENT)}'
    return key


def direction_of(amount):
    return IN if amount > 0 else OUT


@dataclass
class Group:
    key: str
    direction: str
    sample: str = ''
    count: int = 0
    total: Decimal = Decimal('0')
    smallest: Decimal | None = None  # by absolute value
    largest: Decimal | None = None
    first: date | None = None
    last: date | None = None
    ids: list = field(default_factory=list, repr=False)
    current: Counter = field(default_factory=Counter, repr=False)  # category name -> transactions (only when including categorized ones)

    @property
    def current_list(self):
        """[(category name, count)], for templates (a Counter answers .items with a count, not the method)."""
        return list(self.current.items())

    @property
    def same_amount(self):
        return self.smallest == self.largest


def uncategorized(user, account=None, include_categorized=False):
    """Transactions of the user with something left to categorize (annotated with `gap`, the
    absolute amount left). With include_categorized, every transaction, so groups can be sorted again."""
    queryset = Transaction.objects.filter(account__owner=user).exclude(amount=0)
    if account:
        queryset = queryset.filter(account=account)
    queryset = with_uncategorized_gap(queryset)
    return queryset if include_categorized else queryset.filter(gap__gte=HALF_CENT)


def find_groups(user, account=None, min_count=2, include_categorized=False, match=PAYEE):
    """Groups of transactions with the same boiled-down description, most frequent first.

    Normally only uncategorized ones; with include_categorized all of them, and each group says
    which categories its transactions are in now."""
    groups = {}
    queryset = uncategorized(user, account, include_categorized)
    names = {}
    if include_categorized:
        for tid, name in TransactionSplit.objects.filter(transaction__in=queryset).values_list('transaction_id', 'category__name'):
            names.setdefault(tid, set()).add(name)
    rows = queryset.order_by('date', 'pk').values_list('pk', 'description', 'amount', 'date', 'gap')
    for pk, description, whole, day, gap in rows:
        direction = direction_of(whole)
        key = group_key(description, whole, match)
        # Amounts shown: the part not categorized yet (the whole amount when including categorized ones)
        left = Decimal(str(gap)).quantize(CENT)
        amount = whole if include_categorized else (left if whole > 0 else -left)
        group = groups.setdefault(
            (key, direction), Group(key, direction, description)
        )
        size = abs(amount)
        group.count += 1
        group.total += amount
        group.smallest = size if group.smallest is None else min(group.smallest, size)
        group.largest = size if group.largest is None else max(group.largest, size)
        group.first = group.first or day
        group.last = day
        group.sample = description  # the latest wording
        group.ids.append(pk)
        if include_categorized:
            group.current.update(names.get(pk) or ['Not categorized'])
    found = [g for g in groups.values() if g.count >= min_count]
    found.sort(key=lambda g: (-g.count, -abs(g.total), g.key))
    return found


def group_ids(user, key, direction, account=None, include_categorized=False, match=PAYEE):
    """Ids of the transactions that belong to one group, looked up fresh."""
    return [
        pk
        for pk, description, amount in uncategorized(user, account, include_categorized).values_list('pk', 'description', 'amount')
        if group_key(description, amount, match) == key and direction_of(amount) == direction
    ]
