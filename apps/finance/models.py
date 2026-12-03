
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q, Sum
from django.db.models.functions import Lower
from django.utils.translation import gettext_lazy as _

from apps.core.models import TimeStampedModel


class Account(TimeStampedModel):
    """A bank account or credit card whose transactions are tracked."""

    class Kind(models.TextChoices):
        BANK = 'bank', _('Bank account')
        CARD = 'card', _('Credit card')
        LOAN = 'loan', _('Loan or mortgage')
        ASSET = 'asset', _('Asset, e.g. property')

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='finance_accounts'
    )
    name = models.CharField(_('name'), max_length=80)
    kind = models.CharField(_('type'), max_length=10, choices=Kind.choices, default=Kind.BANK)
    currency = models.CharField(_('currency'), max_length=3, default='SEK')

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['owner', 'name'], name='unique_account_name_per_owner'),
        ]

    def __str__(self):
        return self.name

    @property
    def is_asset(self):
        """Assets have no transactions; their value is the latest Valuation."""
        return self.kind == self.Kind.ASSET


class Valuation(TimeStampedModel):
    """What an asset account (e.g. an apartment) was worth on a given date."""

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='valuations')
    date = models.DateField(_('date'))
    value = models.DecimalField(_('value'), max_digits=14, decimal_places=2)

    class Meta:
        ordering = ['-date', '-id']
        constraints = [
            models.UniqueConstraint(fields=['account', 'date'], name='one_valuation_per_account_and_date'),
        ]

    def __str__(self):
        return f'{self.account} {self.date}: {self.value}'

    def clean(self):
        super().clean()
        if self.account_id and not self.account.is_asset:
            raise ValidationError({'account': _('Valuations only apply to asset accounts.')})


class ImportProfile(TimeStampedModel):
    """Saved column mapping for one bank's file layout, so it need not be redone each time."""

    class DateFormat(models.TextChoices):
        AUTO = 'auto', _('Detect automatically (YYYY-MM-DD, or real date cells)')
        DMY_SLASH = '%d/%m/%Y', 'DD/MM/YYYY'
        DMY_DOT = '%d.%m.%Y', 'DD.MM.YYYY'
        DMY_DASH = '%d-%m-%Y', 'DD-MM-YYYY'
        MDY_SLASH = '%m/%d/%Y', 'MM/DD/YYYY'
        COMPACT = '%Y%m%d', 'YYYYMMDD'

    class DecimalSeparator(models.TextChoices):
        AUTO = 'auto', _('Detect automatically')
        COMMA = ',', _('Comma (1 234,56)')
        POINT = '.', _('Point (1,234.56)')

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='finance_profiles'
    )
    name = models.CharField(_('name'), max_length=80)
    # Columns are stored by their header text, so a profile keeps working when the bank
    # adds or reorders columns. Blank means 'not used'.
    header_row = models.PositiveSmallIntegerField(
        _('header row'), default=1, help_text=_('Row number holding the column names (1 = first row).')
    )
    date_column = models.CharField(max_length=120)
    description_column = models.CharField(max_length=120)
    amount_column = models.CharField(max_length=120, blank=True)
    debit_column = models.CharField(max_length=120, blank=True)
    credit_column = models.CharField(max_length=120, blank=True)
    balance_column = models.CharField(max_length=120, blank=True)
    date_format = models.CharField(max_length=20, choices=DateFormat.choices, default=DateFormat.AUTO)
    decimal_separator = models.CharField(
        max_length=4, choices=DecimalSeparator.choices, default=DecimalSeparator.AUTO
    )
    invert_sign = models.BooleanField(
        _('invert sign'), default=False, help_text=_('Tick if purchases show as positive amounts.')
    )

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['owner', 'name'], name='unique_profile_name_per_owner'),
        ]

    def __str__(self):
        return self.name


class ImportBatch(TimeStampedModel):
    """One confirmed file import. Deleting it removes the transactions it created."""

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='import_batches')
    profile = models.ForeignKey(ImportProfile, null=True, blank=True, on_delete=models.SET_NULL)
    filename = models.CharField(max_length=255)
    rows_in_file = models.PositiveIntegerField(default=0)
    rows_imported = models.PositiveIntegerField(default=0)
    rows_duplicate = models.PositiveIntegerField(default=0)
    rows_error = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'import batches'

    def __str__(self):
        return f'{self.filename} ({self.created_at:%Y-%m-%d %H:%M})'


class Transaction(TimeStampedModel):
    """A single posting on an account. Negative = money out, positive = money in."""

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='transactions')
    date = models.DateField(_('date'), db_index=True)
    description = models.CharField(_('description'), max_length=500, blank=True)
    amount = models.DecimalField(_('amount'), max_digits=14, decimal_places=2)
    # Balance after this posting as reported by the bank. Informational; the account total
    # is always computed from the amounts.
    balance = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    # Identifies the posting across re-imports; see importing.fingerprint(). Manual entries get
    # a random one.
    fingerprint = models.CharField(max_length=64, editable=False)
    # The complete original row, so nothing in the bank's file is lost (e.g. merchant category).
    raw = models.JSONField(default=dict, blank=True, editable=False)
    batch = models.ForeignKey(
        ImportBatch, null=True, blank=True, on_delete=models.CASCADE, related_name='transactions'
    )

    class Meta:
        ordering = ['-date', '-id']
        constraints = [
            models.UniqueConstraint(fields=['account', 'fingerprint'], name='unique_transaction_per_account'),
        ]

    def __str__(self):
        return f'{self.date} {self.description} {self.amount}'

    def save(self, *args, **kwargs):
        if not self.fingerprint:
            import uuid

            self.fingerprint = uuid.uuid4().hex
        super().save(*args, **kwargs)

    @property
    def assigned_amount(self):
        """Sum of the amounts placed in categories (uses prefetched splits when available)."""
        return sum((split.amount for split in self.splits.all()), Decimal('0'))

    @property
    def uncategorized_amount(self):
        """What is left over: the 'not categorized' part. Never stored, always computed."""
        return self.amount - self.assigned_amount


