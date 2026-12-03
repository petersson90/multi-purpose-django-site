import time
import uuid
from collections import defaultdict
from urllib.parse import urlencode
from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, DecimalField, Exists, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Abs, Coalesce
from django.forms import formset_factory
from django.http import Http404, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from . import balances, categorizing, importing, recurring, reports
from .forms import (
    AccountForm,
    BaseSplitFormSet,
    BulkCategorizeForm,
    CategoryForm,
    MappingForm,
    OverviewFilterForm,
    PeriodForm,
    RecurringApplyForm,
    SplitForm,
    TransactionFilterForm,
    TransactionForm,
    UploadForm,
    ValuationForm,
)
from .models import Account, Category, ImportProfile, Transaction, TransactionSplit
from .tree import Tree

MONEY = DecimalField(max_digits=16, decimal_places=2)
SESSION_KEY = 'finance_uploads'
UPLOAD_MAX_AGE_SECONDS = 24 * 3600


@login_required
def dashboard(request):
    accounts = list(balances.accounts_with_balances(request.user))
    return render(
        request,
        'finance/dashboard.html',
        {'accounts': accounts, 'net_worth': balances.net_worth_by_currency(accounts)},
    )


@login_required
def account_detail(request, pk):
    """An asset's valuations, or the statement (own plus linked movements) of any other account."""
    account = get_object_or_404(balances.accounts_with_balances(request.user), pk=pk)
    context = {'account': account}
    if account.is_asset:
        form = ValuationForm(account, request.POST or None)
        if request.method == 'POST' and form.is_valid():
            form.save()
            messages.success(request, 'Valuation saved.')
            return redirect('finance:account_detail', pk=pk)
        context.update(form=form, valuations=account.valuations.all())
    else:
        rows = balances.statement(account)
        context['page'] = Paginator(rows, 100).get_page(request.GET.get('page'))
        context['linked_categories'] = account.linked_categories.all()
    return render(request, 'finance/account_detail.html', context)


@login_required
@require_POST
def valuation_delete(request, pk, valuation_pk):
    account = get_object_or_404(Account, pk=pk, owner=request.user)
    get_object_or_404(account.valuations, pk=valuation_pk).delete()
    messages.success(request, 'Valuation deleted.')
    return redirect('finance:account_detail', pk=pk)


@login_required
def account_create(request):
    form = AccountForm(request.user, request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.instance.owner = request.user
        form.save()
        messages.success(request, f'Added {form.instance.name}.')
        return redirect('finance:dashboard')
    return render(request, 'finance/account_form.html', {'form': form})


RECURRING_LIMIT = 60


def _filtered_transactions(user, params):
    """The user's transactions narrowed by the filter form's GET parameters."""
    filters = TransactionFilterForm(user, params)
    queryset = Transaction.objects.filter(account__owner=user).select_related('account')
    if filters.is_valid():
        data = filters.cleaned_data
        if data['account']:
            queryset = queryset.filter(account=data['account'])
        if data['q']:
            queryset = queryset.filter(description__icontains=data['q'])
        if data['date_from']:
            queryset = queryset.filter(date__gte=data['date_from'])
        if data['date_to']:
            queryset = queryset.filter(date__lte=data['date_to'])
        if data['category'] == TransactionFilterForm.NOT_CATEGORIZED:
            queryset = categorizing.with_uncategorized_gap(queryset).filter(gap__gte=categorizing.HALF_CENT)
        elif data['category']:
            # The category and everything below it. Exists() rather than a join, so a transaction
            # split between two subcategories of the same parent is listed once.
            ids = Tree.for_owner(user).subtree_ids(int(data['category']))
            queryset = queryset.filter(
                Exists(TransactionSplit.objects.filter(transaction=OuterRef('pk'), category_id__in=ids))
            )
    return filters, queryset


def _safe_next(request, url):
    if url and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}):
        return url
    return None


