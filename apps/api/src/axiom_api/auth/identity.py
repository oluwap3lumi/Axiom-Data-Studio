"""Accounts, administrators and sessions for server mode (ADR-022).

* **Accounts** are keyed by (issuer, subject), never by e-mail. A new subject is a new account
  even if its e-mail matches an existing one: e-mail addresses can be reassigned or set by
  users at some providers, so they do not prove who owns an account. Nothing is linked
  automatically.
* **Administrators** need an active :class:`AdminGrant` bound to their account *and* a
  verified e-mail that is still on ``AXIOM_ADMIN_EMAILS``. Removing an address from the list
  takes effect on the next request. A grant is never created for an address that another
  account already holds a grant for, or that several accounts share.
* **Allowed domains** (``AXIOM_OIDC_ALLOWED_DOMAINS``) are checked at sign-in and again on
  every request, so removing a domain signs its users out.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from axiom_api.persistence import models as m
from axiom_api.persistence.db import utcnow
from axiom_api.settings import Settings


def email_allowed(settings: Settings, email: str | None, verified: bool) -> bool:
    """AXIOM_OIDC_ALLOWED_DOMAINS: a verified address in one of the domains (exact match)."""
    domains = settings.oidc_allowed_domains
    if not domains:
        return True
    return bool(email and verified and email.rsplit("@", 1)[-1] in domains)


def listed_admin_email(settings: Settings, user: m.User) -> str | None:
    if user.email and user.email_verified and user.email in settings.admin_emails:
        return user.email
    return None


def active_grant(session: Session, user_id: str) -> m.AdminGrant | None:
    grant = session.get(m.AdminGrant, user_id)
    return grant if grant is not None and grant.revoked_at is None else None


def is_admin(settings: Settings, user: m.User, grant: m.AdminGrant | None) -> bool:
    email = listed_admin_email(settings, user)
    return bool(email and grant is not None and grant.revoked_at is None and grant.email == email)


@dataclass(frozen=True)
class GrantDecision:
    """What happened to a would-be administrator: granted, already, refused (with a reason)."""

    outcome: str  # "granted" | "already" | "refused" | "not_listed"
    reason: str | None = None


def grant_admin(session: Session, settings: Settings, user: m.User, *, by: str) -> GrantDecision:
    """Grant administrator rights to ``user`` if the policy allows it. Caller commits."""
    email = listed_admin_email(settings, user)
    if email is None:
        return GrantDecision("not_listed")
    grant = session.get(m.AdminGrant, user.id)
    if grant is not None and grant.revoked_at is None and grant.email == email:
        return GrantDecision("already")
    if by == "sign_in" and grant is not None and grant.revoked_at is not None:
        return GrantDecision("refused", "revoked")  # a revoked grant is restored only by CLI
    held = session.scalar(
        select(m.AdminGrant).where(
            m.AdminGrant.email == email,
            m.AdminGrant.revoked_at.is_(None),
            m.AdminGrant.user_id != user.id,
        )
    )
    if held is not None:
        return GrantDecision("refused", "address_held_by_another_account")
    sharing = session.scalar(
        select(func.count())
        .select_from(m.User)
        .where(m.User.email == email, m.User.email_verified.is_(True), m.User.id != user.id)
    )
    if by == "sign_in" and sharing:
        return GrantDecision("refused", "address_shared_by_accounts")
    if user.disabled_at is not None:
        return GrantDecision("refused", "disabled")
    if grant is None:
        session.add(m.AdminGrant(user_id=user.id, email=email, granted_by=by))
    else:
        grant.email, grant.granted_by = email, by
        grant.granted_at, grant.revoked_at = utcnow(), None
    return GrantDecision("granted")


def revoke_admin(session: Session, user_id: str) -> bool:
    grant = active_grant(session, user_id)
    if grant is None:
        return False
    grant.revoked_at = utcnow()
    return True


def revoke_sessions(session: Session, user_id: str) -> int:
    """End every live session of a user. Caller commits."""
    result = session.execute(
        update(m.UserSession)
        .where(m.UserSession.user_id == user_id, m.UserSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    return int(getattr(result, "rowcount", 0) or 0)


def revoke_session_token(session: Session, token_hash: str) -> str | None:
    """End one session by its token hash; returns its user id if it was live."""
    rec = session.scalar(select(m.UserSession).where(m.UserSession.token_hash == token_hash))
    if rec is None or rec.revoked_at is not None:
        return None
    rec.revoked_at = utcnow()
    return rec.user_id
