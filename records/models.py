"""What a business sells, spends and keeps in stock. Money is in kobo, like everywhere in Landed."""
from django.conf import settings
from django.db import models
from django.utils import timezone


class Source(models.TextChoices):
    WHATSAPP = "whatsapp", "WhatsApp menu"
    AI = "ai", "AI assistant"
    WEB = "web", "Web dashboard"


class Product(models.Model):
    business = models.ForeignKey("accounts.Business", on_delete=models.CASCADE, related_name="products")
    name = models.CharField(max_length=120)
    price = models.BigIntegerField(null=True, blank=True, help_text="Selling price per unit, in kobo")
    unit = models.CharField(max_length=30, blank=True, help_text="bag, carton, plate…")
    stock = models.IntegerField(null=True, blank=True, help_text="Units in stock. Empty = not tracked")
    low_stock_at = models.IntegerField(default=0, help_text="Alert when stock falls to this or below")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def tracks_stock(self) -> bool:
        return self.stock is not None

    @property
    def low(self) -> bool:
        return self.tracks_stock and self.stock <= self.low_stock_at


class Sale(models.Model):
    class Channel(models.TextChoices):
        CASH = "cash", "Cash"
        POS = "pos", "POS"
        TRANSFER = "transfer", "Bank transfer (outside Landed)"
        CREDIT = "credit", "On credit (pay later)"

    MONEY_IN = (Channel.CASH, Channel.POS, Channel.TRANSFER)

    business = models.ForeignKey("accounts.Business", on_delete=models.CASCADE, related_name="sales")
    product = models.ForeignKey(Product, null=True, blank=True, on_delete=models.SET_NULL, related_name="sales")
    quantity = models.PositiveIntegerField(default=1)
    description = models.CharField(max_length=200, blank=True)
    amount = models.BigIntegerField(help_text="Total for this sale, in kobo")
    channel = models.CharField(max_length=10, choices=Channel.choices, default=Channel.CASH)
    customer = models.ForeignKey("payments.Customer", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="sales")
    invoice = models.ForeignKey("payments.Invoice", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="sales", help_text="Credit sale's invoice, or the invoice a cash payment paid")
    is_debt_payment = models.BooleanField(default=False, help_text="Money received for an earlier credit sale")
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.WHATSAPP)
    voided = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def label(self) -> str:
        if self.description:
            return self.description
        if self.product:
            return f"{self.quantity} × {self.product.name}" if self.quantity != 1 else self.product.name
        return "Sale"


class Expense(models.Model):
    class Category(models.TextChoices):
        STOCK = "stock", "Stock / goods"
        TRANSPORT = "transport", "Transport and delivery"
        FUEL = "fuel", "Fuel and power"
        RENT = "rent", "Rent"
        STAFF = "staff", "Staff and wages"
        DATA = "data", "Airtime and data"
        PACKAGING = "packaging", "Packaging"
        MARKETING = "marketing", "Adverts and marketing"
        FEES = "fees", "Bank and service fees"
        OTHER = "other", "Other"

    business = models.ForeignKey("accounts.Business", on_delete=models.CASCADE, related_name="expenses")
    amount = models.BigIntegerField()
    category = models.CharField(max_length=12, choices=Category.choices, default=Category.OTHER)
    note = models.CharField(max_length=200, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.WHATSAPP)
    voided = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class StockMove(models.Model):
    class Reason(models.TextChoices):
        SALE = "sale", "Sold"
        RESTOCK = "restock", "New stock"
        ADJUST = "adjust", "Count corrected"
        UNDO = "undo", "Sale undone"

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="moves")
    change = models.IntegerField()
    reason = models.CharField(max_length=10, choices=Reason.choices)
    sale = models.ForeignKey(Sale, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
