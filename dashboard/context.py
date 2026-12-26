from django.conf import settings

from payments.models import Payment
from payments.providers import is_test_mode


def app_context(request):
    ctx = {"test_mode": is_test_mode(), "app_name": "Landed", "LANDING_URL": settings.LANDING_URL,
           "LANDED_FEE_PERCENT": f"{settings.LANDED_FEE_PERCENT:g}"}
    if settings.WHATSAPP_PUBLIC_NUMBER:
        from urllib.parse import quote

        ctx["wa_signup_url"] = f"https://wa.me/{settings.WHATSAPP_PUBLIC_NUMBER}?text={quote('Hi Landed, I want to join')}"
    user = getattr(request, "user", None)
    if user and user.is_authenticated and user.business_id:
        ctx["business"] = user.business
        ctx["nav_unmatched"] = Payment.objects.filter(business_id=user.business_id, status=Payment.Status.UNMATCHED).count()
        from assistant.models import Action

        ctx["nav_ai_pending"] = Action.objects.filter(business_id=user.business_id, status=Action.Status.PENDING).count()
    return ctx
