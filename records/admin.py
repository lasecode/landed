from django.contrib import admin

from .models import Expense, Product, Sale, StockMove


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "price", "stock", "low_stock_at", "active")
    list_filter = ("active",)
    search_fields = ("name", "business__name")


@admin.register(Sale)
class SaleAdmin(admin.ModelAdmin):
    list_display = ("created_at", "business", "label", "amount", "channel", "customer", "source", "voided")
    list_filter = ("channel", "source", "voided")
    search_fields = ("description", "business__name", "customer__name")


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ("created_at", "business", "amount", "category", "note", "source", "voided")
    list_filter = ("category", "source", "voided")


admin.site.register(StockMove)
