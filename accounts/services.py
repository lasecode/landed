from __future__ import annotations

from .models import User, normalize_phone


class StaffError(ValueError):
    pass


def add_staff(business, name: str, phone: str) -> User:
    """A staff login with no password: they use Landed from their own WhatsApp (and 'web' for a login link)."""
    phone = normalize_phone(phone)
    if len(phone) < 12:
        raise StaffError("That doesn't look like a phone number.")
    name = " ".join((name or "").split()).title()[:120]
    if len(name) < 2:
        raise StaffError("Give the staff member's name.")
    u = User.objects.filter(phone=phone).first()
    if u:
        if u.business_id != business.id or u.is_active:
            raise StaffError("That number already has a Landed login.")
        u.name, u.role, u.is_active = name, User.Role.STAFF, True
        u.save(update_fields=["name", "role", "is_active"])
        return u
    return User.objects.create_user(phone, None, name=name, business=business, role=User.Role.STAFF)


def remove_staff(business, user: User) -> None:
    if user.business_id != business.id or user.is_owner:
        raise StaffError("You can only remove staff logins.")
    user.is_active = False
    user.save(update_fields=["is_active"])
