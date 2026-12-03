"""Putting transactions into categories. Plain functions, no request handling.

A transaction's amount can be divided into splits, each with a category. Whatever is not placed in
a category is the transaction's 'not categorized' part; it is computed, never stored.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction as db_transaction
from django.db.models import DecimalField, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Abs, Coalesce

from .models import TransactionSplit

CHUNK = 500
MONEY = DecimalField(max_digits=16, decimal_places=2)

# SQLite keeps decimals as floating point, so compare amounts with a half-cent tolerance
# instead of exact equality when asking 'is there anything left that is not categorized?'.
HALF_CENT = Decimal('0.005')


def with_uncategorized_gap(queryset):
    """Annotate transactions with `gap`: how much of the amount is not in any category."""
    assigned = (
        TransactionSplit.objects.filter(transaction=OuterRef('pk'))
        .order_by()
        .values('transaction')
        .annotate(total=Sum('amount'))
        .values('total')
    )
    return queryset.annotate(
        gap=Abs(F('amount') - Coalesce(Subquery(assigned, output_field=MONEY), Value(Decimal('0')), output_field=MONEY))
    )


def plan_splits(transaction, rows):
    """Validate form rows and turn them into [(category, signed amount)].

    rows is a list of (category or None, amount or None) as typed by the user. Amounts are typed
    as positive numbers; the sign of the transaction is applied here. A row with a category but no
    amount receives whatever is left over (at most one such row). Raises ValidationError.
    """
    given, blanks, seen = [], [], set()
    for category, amount in rows:
        if category is None and amount is None:
            continue
        if category is None:
            raise ValidationError('Choose a category for every amount.')
        if category.pk in seen:
            raise ValidationError(f'“{category.name}” is used more than once. Combine those amounts into one row.')
        seen.add(category.pk)
        if amount is None:
            blanks.append(category)
            continue
        if amount == 0:
            raise ValidationError('An amount of zero is not allowed.')
        given.append((category, abs(amount)))
    if not given and not blanks:
        return []
    if transaction.amount == 0:
        raise ValidationError('A transaction of 0 cannot be categorized.')

    total = abs(transaction.amount)
    used = sum((amount for _, amount in given), Decimal('0'))
    if used > total:
        raise ValidationError(f"The amounts add up to {used}, which is more than the transaction's {total}.")
    if len(blanks) > 1:
        raise ValidationError('Only one row can be left without an amount; it receives the remainder.')
    if blanks:
        rest = total - used
        if rest == 0:
            raise ValidationError('Nothing is left over for the row without an amount.')
        given.append((blanks[0], rest))
    sign = 1 if transaction.amount > 0 else -1
    return [(category, sign * amount) for category, amount in given]


@db_transaction.atomic
def set_splits(transaction, plan):
    """Replace the transaction's splits with plan, as returned by plan_splits()."""
    transaction.splits.all().delete()
    TransactionSplit.objects.bulk_create(
        [TransactionSplit(transaction=transaction, category=category, amount=amount) for category, amount in plan]
    )


def _spread(transactions, category, amount, rest_category, overwrite):
    """Shared by the bulk actions. Returns (changed, skipped, too_small).

    Money goes into the part of each transaction that is not categorized yet, so categories
    that are already there stay and a transaction can be sorted in several rounds (50 to one
    category now, 100 to another later). With `amount`, that amount (typed positive, with the
    transaction's sign) goes to `category` and what is still left to `rest_category`, if given.
    Without `amount`, everything that is left goes to `category`. A category the transaction is
    already in gets the money added to its existing split. With `overwrite`, the existing splits
    are dropped first. Skipped: a transaction of 0, or one with nothing left to categorize.
    too_small: fewer left than `amount`.
    """
    changed = skipped = too_small = 0
    create, bump, replace = [], [], []
    for transaction in transactions.prefetch_related('splits'):
        if transaction.amount == 0:
            skipped += 1
            continue
        sign = 1 if transaction.amount > 0 else -1
        existing = [] if overwrite else list(transaction.splits.all())
        left = abs(transaction.amount) - abs(sum((split.amount for split in existing), Decimal('0')))
        if left < HALF_CENT:
            skipped += 1
            continue
        if amount is not None and left < amount - HALF_CENT:
            too_small += 1
            continue
        take = left if amount is None else amount
        parts = [(category, take)]
        if rest_category is not None and left - take >= HALF_CENT:
            parts.append((rest_category, left - take))
        by_category = {split.category_id: split for split in existing}
        for target, part in parts:
            if target.pk in by_category:
                split = by_category[target.pk]
                split.amount += sign * part
                bump.append(split)
            else:
                create.append(TransactionSplit(transaction=transaction, category=target, amount=sign * part))
        if overwrite and transaction.splits.all():
            replace.append(transaction.pk)
        changed += 1
    with db_transaction.atomic():
        for start in range(0, len(replace), CHUNK):
            TransactionSplit.objects.filter(transaction_id__in=replace[start : start + CHUNK]).delete()
        TransactionSplit.objects.bulk_update(bump, ['amount'], batch_size=CHUNK)
        TransactionSplit.objects.bulk_create(create, batch_size=CHUNK)
    return changed, skipped, too_small


def assign_category(transactions, category, overwrite=False):
    """Put what is not categorized yet of each transaction in `category`. Returns (changed, skipped).

    For a transaction without categories that is its whole amount. Transactions with nothing left
    to categorize (and those of 0) are skipped. With overwrite, existing categories are replaced
    and the whole amount goes to `category`.
    """
    changed, skipped, _ = _spread(transactions, category, None, None, overwrite)
    return changed, skipped


def assign_fixed_amount(transactions, category, amount, rest_category=None, overwrite=False):
    """Put a fixed `amount` of each transaction in `category`. Returns (changed, skipped, too_small).

    See _spread(): the amount comes out of what is not categorized yet, so it can be repeated for
    other categories until nothing is left.
    """
    return _spread(transactions, category, abs(amount), rest_category, overwrite)