@login_required
def transaction_list(request):
    filters, queryset = _filtered_transactions(request.user, request.GET)
    total = queryset.aggregate(total=Coalesce(Sum('amount'), Value(Decimal('0')), output_field=MONEY))['total']
    page = Paginator(queryset.prefetch_related('splits__category'), 50).get_page(request.GET.get('page'))
    query = request.GET.copy()
    query.pop('page', None)
    return render(
        request,
        'finance/transaction_list.html',
        {
            'filters': filters,
            'page': page,
            'total': total,
            'querystring': query.urlencode(),
            'category_options': Tree.for_owner(request.user).options(),
        },
    )


@login_required
def transaction_create(request):
    form = TransactionForm(request.user, request.POST or None)
    if request.method == 'POST' and form.is_valid():
        transaction = form.save()
        messages.success(request, 'Transaction added.')
        return redirect(f'{reverse('finance:transactions')}?account={transaction.account_id}')
    return render(request, 'finance/transaction_form.html', {'form': form})


@login_required
def transaction_detail(request, pk):
    """Look at one transaction and divide it between categories."""
    transaction = get_object_or_404(
        Transaction.objects.select_related('account').prefetch_related('splits__category'),
        pk=pk,
        account__owner=request.user,
    )
    next_url = _safe_next(request, request.POST.get('next') or request.GET.get('next'))
    initial = [{'category': s.category_id, 'amount': f'{abs(s.amount):.2f}'} for s in transaction.splits.all()]
    SplitFormSet = formset_factory(SplitForm, formset=BaseSplitFormSet, extra=max(2, 4 - len(initial)))
    options = {'form_kwargs': {'tree': Tree.for_owner(request.user)}, 'transaction': transaction}
    if request.method == 'POST':
        formset = SplitFormSet(request.POST, **options)
        if formset.is_valid():
            categorizing.set_splits(transaction, formset.plan)
            messages.success(request, 'Categories saved.')
            return redirect(next_url or reverse('finance:transactions'))
    else:
        formset = SplitFormSet(initial=initial, **options)
    return render(
        request,
        'finance/transaction_detail.html',
        {
            'transaction': transaction,
            'formset': formset,
            'next': next_url or '',
            'has_categories': Category.objects.filter(owner=request.user).exists(),
            'raw': sorted(transaction.raw.items()),
        },
    )


@login_required
@require_POST
def transactions_categorize(request):
    """Bulk action from the transaction list: whole amount of many transactions into one category."""
    next_url = _safe_next(request, request.POST.get('next')) or reverse('finance:transactions')
    form = BulkCategorizeForm(request.user, request.POST)
    if not form.is_valid():
        problems = [str(e) for errors in form.errors.values() for e in errors if e != 'This field is required.']
        messages.error(request, ' '.join(problems) or 'Choose a category to apply.')
        return redirect(next_url)
    data = form.cleaned_data
    if data['scope'] == BulkCategorizeForm.FILTER:
        filters, queryset = _filtered_transactions(request.user, QueryDict(data['filter_qs']))
        if not filters.is_valid():
            messages.error(request, 'The filter could not be read, so nothing was changed.')
            return redirect(next_url)
    else:
        ids = [int(i) for i in request.POST.getlist('ids') if i.isdigit()]
        if not ids:
            messages.error(request, 'Tick at least one transaction first.')
            return redirect(next_url)
        queryset = Transaction.objects.filter(account__owner=request.user, pk__in=ids)
    if data['amount'] is not None:
        changed, skipped, too_small = categorizing.assign_fixed_amount(
            queryset, data['category'], data['amount'], data['rest_category'], overwrite=data['overwrite']
        )
        message = f'Put {data['amount']:.2f} of {changed} transaction{'s' if changed != 1 else ''} in {data['category'].name}'
        message += f' and the rest in {data['rest_category'].name}.' if data['rest_category'] else '; the rest is not categorized.'
        if too_small:
            message += f' {too_small} had less than {data['amount']:.2f} left to categorize and {'was' if too_small == 1 else 'were'} left unchanged.'
    else:
        changed, skipped = categorizing.assign_category(queryset, data['category'], overwrite=data['overwrite'])
        message = f'Put {changed} transaction{'s' if changed != 1 else ''} in {data['category'].name}.'
    if skipped:
        message += f' Left {skipped} unchanged (nothing left to categorize, or an amount of 0). Tick “also replace existing categories” to redo those.'
    messages.success(request, message)
    return redirect(next_url)


