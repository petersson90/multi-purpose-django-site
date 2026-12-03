from datetime import date
from pathlib import Path

from django import forms
from django.db.models import Case, IntegerField, Value, When
from django.utils.translation import gettext_lazy as _

from . import recurring
from .importing import ALLOWED_EXTENSIONS, MAX_UPLOAD_BYTES
from .categorizing import plan_splits, set_splits
from .models import Account, Category, ImportProfile, Transaction, Valuation
from .parsing import parse_amount
from .tree import Tree


def use_tree_choices(field, tree, exclude_ids=()):
    """Offer the categories in hierarchy order, each labelled with its full path."""
    options = tree.options(exclude_ids)
    ids = [pk for pk, _label in options]
    queryset = Category.objects.filter(pk__in=ids)
    if ids:
        order = Case(*[When(pk=pk, then=Value(i)) for i, pk in enumerate(ids)], output_field=IntegerField())
        queryset = queryset.annotate(tree_position=order).order_by('tree_position')
    field.queryset = queryset
    labels = dict(options)
    field.label_from_instance = lambda category: labels[category.pk]


class AccountForm(forms.ModelForm):
    class Meta:
        model = Account
        fields = ['name', 'kind', 'currency']

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner

    def clean_name(self):
        name = self.cleaned_data['name'].strip()
        if Account.objects.filter(owner=self.owner, name__iexact=name).exists():
            raise forms.ValidationError(_('You already have an account with this name.'))
        return name

    def clean_currency(self):
        return self.cleaned_data['currency'].strip().upper()


class TransactionForm(forms.ModelForm):
    """Manual entry, e.g. the opening balance of an account."""

    OPENING_BALANCE = 'Opening balance'

    # A text field parsed with the shared number rules, so '2 500,00' and '2500.00' both work.
    amount = forms.CharField(
        label=_('Amount'),
        help_text=_('Negative = money out, positive = money in.'),
        widget=forms.TextInput(attrs={'inputmode': 'decimal'}),
    )
    is_opening_balance = forms.BooleanField(
        label=_('This is the opening balance'),
        required=False,
        help_text=_(
            'The balance before your first imported transaction (for a loan, the debt as a negative '
            'amount). It is filed under a transfer category, so it stays out of spending, income and averages.'
        ),
    )

    class Meta:
        model = Transaction
        fields = ['account', 'date', 'description', 'amount']
        widgets = {'date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')}

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        self.fields['account'].queryset = Account.objects.filter(owner=owner).exclude(kind=Account.Kind.ASSET)
        self.fields['date'].initial = date.today

    def clean_amount(self):
        try:
            amount = parse_amount(self.cleaned_data['amount'])
        except ValueError:
            raise forms.ValidationError(_('Enter a number, e.g. 2500.00 or -149,50.')) from None
        if amount is None:
            raise forms.ValidationError(self.fields['amount'].error_messages['required'], code='required')
        return amount

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('is_opening_balance'):
            if cleaned.get('amount') == 0:
                raise forms.ValidationError(_('An opening balance of 0 is not needed.'))
            existing = Category.objects.filter(owner=self.owner, name__iexact=self.OPENING_BALANCE).first()
            if existing and not (existing.is_transfer or existing.linked_account_id):
                raise forms.ValidationError(
                    _('You already have a category called “%(name)s” that is not a transfer. Rename it, or tick its transfer box.')
                    % {'name': existing.name}
                )
        return cleaned

    def save(self, commit=True):
        transaction = super().save(commit)
        if commit and self.cleaned_data.get('is_opening_balance'):
            category = Category.objects.filter(owner=self.owner, name__iexact=self.OPENING_BALANCE).first()
            if category is None:
                category = Category.objects.create(owner=self.owner, name=self.OPENING_BALANCE, is_transfer=True)
            set_splits(transaction, [(category, transaction.amount)])
        return transaction


