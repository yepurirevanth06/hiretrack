from datetime import UTC, datetime
from html import escape

from fastapi import APIRouter, Query, status
from fastapi.responses import HTMLResponse
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from app.api.deps import CurrentUser, DbSession
from app.api.responses import AUTH_ERRORS, error
from app.core.exceptions import NotFoundError
from app.models import EmailOptOut, Notification
from app.models.notification import NotificationKind
from app.notifications.emails import read_unsubscribe_token
from app.schemas.notification import NotificationPreferences, NotificationRead

router = APIRouter(tags=["notifications"])

KIND_NAMES = {
    NotificationKind.NEW_APPLICANT: "new applicant",
    NotificationKind.STATUS_CHANGED: "application status",
    "all": "HireTrack",
}
# The pages below are plain HTML with no scripts; allow inline styles and a
# form that posts back here, nothing else.
PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"


@router.get(
    "/me/notifications", response_model=list[NotificationRead], responses=AUTH_ERRORS
)
def list_my_notifications(
    db: DbSession,
    user: CurrentUser,
    unread_only: bool = False,
    limit: int = Query(50, ge=1, le=100),
) -> list[Notification]:
    """Your in-app inbox, newest first. Every notification lands here, even
    the kinds you've turned off by email."""
    query = select(Notification).where(Notification.user_id == user.id)
    if unread_only:
        query = query.where(Notification.read_at.is_(None))
    query = query.order_by(
        Notification.created_at.desc(), Notification.id.desc()
    ).limit(limit)
    return list(db.scalars(query).all())


@router.post(
    "/me/notifications/{notification_id}/read",
    response_model=NotificationRead,
    responses={**AUTH_ERRORS, **error(404, "Notification not found")},
)
def mark_notification_read(
    notification_id: int, db: DbSession, user: CurrentUser
) -> Notification:
    notification = db.get(Notification, notification_id)
    if notification is None or notification.user_id != user.id:
        raise NotFoundError(f"Notification {notification_id} not found")
    if notification.read_at is None:
        notification.read_at = datetime.now(UTC)
        db.commit()
    return notification


@router.get(
    "/me/notification-preferences",
    response_model=NotificationPreferences,
    responses=AUTH_ERRORS,
)
def get_preferences(db: DbSession, user: CurrentUser) -> NotificationPreferences:
    return _preferences(db, user.id)


@router.put(
    "/me/notification-preferences",
    response_model=NotificationPreferences,
    responses=AUTH_ERRORS,
)
def set_preferences(
    data: NotificationPreferences, db: DbSession, user: CurrentUser
) -> NotificationPreferences:
    """Choose which emails you get (in-app notifications always arrive)."""
    for kind, wanted in data.model_dump().items():
        if wanted:
            db.execute(
                delete(EmailOptOut).where(
                    EmailOptOut.user_id == user.id, EmailOptOut.kind.in_([kind, "all"])
                )
            )
        else:
            _opt_out(db, user.id, kind)
    db.commit()
    return _preferences(db, user.id)


@router.get(
    "/notifications/unsubscribe", response_class=HTMLResponse, include_in_schema=False
)
def unsubscribe_page(token: str) -> HTMLResponse:
    """The link in every email. It only shows a button and changes nothing:
    mail security scanners open every link in an email, so a GET that
    unsubscribed would unsubscribe people who never clicked."""
    parsed = read_unsubscribe_token(token)
    if parsed is None:
        return _page("This unsubscribe link isn't valid.", status.HTTP_400_BAD_REQUEST)
    name = KIND_NAMES.get(parsed[1], "these")
    form = (
        f'<form method="post" action="/notifications/unsubscribe?token={escape(token)}">'
        f'<button type="submit">Unsubscribe from {escape(name)} emails</button></form>'
    )
    return _page(f"Stop getting {escape(name)} emails?", body=form)


@router.post(
    "/notifications/unsubscribe", response_class=HTMLResponse, include_in_schema=False
)
def unsubscribe(token: str, db: DbSession) -> HTMLResponse:
    """One click from the page above, or from the mail app's own Unsubscribe
    button (RFC 8058 sends a POST here). No sign-in: the signed token is the
    proof. Safe to repeat."""
    parsed = read_unsubscribe_token(token)
    if parsed is None:
        return _page("This unsubscribe link isn't valid.", status.HTTP_400_BAD_REQUEST)
    user_id, kind = parsed
    if kind not in (*NotificationKind.ALL, "all"):
        return _page("This unsubscribe link isn't valid.", status.HTTP_400_BAD_REQUEST)
    _opt_out(db, user_id, kind)
    db.commit()
    name = KIND_NAMES[kind]
    return _page(
        f"You won't get {escape(name)} emails anymore.",
        body="<p>You can turn them back on in your notification settings.</p>",
    )


def _opt_out(db: DbSession, user_id: int, kind: str) -> None:
    db.execute(
        insert(EmailOptOut).values(user_id=user_id, kind=kind).on_conflict_do_nothing()
    )


def _preferences(db: DbSession, user_id: int) -> NotificationPreferences:
    out = set(
        db.scalars(select(EmailOptOut.kind).where(EmailOptOut.user_id == user_id)).all()
    )
    return NotificationPreferences(
        **{kind: kind not in out and "all" not in out for kind in NotificationKind.ALL}
    )


def _page(heading: str, status_code: int = 200, body: str = "") -> HTMLResponse:
    html = (
        "<!doctype html><html><head><meta charset='utf-8'><title>HireTrack</title></head>"
        "<body style='font-family: Arial, sans-serif; max-width: 32rem; margin: 3rem auto;'>"
        f"<h1 style='font-size: 1.3rem;'>{heading}</h1>{body}</body></html>"
    )
    return HTMLResponse(
        html, status_code, headers={"Content-Security-Policy": PAGE_CSP}
    )