@login_required
def recurring_groups(request):
    """Uncategorized transactions grouped by payee, so one choice sorts a whole group."""
    filters = OverviewFilterForm(request.user, request.GET)
    account = filters.cleaned_data['account'] if filters.is_valid() else None
    try:
        min_count = max(1, min(int(request.GET.get('min', 2)), 50))
    except ValueError:
        min_count = 2
    include = request.GET.get('all') == '1'
    match = request.GET.get('match')
    if match not in dict(recurring.MATCH_CHOICES):
        match = recurring.PAYEE
    groups = recurring.find_groups(request.user, account, min_count, include, match)
    shown = groups[:RECURRING_LIMIT]
    total_left = recurring.uncategorized(request.user, account, include).count()
    return render(
        request,
        'finance/recurring.html',
        {
            'filters': filters,
            'account': account,
            'min_count': min_count,
            'include': include,
            'match': match,
            'match_choices': recurring.MATCH_CHOICES,
            'groups': shown,
            'hidden_groups': len(groups) - len(shown),
            'covered': sum(g.count for g in groups),
            'total_left': total_left,
            'category_options': Tree.for_owner(request.user).options(),
        },
    )


@login_required
@require_POST
def recurring_apply(request):
    """Put every uncategorized transaction of one group in a category (or a fixed part of each)."""
    next_url = _safe_next(request, request.POST.get('next')) or reverse('finance:recurring')
    form = RecurringApplyForm(request.user, request.POST)
    if not form.is_valid():
        problems = [str(e) for errors in form.errors.values() for e in errors if e != 'This field is required.']
        messages.error(request, ' '.join(problems) or 'Choose a category for that group.')
        return redirect(next_url)
    data = form.cleaned_data
    overwrite = data['overwrite']
    ids = recurring.group_ids(
        request.user, data['key'], data['direction'], data['account'], overwrite, data['match'] or recurring.PAYEE
    )
    queryset = Transaction.objects.filter(account__owner=request.user, pk__in=ids)
    if data['amount'] is not None:
        changed, _skipped, too_small = categorizing.assign_fixed_amount(
            queryset, data['category'], data['amount'], data['rest_category'], overwrite=overwrite
        )
        message = f'Put {data['amount']:.2f} of {changed} transaction{'s' if changed != 1 else ''} in {data['category'].name}.'
        if too_small:
            message += f' {too_small} had less than that left to categorize and {'was' if too_small == 1 else 'were'} left unchanged.'
    else:
        changed, _skipped = categorizing.assign_category(queryset, data['category'], overwrite=overwrite)
        message = f'Put {changed} transaction{'s' if changed != 1 else ''} in {data['category'].name}.'
    messages.success(request, message)
    return redirect(next_url)


# --- Categories ---------------------------------------------------------------------------


