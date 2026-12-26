from django.contrib import admin

from .models import Action, Turn


@admin.register(Action)
class ActionAdmin(admin.ModelAdmin):
    list_display = ("created_at", "business", "user", "tool", "summary", "status")
    list_filter = ("status", "tool")
    search_fields = ("summary", "business__name")


@admin.register(Turn)
class TurnAdmin(admin.ModelAdmin):
    list_display = ("created_at", "business", "user", "role", "text")
    list_filter = ("role",)