class Category(TimeStampedModel):
    """A label for what money was spent on or received for, e.g. Groceries or Salary."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='finance_categories'
    )
    name = models.CharField(_('name'), max_length=60)
    is_transfer = models.BooleanField(
        _('transfer between my own accounts'),
        default=False,
        help_text=_(
            'E.g. paying the credit card from the bank account. Such money moves are shown '
            'separately and kept out of spending and income figures.'
        ),
    )

    is_savings = models.BooleanField(
        _('savings'),
        default=False,
        help_text=_(
            'Money you put aside, e.g. to a savings account, or a mortgage amortization. It counts as a '
            'transfer, and the monthly overview shows it as saved, with its share of your income. Put '
            'only one side of such a move in it (the payment out), or the two sides cancel each other.'
        ),
    )

    linked_account = models.ForeignKey(
        Account,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='linked_categories',
        verbose_name=_('counts toward account'),
        help_text=_(
            'Money put in this category is also the other side of a movement on that account, e.g. '
            '"Mortgage amortization" linked to the Mortgage account lowers the debt. Only link an '
            'account whose own file does not list the same payments, or they would count twice.'
        ),
    )

    parent = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='children',
        verbose_name=_('parent category'),
        help_text=_(
            'Puts this category under another one, e.g. "Home insurance" under "Housing". '
            'Totals of the parent include its subcategories. Transfers cannot be nested.'
        ),
    )

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'categories'
        constraints = [
            models.UniqueConstraint(Lower('name'), 'owner', name='unique_category_name_per_owner_ci'),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.linked_account_id:
            if self.linked_account.owner_id != self.owner_id:
                raise ValidationError({'linked_account': _('This account belongs to another user.')})
            if self.linked_account.is_asset:
                raise ValidationError({'linked_account': _("An asset's value comes from its valuations, so it cannot be linked.")})
        is_transfer = self.is_transfer or self.is_savings or bool(self.linked_account_id)
        if self.parent_id:
            parent = self.parent
            if parent.owner_id != self.owner_id:
                raise ValidationError({'parent': _('This category belongs to another user.')})
            if is_transfer:
                raise ValidationError({'parent': _('A transfer category must be top-level.')})
            if parent.is_transfer or parent.is_savings or parent.linked_account_id:
                raise ValidationError({'parent': _('A transfer category cannot have subcategories.')})
            # Walk up from the parent: meeting this category again would make a loop.
            ancestor = parent
            while ancestor is not None:
                if self.pk and ancestor.pk == self.pk:
                    raise ValidationError({'parent': _('A category cannot be placed under itself or one of its own subcategories.')})
                ancestor = ancestor.parent
        if is_transfer and self.pk and self.children.exists():
            raise ValidationError(_('A category with subcategories cannot be a transfer.'))

    def save(self, *args, **kwargs):
        if self.linked_account_id or self.is_savings:
            self.is_transfer = True  # moving money to one of your own accounts is a transfer by definition
        super().save(*args, **kwargs)


class TransactionSplit(TimeStampedModel):
    """Part of a transaction (or all of it) that belongs to one category.

    The amount carries the same sign as the transaction. The splits of a transaction may add up
    to less than the transaction; the rest counts as 'not categorized'.
    """

    transaction = models.ForeignKey(Transaction, on_delete=models.CASCADE, related_name='splits')
    # PROTECT: deleting a category that is in use must be a deliberate step, not silent data loss.
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name='splits')
    amount = models.DecimalField(_('amount'), max_digits=14, decimal_places=2)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(fields=['transaction', 'category'], name='unique_split_category_per_transaction'),
            models.CheckConstraint(condition=~Q(amount=0), name='split_amount_not_zero'),
        ]

    def __str__(self):
        return f'{self.category}: {self.amount}'

    def clean(self):
        super().clean()
        if self.amount is None or self.transaction_id is None or self.category_id is None:
            return
        transaction = self.transaction
        if self.category.owner_id != transaction.account.owner_id:
            raise ValidationError({'category': _('This category belongs to another user.')})
        if self.amount == 0:
            raise ValidationError({'amount': _('An amount of zero is not allowed.')})
        if (self.amount > 0) != (transaction.amount > 0):
            raise ValidationError({'amount': _('Must have the same sign as the transaction.')})
        others = transaction.splits.exclude(pk=self.pk).aggregate(total=Sum('amount'))['total'] or Decimal('0')
        if abs(others + self.amount) > abs(transaction.amount):
            raise ValidationError({'amount': _('The splits together would exceed the transaction amount.')})