@login_required
def category_overview(request):
    """The category tree with what was put in each (subcategories rolled up into their parent),
    plus the amount that is not categorized yet."""
    filters = OverviewFilterForm(request.user, request.GET)
    transactions = Transaction.objects.filter(account__owner=request.user)
    if filters.is_valid():
        data = filters.cleaned_data
        if data['account']:
            transactions = transactions.filter(account=data['account'])
        if data['date_from']:
            transactions = transactions.filter(date__gte=data['date_from'])
        if data['date_to']:
            transactions = transactions.filter(date__lte=data['date_to'])
    splits = TransactionSplit.objects.filter(transaction__in=transactions)
    zero = Decimal('0')

    tree = Tree.for_owner(request.user)
    direct = {row['category']: row['total'] for row in splits.values('category').annotate(total=Sum('amount'))}
    entries = defaultdict(set)  # category -> ids of the transactions put in it
    for category_id, transaction_id in splits.values_list('category_id', 'transaction_id'):
        entries[category_id].add(transaction_id)

    def rolled_up(category):
        total, ids = direct.get(category.pk, zero), set(entries[category.pk])
        for child in tree.children[category.pk]:
            child_total, child_ids = rolled_up(child)
            total, ids = total + child_total, ids | child_ids
        return total, ids

    def rows_for(category, depth):
        total, ids = rolled_up(category)
        rows = [{'category': category, 'depth': depth, 'indent': 0.6 + 1.5 * depth, 'count': len(ids), 'total': total}]
        for child in tree.children[category.pk]:
            rows += rows_for(child, depth + 1)
        mine = direct.get(category.pk, zero)
        if tree.children[category.pk] and entries[category.pk]:
            # Money put straight into the parent, so the indented rows visibly add up to its total.
            rows.append(
                {
                    'category': category, 'depth': depth + 1, 'indent': 0.6 + 1.5 * (depth + 1),
                    'count': len(entries[category.pk]), 'total': mine, 'direct': True,
                }
            )
        return rows

    spending = [row for root in tree.roots() if not root.is_transfer for row in rows_for(root, 0)]
    transfers = [row for root in tree.roots() if root.is_transfer for row in rows_for(root, 0)]
    everything = transactions.aggregate(total=Coalesce(Sum('amount'), Value(zero), output_field=MONEY), n=Count('id'))
    assigned = splits.aggregate(total=Coalesce(Sum('amount'), Value(zero), output_field=MONEY))['total']
    uncategorized_count = categorizing.with_uncategorized_gap(transactions).filter(gap__gte=categorizing.HALF_CENT).count()
    query = {k: v for k, v in request.GET.items() if v and k in {'account', 'date_from', 'date_to'}}

    return render(
        request,
        'finance/category_overview.html',
        {
            'filters': filters,
            'rows': spending,
            'transfer_rows': transfers,
            'uncategorized': {'count': uncategorized_count, 'total': everything['total'] - assigned},
            'everything': everything,
            'has_categories': bool(tree.by_id),
            'querystring': urlencode(query),
        },
    )


@login_required
def monthly_averages(request):
    """Per category and month, with the average per month over the whole chosen period."""
    form = PeriodForm(request.user, request.GET)
    form.is_valid()  # a bad value is simply left out below, and the form shows why
    chosen = form.cleaned_data if not form.errors else {}
    account = chosen.get('account')
    available = reports.data_range(request.user, account)
    context = {'form': form, 'report': None, 'available': available}
    if available:
        first = chosen.get('month_from') or reports.month_start(available[0])
        last = chosen.get('month_to') or reports.month_start(available[1])
        if form.errors:
            pass  # the template shows the form's errors instead of a report
        elif len(reports.month_list(first, last)) > reports.MAX_MONTHS:
            form.add_error(None, f'Please choose at most {reports.MAX_MONTHS} months.')
        else:
            report = reports.monthly_report(request.user, first, last, account)
            context.update(
                report=report,
                first=first,
                last=last,
                # Averages are only as good as their months: say so when an end of the period
                # is cut off, so the person can leave that month out.
                partial_first=reports.month_start(available[0]) == first and available[0] > first,
                partial_last=reports.month_start(available[1]) == last and available[1] < reports.month_end(last),
            )
            # Show the months actually used, also when they were left empty and defaulted.
            shown = request.GET.copy()
            shown['month_from'], shown['month_to'] = first.strftime('%Y-%m'), last.strftime('%Y-%m')
            context['form'] = PeriodForm(request.user, shown)
    return render(request, 'finance/monthly_averages.html', context)


