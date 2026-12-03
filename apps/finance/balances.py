"""What each account is worth right now, and how it got there.

An account's balance is derived, never stored:

* bank account, card, loan:  its own transactions, minus the splits that other accounts' payments
  put into categories linked to it. (A payment of -3 000 from the bank, split into 'Mortgage
  amortization' linked to the Mortgage account, moves the loan from -2 000 000 to -1 997 000.)
* asset (e.g. an apartment):  its latest valuation.

Debts are negative, so adding all balances of one currency gives net worth.
"""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Case, Count, DecimalField, F, Max, OuterRef, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce

from .models import Account, Transaction, TransactionSplit, Valuation

MONEY = DecimalField(max_digits=16, decimal_places=2)
ZERO = Value(Decimal('0'), output_field=MONEY)


def accounts_with_balances(user):
    """The user's accounts, each annotated with total, transaction_count, last_date and valued_on."""
    linked = (
        TransactionSplit.objects.filter(category__linked_account=OuterRef('pk'))
        .order_by()
        .values('category__linked_account')
        .annotate(total=Sum('amount'))
        .values('total')
    )
    latest = Valuation.objects.filter(account=OuterRef('pk')).order_by('-date', '-id')
    return (
        Account.objects.filter(owner=user)
        .annotate(
            own_total=Coalesce(Sum('transactions__amount'), ZERO, output_field=MONEY),
            transaction_count=Count('transactions'),
            last_date=Max('transactions__date'),
            linked_total=Coalesce(Subquery(linked, output_field=MONEY), ZERO, output_field=MONEY),
            latest_value=Subquery(latest.values('value')[:1], output_field=MONEY),
            valued_on=Subquery(latest.values('date')[:1]),
        )
        .annotate(
            total=Case(
                When(kind=Account.Kind.ASSET, then=Coalesce('latest_value', ZERO)),
                default=F('own_total') - F('linked_total'),
                output_field=MONEY,
            )
        )
    )


def net_worth_by_currency(accounts):
    """[(currency, assets, debts, net)] where debts are the negative balances."""
    totals = defaultdict(lambda: [Decimal('0'), Decimal('0')])
    for account in accounts:
        totals[account.currency][0 if account.total >= 0 else 1] += account.total
    return [(currency, up, down, up + down) for currency, (up, down) in sorted(totals.items())]


def statement(account):
    """Every movement on a non-asset account, newest first, each with the balance after it.

    Combines the account's own transactions with the movements implied by splits in categories
    linked to it, which are marked with the account the payment came from.
    """
    entries = [
        {
            'date': t.date,
            'order': (0, t.pk),
            'description': t.description,
            'amount': t.amount,
            'transaction': t,
            'source': '',
        }
        for t in Transaction.objects.filter(account=account)
    ]
    entries += [
        {
            'date': split.transaction.date,
            'order': (1, split.pk),
            'description': f'{split.category.name}: {split.transaction.description}'.strip(': '),
            'amount': -split.amount,
            'transaction': split.transaction,
            'source': split.transaction.account.name,
        }
        for split in TransactionSplit.objects.filter(category__linked_account=account).select_related(
            'category', 'transaction__account'
        )
    ]
    entries.sort(key=lambda e: (e['date'], e['order']))
    running = Decimal('0')
    for entry in entries:
        running += entry['amount']
        entry['balance'] = running
    entries.reverse()
    return entries
