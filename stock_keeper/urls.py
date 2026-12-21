from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.conf.urls.static import static
from django.views.static import serve # WICHTIG: Importieren
from core import views as core_views
from commerce import invoice_payments, webshop_api

urlpatterns = [
    path('', core_views.dashboard_view, name='home'),
    path('admin/', admin.site.urls),
    path('oidc/', include('mozilla_django_oidc.urls')),

    # Apps einbinden
    path('core/', include('core.urls')),
    path('commerce/', include('commerce.urls')), # NEU: Commerce URLs
    path('reconciliation/', include('reconciliation.urls')),

    # --- SupportElle-Webshop-API (token-auth, root-Pfade wie in der SPEC) ---
    path('api/webshop/products', webshop_api.products, name='webshop_products'),
    path('api/webshop/stock', webshop_api.stock, name='webshop_stock'),
    path('api/webshop/sales', webshop_api.sales, name='webshop_sales'),
    path('api/webshop/invoices', webshop_api.invoices, name='webshop_invoices'),

    # --- Zahlungsstatus Rechnungen für den Bankabgleich (token-auth, commerce/invoice_payments.py) ---
    path('api/invoices/<int:sale_id>', invoice_payments.invoice_detail, name='invoice_detail'),
    path('api/invoices/<int:sale_id>/mark-paid', invoice_payments.invoice_mark_paid, name='invoice_mark_paid'),
]

# --- MEDIEN DATEIEN IN PROD ---
# Damit Docker ohne Nginx auch Uploads ausliefert:
urlpatterns += [
    re_path(r'^media/(?P<path>.*)$', serve, {
        'document_root': settings.MEDIA_ROOT,
    }),
]

# Statische Dateien (CSS/JS) werden bereits von Whitenoise behandelt,
# aber lokal brauchen wir das hier weiterhin:
if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)