@login_required
def category_create(request):
    form = CategoryForm(request.user, request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.instance.owner = request.user
        form.save()
        messages.success(request, f'Added {form.instance.name}.')
        return redirect('finance:categories')
    return render(request, 'finance/category_form.html', {'form': form, 'category': None})


@login_required
def category_edit(request, pk):
    category = get_object_or_404(Category, pk=pk, owner=request.user)
    form = CategoryForm(request.user, request.POST or None, instance=category)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Category saved.')
        return redirect('finance:categories')
    return render(request, 'finance/category_form.html', {'form': form, 'category': category})


@login_required
@require_POST
def category_delete(request, pk):
    category = get_object_or_404(Category, pk=pk, owner=request.user)
    if category.children.exists():
        messages.error(
            request,
            f'“{category.name}” has subcategories. Move or delete those first, then delete it.',
        )
        return redirect('finance:category_edit', pk=pk)
    in_use = category.splits.count()
    if in_use:
        messages.error(
            request,
            f'“{category.name}” is used by {in_use} transaction{'s' if in_use != 1 else ''}. '
            'Move those to another category first, then delete it.',
        )
        return redirect('finance:category_edit', pk=pk)
    category.delete()
    messages.success(request, f'Deleted {category.name}.')
    return redirect('finance:categories')


# --- Import flow: upload -> map columns / preview -> confirm ---------------------------------
# The uploaded file waits in FINANCE_UPLOAD_DIR under a random token that is remembered in the
# session, so only the person who uploaded it can continue the import.


def _upload_path(token, suffix):
    return settings.FINANCE_UPLOAD_DIR / f'{token}{suffix}'


def _discard_upload(request, token):
    pending = request.session.get(SESSION_KEY, {}).pop(token, None)
    request.session.modified = True
    if pending:
        _upload_path(token, pending['suffix']).unlink(missing_ok=True)


def _remove_stale_uploads():
    folder = settings.FINANCE_UPLOAD_DIR
    if not folder.exists():
        return
    cutoff = time.time() - UPLOAD_MAX_AGE_SECONDS
    for path in folder.iterdir():
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)


def _store_upload(request, upload, account, profile):
    _remove_stale_uploads()
    settings.FINANCE_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    suffix = '.' + upload.name.rsplit('.', 1)[-1].lower()
    with open(_upload_path(token, suffix), 'wb') as handle:
        for chunk in upload.chunks():
            handle.write(chunk)
    request.session.setdefault(SESSION_KEY, {})[token] = {
        'suffix': suffix,
        'filename': upload.name,
        'account_id': account.pk,
        'profile_id': profile.pk if profile else None,
    }
    request.session.modified = True
    return token


