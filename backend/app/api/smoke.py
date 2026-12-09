"""
backend/app/api/smoke.py

Production smoke test support.

DELETE /smoke/account
    Deletes the dedicated smoke-test account so the same email address can
    be registered again on the next run.  Guarded by the X-Smoke-Secret
    header (settings.smoke_test_secret).

Safety: the account to delete is named ONLY by settings.smoke_test_email —
the request carries no email or user id — so even a leaked secret can
delete nothing but the smoke-test account.  Admin accounts and accounts
with a Stripe customer are refused as a guard against misconfiguration.
The endpoint answers 404 when the secret or email is not configured.
"""

from __future__ import annotations

import hmac
import logging
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import func, select

from backend.app.constants import ROLE_USER
from backend.app.db.models.user import User
from backend.app.dependencies import DbDep, SettingsDep

logger = logging.getLogger(__name__)

router = APIRouter()


class SmokeAccountDeleteResponse(BaseModel):
    deleted: bool


def _delete_supabase_only(email: str) -> bool:
    from backend.app.clients.supabase_client import (
        make_supabase_client_from_settings,
    )

    try:
        supabase = make_supabase_client_from_settings()
        supabase_id = supabase.find_user_id_by_email(email)
        if supabase_id is None:
            return False
        supabase.delete_user(supabase_id)
    except Exception as exc:
        logger.error("Smoke account delete: Supabase lookup/delete failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not delete the Supabase auth user",
        )
    logger.warning("Smoke-test Supabase-only account deleted")
    return True


@router.delete("/account", response_model=SmokeAccountDeleteResponse)
def delete_smoke_account(
    db: DbDep,
    settings: SettingsDep,
    x_smoke_secret: Annotated[str | None, Header(alias="X-Smoke-Secret")] = None,
):
    secret = settings.smoke_test_secret
    email = settings.smoke_test_email.strip().lower()
    if not secret or not email:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if not x_smoke_secret or not hmac.compare_digest(
        x_smoke_secret.encode("utf-8"), secret.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-Smoke-Secret header missing or incorrect",
        )

    user = db.execute(
        select(User).where(func.lower(User.email) == email)
    ).scalar_one_or_none()
    if user is None:
        # Registered but never logged in (e.g. email not confirmed yet): the
        # account exists only in Supabase Auth and would block re-registration.
        return SmokeAccountDeleteResponse(deleted=_delete_supabase_only(email))

    if user.role != ROLE_USER or user.stripe_customer_id:
        logger.error(
            "Smoke account delete refused: user=%s is an admin or has a "
            "Stripe customer — check SMOKE_TEST_EMAIL", user.id,
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Configured smoke-test account is not a plain test account",
        )

    # Storage objects + content rows (same logic as the guest purge).
    from backend.app.services.guest_cleanup_service import GuestCleanupService

    GuestCleanupService(db, settings).purge_guest(user)

    if user.supabase_user_id:
        from backend.app.clients.supabase_client import (
            make_supabase_client_from_settings,
        )

        try:
            make_supabase_client_from_settings().delete_user(user.supabase_user_id)
        except Exception as exc:
            logger.error("Smoke account delete: Supabase delete failed: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not delete the Supabase auth user",
            )

    # Remaining rows (billing, usage, legal acceptance) cascade from users.
    db.delete(user)
    db.flush()
    logger.warning("Smoke-test account deleted user=%s", user.id)
    return SmokeAccountDeleteResponse(deleted=True)
