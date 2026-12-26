from django.conf import settings
from django.db import models
from django.utils import timezone


class Turn(models.Model):
    """One message in a seller's chat with the AI, kept so it remembers the conversation."""

    class Role(models.TextChoices):
        USER = "user", "Seller"
        ASSISTANT = "assistant", "Landed AI"

    business = models.ForeignKey("accounts.Business", on_delete=models.CASCADE, related_name="ai_turns")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    role = models.CharField(max_length=10, choices=Role.choices)
    text = models.TextField()
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["created_at"]


class Action(models.Model):
    """Every tool the AI used: the activity log, the approvals inbox, and undo."""

    class Status(models.TextChoices):
        DONE = "done", "Done"
        PENDING = "pending", "Waiting for approval"
        APPROVED = "approved", "Approved and done"
        DECLINED = "declined", "Declined"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired"

    business = models.ForeignKey("accounts.Business", on_delete=models.CASCADE, related_name="ai_actions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    tool = models.CharField(max_length=40)
    args = models.JSONField(default=dict)
    result = models.TextField(blank=True)
    summary = models.CharField(max_length=300, blank=True, help_text="What it did or wants to do, in plain words")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DONE, db_index=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
