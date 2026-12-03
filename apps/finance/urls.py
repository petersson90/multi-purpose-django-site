from django.urls import path

from . import views

app_name = 'finance'

urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    path('accounts/new/', views.account_create, name='account_create'),
    path('accounts/<int:pk>/', views.account_detail, name='account_detail'),
    path('accounts/<int:pk>/valuations/<int:valuation_pk>/delete/', views.valuation_delete, name='valuation_delete'),
    path('transactions/', views.transaction_list, name='transactions'),
    path('transactions/new/', views.transaction_create, name='transaction_create'),
    path('transactions/categorize/', views.transactions_categorize, name='categorize'),
    path('transactions/<int:pk>/', views.transaction_detail, name='transaction_detail'),
    path('categories/', views.category_overview, name='categories'),
    path('recurring/', views.recurring_groups, name='recurring'),
    path('recurring/apply/', views.recurring_apply, name='recurring_apply'),
    path('monthly/', views.monthly_averages, name='monthly'),
    path('categories/new/', views.category_create, name='category_create'),
    path('categories/<int:pk>/edit/', views.category_edit, name='category_edit'),
    path('categories/<int:pk>/delete/', views.category_delete, name='category_delete'),
    path('import/', views.import_upload, name='import'),
    path('import/<str:token>/', views.import_map, name='import_map'),
    path('import/<str:token>/cancel/', views.import_cancel, name='import_cancel'),
]