class TransactionFilterForm(forms.Form):
    account = forms.ModelChoiceField(Account.objects.none(), required=False, empty_label=_('All accounts'))
    category = forms.ChoiceField(label=_('Category'), required=False)
    q = forms.CharField(label=_('Search'), required=False)
    date_from = forms.DateField(label=_('From'), required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    date_to = forms.DateField(label=_('To'), required=False, widget=forms.DateInput(attrs={'type': 'date'}))

    NOT_CATEGORIZED = 'none'

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = Account.objects.filter(owner=owner)
        self.fields['category'].choices = (
            [('', _('Any category')), (self.NOT_CATEGORIZED, _('Not categorized'))]
            + [(str(pk), label) for pk, label in Tree.for_owner(owner).options()]
        )


class ValuationForm(forms.ModelForm):
    """Add a dated value for an asset, e.g. 'Apartment: 3 400 000 on 2026-11-01'."""

    value = forms.CharField(label=_('Value'), widget=forms.TextInput(attrs={'inputmode': 'decimal'}))

    class Meta:
        model = Valuation
        fields = ['date', 'value']
        widgets = {'date': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')}

    def __init__(self, account, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.account = account
        self.fields['date'].initial = date.today

    def clean_value(self):
        try:
            value = parse_amount(self.cleaned_data['value'])
        except ValueError:
            raise forms.ValidationError(_('Enter a number, e.g. 3 400 000.')) from None
        if value is None:
            raise forms.ValidationError(self.fields['value'].error_messages['required'], code='required')
        return value

    def validate_unique(self):
        # 'account' is not a form field, so check the one-valuation-per-day rule by hand.
        date_ = self.cleaned_data.get('date')
        if date_ and Valuation.objects.filter(account=self.instance.account, date=date_).exists():
            self.add_error('date', _('There is already a valuation for this date. Delete it first to replace it.'))


class OverviewFilterForm(forms.Form):
    """Which part of the data the category overview adds up."""

    account = forms.ModelChoiceField(Account.objects.none(), required=False, empty_label=_('All accounts'))
    date_from = forms.DateField(label=_('From'), required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    date_to = forms.DateField(label=_('To'), required=False, widget=forms.DateInput(attrs={'type': 'date'}))

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = Account.objects.filter(owner=owner)


class PeriodForm(forms.Form):
    """Account and whole months for the monthly report. Empty months mean 'all the data'."""

    account = forms.ModelChoiceField(Account.objects.none(), required=False, empty_label=_('All accounts'))
    month_from = forms.DateField(
        label=_('From month'),
        required=False,
        input_formats=['%Y-%m'],
        widget=forms.DateInput(attrs={'type': 'month'}, format='%Y-%m'),
    )
    month_to = forms.DateField(
        label=_('To month'),
        required=False,
        input_formats=['%Y-%m'],
        widget=forms.DateInput(attrs={'type': 'month'}, format='%Y-%m'),
    )

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = Account.objects.filter(owner=owner)

    def clean(self):
        cleaned = super().clean()
        first, last = cleaned.get('month_from'), cleaned.get('month_to')
        if first and last and first > last:
            raise forms.ValidationError(_('“From month” must not be after “To month”.'))
        return cleaned


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ['name', 'parent', 'linked_account', 'is_transfer', 'is_savings']

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        self.instance.owner = owner  # the model's own checks (e.g. the linked account's owner) need it
        tree = Tree.for_owner(owner)
        # A category cannot sit under itself or its own subcategories, and transfers are never parents.
        blocked = {c.pk for c in tree.by_id.values() if c.is_transfer or c.is_savings or c.linked_account_id}
        if self.instance.pk:
            blocked |= tree.subtree_ids(self.instance.pk)
        use_tree_choices(self.fields['parent'], tree, exclude_ids=blocked)
        self.fields['parent'].empty_label = _('— top level —')
        self.fields['linked_account'].queryset = Account.objects.filter(owner=owner).exclude(kind=Account.Kind.ASSET)
        self.fields['linked_account'].empty_label = _('— none —')

    def clean_name(self):
        name = self.cleaned_data['name'].strip()
        clash = Category.objects.filter(owner=self.owner, name__iexact=name).exclude(pk=self.instance.pk)
        if clash.exists():
            raise forms.ValidationError(_('You already have a category with this name.'))
        return name


class SplitForm(forms.Form):
    """One row of the split editor: a category and the part of the transaction that belongs to it."""

    category = forms.ModelChoiceField(Category.objects.none(), required=False, empty_label='—')
    amount = forms.CharField(
        required=False, widget=forms.TextInput(attrs={'inputmode': 'decimal', 'placeholder': 'rest'})
    )

    def __init__(self, *args, tree, **kwargs):
        super().__init__(*args, **kwargs)
        use_tree_choices(self.fields['category'], tree)

    def clean_amount(self):
        try:
            return parse_amount(self.cleaned_data['amount'])
        except ValueError:
            raise forms.ValidationError(_('Enter a number.')) from None


class BaseSplitFormSet(forms.BaseFormSet):
    """All rows together must fit the transaction; the checked result is kept in `plan`."""

    def __init__(self, *args, transaction, **kwargs):
        self.transaction = transaction
        self.plan = []
        super().__init__(*args, **kwargs)

    def clean(self):
        if any(self.errors):
            return
        rows = [(form.cleaned_data.get('category'), form.cleaned_data.get('amount')) for form in self.forms]
        self.plan = plan_splits(self.transaction, rows)  # raises ValidationError


class BulkCategorizeForm(forms.Form):
    SELECTED, FILTER = 'selected', 'filter'

    category = forms.ModelChoiceField(Category.objects.none())
    scope = forms.ChoiceField(choices=[(SELECTED, 'selected'), (FILTER, 'filter')])
    overwrite = forms.BooleanField(required=False)
    filter_qs = forms.CharField(required=False)
    # Optional: put only this amount (positive, e.g. 3000) in the category, not the whole transaction,
    # and the rest in rest_category (or leave it not categorized).
    amount = forms.CharField(required=False)
    rest_category = forms.ModelChoiceField(Category.objects.none(), required=False)

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tree = Tree.for_owner(owner)
        use_tree_choices(self.fields['category'], tree)
        use_tree_choices(self.fields['rest_category'], tree)

    def clean_amount(self):
        value = self.cleaned_data['amount'].strip()
        if not value:
            return None
        try:
            amount = parse_amount(value)
        except ValueError:
            raise forms.ValidationError(_('Enter a number, e.g. 3000 or 3 000,50.')) from None
        if amount is None or amount == 0:
            raise forms.ValidationError(_('The amount must not be zero.'))
        return abs(amount)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('rest_category') and cleaned.get('amount') is None and 'amount' not in self.errors:
            raise forms.ValidationError(_('Enter an amount to use a category for the rest.'))
        if cleaned.get('rest_category') and cleaned.get('rest_category') == cleaned.get('category'):
            raise forms.ValidationError(_('Choose a different category for the rest.'))
        return cleaned


class RecurringApplyForm(BulkCategorizeForm):
    """Categorize one group of recurring transactions: the group's key and direction, plus the
    category (and optionally a fixed amount with a category for the rest) as in the bulk bar."""

    key = forms.CharField(max_length=260)
    match = forms.ChoiceField(choices=recurring.MATCH_CHOICES, required=False)
    direction = forms.ChoiceField(choices=[('out', 'out'), ('in', 'in')])
    account = forms.ModelChoiceField(Account.objects.none(), required=False)

    def __init__(self, owner, *args, **kwargs):
        super().__init__(owner, *args, **kwargs)
        for name in ('scope', 'filter_qs'):
            del self.fields[name]  # "overwrite" stays: it is the page's 'include categorized' switch
        self.fields['account'].queryset = Account.objects.filter(owner=owner)


class UploadForm(forms.Form):
    account = forms.ModelChoiceField(Account.objects.none(), label=_('Import into'))
    profile = forms.ModelChoiceField(
        ImportProfile.objects.none(),
        required=False,
        label=_('Saved column setup'),
        empty_label=_('— none, I will pick the columns —'),
    )
    file = forms.FileField(label=_('File (.csv or .xlsx)'))

    def __init__(self, owner, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = Account.objects.filter(owner=owner).exclude(kind=Account.Kind.ASSET)
        self.fields['profile'].queryset = ImportProfile.objects.filter(owner=owner)

    def clean_file(self):
        upload = self.cleaned_data['file']
        if Path(upload.name).suffix.lower() not in ALLOWED_EXTENSIONS:
            raise forms.ValidationError(_('Upload a .csv or .xlsx file.'))
        if upload.size > MAX_UPLOAD_BYTES:
            raise forms.ValidationError(_('The file is larger than 10 MB.'))
        return upload


class MappingForm(forms.Form):
    """Which column of the uploaded file holds what. Choices are the file's own headers."""

    OPTIONAL = ('amount_column', 'debit_column', 'credit_column', 'balance_column')

    header_row = forms.IntegerField(
        label=_('Header row'), min_value=1, help_text=_('The row number that holds the column names.')
    )
    date_column = forms.ChoiceField(label=_('Date'))
    description_column = forms.ChoiceField(label=_('Description'))
    amount_column = forms.ChoiceField(
        label=_('Amount'), required=False, help_text=_('One column with negative amounts for money out.')
    )
    debit_column = forms.ChoiceField(
        label=_('Money out (debit)'), required=False, help_text=_('Only if the bank uses separate in/out columns.')
    )
    credit_column = forms.ChoiceField(label=_('Money in (credit)'), required=False)
    balance_column = forms.ChoiceField(
        label=_('Balance after posting'),
        required=False,
        help_text=_('Optional. Makes duplicate detection more exact.'),
    )
    date_format = forms.ChoiceField(label=_('Date format'), choices=ImportProfile.DateFormat.choices)
    decimal_separator = forms.ChoiceField(label=_('Decimal separator'), choices=ImportProfile.DecimalSeparator.choices)
    invert_sign = forms.BooleanField(
        label=_('Invert sign'), required=False, help_text=_('Tick if purchases show as positive amounts.')
    )
    save_profile_as = forms.CharField(
        label=_('Save this setup as'),
        required=False,
        max_length=80,
        help_text=_('Optional name, e.g. the bank. Reuse it next time to skip picking columns.'),
    )

    def __init__(self, headers, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [(h, h) for h in headers]
        for name in ('date_column', 'description_column'):
            self.fields[name].choices = choices
        for name in self.OPTIONAL:
            self.fields[name].choices = [('', _('— not used —'))] + choices

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('amount_column') and not (cleaned.get('debit_column') or cleaned.get('credit_column')):
            raise forms.ValidationError(_('Choose an Amount column, or the debit/credit columns.'))
        if cleaned.get('amount_column') and (cleaned.get('debit_column') or cleaned.get('credit_column')):
            raise forms.ValidationError(_('Use either the Amount column or debit/credit columns, not both.'))
        return cleaned
