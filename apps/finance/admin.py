from django.contrib import admin

from .models import Account, Category, ImportBatch, ImportProfile, Transaction, TransactionSplit, Valuation


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ('name', 'kind', 'currency', 'owner')
    list_filter = ('kind', 'owner')


@admin.register(Valuation)
class ValuationAdmin(admin.ModelAdmin):
    list_display = ('account', 'date', 'value')
    list_filter = ('account',)


@admin.register(ImportProfile)
class ImportProfileAdmin(admin.ModelAdmin):
    list_display = ('name', 'owner', 'date_column', 'description_column', 'amount_column')


@admin.register(ImportBatch)
class ImportBatchAdmin(admin.ModelAdmin):
    # Deleting a batch also deletes the transactions it imported (an 'undo import').
    list_display = ('filename', 'account', 'created_at', 'rows_imported', 'rows_duplicate', 'rows_error')
    list_filter = ('account',)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'parent', 'owner', 'is_transfer', 'is_savings', 'linked_account')
    list_filter = ('is_transfer', 'is_savings', 'owner')
    search_fields = ('name',)


class TransactionSplitInline(admin.TabularInline):
    model = TransactionSplit
    extra = 0


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    inlines = [TransactionSplitInline]
    list_display = ('date', 'description', 'amount', 'account', 'batch')
    list_filter = ('account',)
    search_fields = ('description',)
    date_hierarchy = 'date'
    readonly_fields = ('fingerprint', 'raw')