@login_required
def import_upload(request):
    form = UploadForm(request.user, request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        token = _store_upload(request, form.cleaned_data['file'], form.cleaned_data['account'], form.cleaned_data['profile'])
        try:  # fail now, on the upload page, if the file cannot be read at all
            importing.read_rows(_upload_path(token, request.session[SESSION_KEY][token]['suffix']))
        except importing.ImportFileError as exc:
            _discard_upload(request, token)
            form.add_error('file', str(exc))
        else:
            return redirect('finance:import_map', token=token)
    has_accounts = Account.objects.filter(owner=request.user).exists()
    return render(request, 'finance/import_upload.html', {'form': form, 'has_accounts': has_accounts})


@login_required
@require_POST
def import_cancel(request, token):
    _discard_upload(request, token)
    messages.info(request, 'Import cancelled.')
    return redirect('finance:dashboard')


def _display(cell):
    if isinstance(cell, datetime):
        return cell.strftime('%Y-%m-%d') if cell.time() == datetime.min.time() else cell.strftime('%Y-%m-%d %H:%M')
    if isinstance(cell, date):
        return cell.isoformat()
    return '' if cell is None else str(cell)


@login_required
def import_map(request, token):
    pending = request.session.get(SESSION_KEY, {}).get(token)
    if not pending:
        raise Http404('This import has expired. Upload the file again.')
    path = _upload_path(token, pending['suffix'])
    if not path.exists():
        _discard_upload(request, token)
        raise Http404('This import has expired. Upload the file again.')
    account = get_object_or_404(Account, pk=pending['account_id'], owner=request.user)
    profile = ImportProfile.objects.filter(pk=pending['profile_id'], owner=request.user).first()

    try:
        rows = importing.read_rows(path)
        action = request.POST.get('action', '')
        try:
            header_row = int(request.POST['header_row']) if request.method == 'POST' else None
        except (KeyError, ValueError):
            header_row = None
        if header_row is None:
            header_row = profile.header_row if profile else importing.guess_header_row(rows)
        table = importing.extract_table(rows, header_row)
    except importing.ImportFileError as exc:
        _discard_upload(request, token)
        messages.error(request, str(exc))
        return redirect('finance:import')

    context = {
        'account': account,
        'profile': profile,
        'token': token,
        'filename': pending['filename'],
        'sample': [[_display(c) for c in row] for _, row in table.rows[:5]],
        'headers': table.headers,
    }

    if request.method == 'POST' and action in {'preview', 'import'}:
        form = MappingForm(table.headers, request.POST)
        if form.is_valid():
            data = form.cleaned_data
            mapping = importing.Mapping(**{k: data[k] for k in importing.Mapping.__dataclass_fields__})
            parsed = importing.classify(account, importing.parse_rows(table, mapping))
            summary = importing.summarise(parsed)
            if action == 'import':
                return _finish_import(request, token, pending, account, profile, parsed, summary, data)
            context.update(
                form=form,
                summary=summary,
                preview=parsed[:12],
                errors=[r for r in parsed if r.status == 'error'][:10],
            )
            return render(request, 'finance/import_map.html', context)
    elif request.method == 'POST':  # 'reload columns' after changing the header row
        initial = {k: v for k, v in request.POST.items() if k in {'date_format', 'decimal_separator', 'save_profile_as'}}
        initial.update(header_row=header_row, invert_sign=bool(request.POST.get('invert_sign')))
        initial.update(importing.guess_mapping(table.headers))
        form = MappingForm(table.headers, initial=initial)
    else:
        initial = {'header_row': header_row, **importing.guess_mapping(table.headers)}
        if profile:
            saved = importing.Mapping.from_profile(profile)
            missing = [c for c in saved.used_columns() if c not in table.headers]
            if missing:
                messages.warning(
                    request,
                    f'The saved setup “{profile.name}” expects columns this file does not have '
                    f'({', '.join(missing)}). Check the mapping below.',
                )
            else:
                initial.update({name: getattr(saved, name) for name in importing.Mapping.__dataclass_fields__})
                initial['save_profile_as'] = profile.name
        form = MappingForm(table.headers, initial=initial)
    context['form'] = form
    return render(request, 'finance/import_map.html', context)


def _finish_import(request, token, pending, account, profile, parsed, summary, data):
    saved_profile = profile
    name = data['save_profile_as'].strip()
    if name:
        fields = {k: data[k] for k in importing.Mapping.__dataclass_fields__}
        saved_profile, _ = ImportProfile.objects.update_or_create(
            owner=request.user, name=name, defaults={**fields, 'header_row': data['header_row']}
        )
    if summary['new']:
        importing.run_import(account, parsed, pending['filename'], saved_profile)
        message = f'Imported {summary['new']} new transactions into {account.name}.'
        if summary['duplicate']:
            message += f' Skipped {summary['duplicate']} already imported.'
        if summary['error']:
            message += f' {summary['error']} rows could not be read and were left out.'
        messages.success(request, message)
    else:
        messages.info(request, f'Nothing new to import: all {summary['duplicate']} readable rows were already in {account.name}.')
    _discard_upload(request, token)
    return redirect(f'{reverse('finance:transactions')}?account={account.pk}')
