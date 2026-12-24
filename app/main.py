import hmac
import logging
import secrets
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import available_timezones

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import defer
from sqlmodel import Session, func, select
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app import account
from app import auth as auth_mod
from app.config import running_commit, settings
from app.db import get_session
from app.extract import is_cap_note
from app.grade import (
    MAX_ANSWER_CHARS,
    MAX_NOTE_CHARS,
    SUSPEND_REASONS,
    InvalidAnswer,
    NotDue,
    correct_mcq_index,
    due_count,
    due_items,
    mcq_index,
    restore_item,
    skip_item,
    submit_answer,
    suspend_item,
    suspended_items,
    user_owns_item,
)
from app.llm import LLMClient, LLMError
from app.models import (
    Assignment,
    Chunk,
    Course,
    QuizItem,
    Resource,
    ReviewState,
    Topic,
    User,
)
from app.moodle import browser_url
from app.security import (
    ForwardedForMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from app.stats import compute_stats

log = logging.getLogger("uvicorn.error")  # uvicorn configures this one


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A lost deploy trigger once left the web service weeks behind unnoticed;
    # the commit in the deploy log (and /version) makes drift visible.
    log.info("starting web at commit %s", running_commit())
    yield


app = FastAPI(title="Strathmore Study Buddy", lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates"))

ERROR_MESSAGES = {
    400: ("Bad request", "That link or form wasn't quite right. Go back and try again."),
    403: ("Not allowed", "This page may have been open too long. Reload it and try again."),
    404: ("Not found", "We couldn't find that page. It may have been removed."),
    500: ("Something went wrong", "That's on us, and it has been logged. Try again in a moment."),
}


def error_page(request: Request, status_code: int, headers: dict | None = None):
    """The HTML error page for `status_code` (JSON under /api)."""
    title, message = ERROR_MESSAGES.get(
        status_code, ("Something went wrong", "Go back and try again."))
    if request.url.path.startswith("/api"):
        return JSONResponse({"detail": title}, status_code=status_code, headers=headers)
    try:
        return templates.TemplateResponse(
            request, "error.html",
            {"status_code": status_code, "title": title, "message": message},
            status_code=status_code, headers=headers,
        )
    except Exception:  # never let the error page itself fail
        return PlainTextResponse(title, status_code=status_code, headers=headers)


# Middleware added last runs first: the client address, sessions, then
# security headers (so the limiter's 429 and the 500 page carry them), then
# the rate limiter.
app.add_middleware(RateLimitMiddleware)
app.add_middleware(
    SecurityHeadersMiddleware, error_response=lambda request: error_page(request, 500))
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    same_site="lax",
    https_only=settings.session_secure_cookie,
    max_age=settings.session_max_age,
)
# outermost: everything inside, the limiter included, sees the real client
app.add_middleware(ForwardedForMiddleware)
static_dir = Path(__file__).parent.parent / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


def allowed_emails() -> set[str]:
    return {
        e.strip().lower()
        for e in settings.allowed_emails.split(",")
        if e.strip()
    }


def email_allowed(email: str) -> bool:
    """Exact address or "@domain" entry match; an empty allowlist admits anyone.

    The address is normalized first (a stored row may predate normalization,
    and _session_user re-checks it on every request) and must be well-formed:
    without the "@" check, a bare domain ("strathmore.edu") would satisfy a
    "@strathmore.edu" entry through the rpartition fallback."""
    allowed = allowed_emails()
    if not allowed:
        return True
    local, sep, domain = email.strip().lower().partition("@")
    if not sep or not local or not domain or "@" in domain:
        return False
    return f"{local}@{domain}" in allowed or f"@{domain}" in allowed


def current_user(
    request: Request, session: Session = Depends(get_session)
) -> User:
    """The signed-in user. A session ends when the user is deleted, their
    sessions are revoked (session_version bumped: logout, admin_cli), or
    their address leaves ALLOWED_EMAILS."""
    user = _session_user(request, session)
    if user is None:
        request.session.clear()  # so /login doesn't bounce back to /
        raise HTTPException(status_code=401, detail="login required")
    request.state.user = user  # for nav_context
    return user


def _session_user(request: Request, session: Session) -> User | None:
    user_id = request.session.get("user_id")
    user = session.get(User, UUID(user_id)) if _is_uuid(user_id) else None
    if (user is None
            or request.session.get("session_version") != user.session_version
            or not email_allowed(user.email)):
        return None
    return user


def _is_uuid(value) -> bool:
    try:
        UUID(str(value))
    except ValueError:
        return False
    return True


def owned_course(session: Session, user: User, course_id: UUID) -> Course:
    course = session.get(Course, course_id)
    if course is None or course.user_id != user.id:
        raise HTTPException(404, "course not found")
    return course


def _login_redirect(request: Request):
    return RedirectResponse(url="/login", status_code=303)


def csrf_token(request: Request) -> str:
    """Per-session CSRF token, minted lazily and checked on every POST."""
    token = request.session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


templates.env.globals["session_csrf_token"] = csrf_token


def nav_context(request: Request) -> dict:
    """The header's account email, Settings link and Review badge, for every
    page (error pages too): routes don't each pass them, so none can forget."""
    known = getattr(request.state, "user", None)
    if known is None and not ("session" in request.scope and request.session.get("user_id")):
        return {}
    make_session = contextmanager(app.dependency_overrides.get(get_session, get_session))
    try:
        with make_session() as session:
            user = session.get(User, known.id) if known else _session_user(request, session)
            if user is None:
                return {}
            return {"user": user, "due_count": due_count(session, user.id)}
    except Exception:  # e.g. the database is down: render the page without the badge
        log.exception("nav context failed")
        return {"user": known} if known else {}


templates.context_processors.append(nav_context)

# Region/City zones only; the bare aliases ("EST", "Etc/GMT+3") just clutter the picker.
TIMEZONES = sorted({settings.timezone} | {
    z for z in available_timezones()
    if "/" in z and not z.startswith(("Etc/", "SystemV/", "US/", "posix/", "right/"))
})


def local_time(value: datetime, user: User) -> str:
    """A stored UTC instant as wall-clock time in the user's zone."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(settings.zone(user.timezone)).strftime("%Y-%m-%d %H:%M %Z")


templates.env.filters["local_time"] = local_time
templates.env.tests["cap_note"] = is_cap_note


async def checked_form(request: Request):
    """Parsed POST form, after verifying its CSRF token."""
    form = await request.form()
    submitted = str(form.get("csrf_token", ""))
    expected = str(request.session.get("csrf_token", ""))
    if not expected or not hmac.compare_digest(submitted, expected):
        raise HTTPException(403, "invalid csrf token")
    return form


def _flash(request: Request, kind: str, text: str) -> None:
    request.session["flash"] = {"kind": kind, "text": text}


@app.exception_handler(401)
async def unauthorized(request: Request, exc: HTTPException):
    if request.url.path.startswith("/api"):
        return JSONResponse({"detail": "login required"}, status_code=401)
    return _login_redirect(request)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith("/api"):
        return await http_exception_handler(request, exc)
    return error_page(request, exc.status_code, getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # e.g. /courses/not-a-uuid: a bad link, not a 422 JSON dump
    if request.url.path.startswith("/api"):
        return await request_validation_exception_handler(request, exc)
    return error_page(request, 400)


@app.get("/health")
def health(session: Session = Depends(get_session)):
    # Platform restart decisions use this: verify Postgres is actually reachable.
    try:
        session.exec(select(User.id)).first()
    except Exception:
        return JSONResponse(
            {"status": "degraded", "db": "unreachable"}, status_code=503
        )
    return {"status": "ok"}


@app.get("/version")
def version():
    # Compare with `git ls-remote origin refs/heads/master` to spot a stale deploy.
    return {"commit": running_commit()}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if request.session.get("user_id"):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        request, "login.html", {"flash": request.session.pop("flash", None)})


@app.get("/login/google")
def login_google(request: Request):
    return _google_redirect(request)


# sign-ins started but not yet returned from Google: a double tap or a second
# tab starts another, and each callback must still find its own state
MAX_PENDING_OAUTH = 5


def _google_redirect(request: Request, consent: bool = False, login_hint: str | None = None):
    state = auth_mod.new_state()
    # state -> whether this round shows the consent screen, so a missing
    # refresh token re-prompts once, not forever; oldest dropped first
    pending = dict(request.session.get("oauth_states") or {})
    pending[state] = consent
    request.session["oauth_states"] = dict(list(pending.items())[-MAX_PENDING_OAUTH:])
    return RedirectResponse(
        auth_mod.login_url(settings.google_client_id, oauth_redirect_uri(), state,
                           consent=consent, login_hint=login_hint),
        status_code=303,
    )


def oauth_redirect_uri() -> str:
    """The callback registered with Google, from APP_BASE_URL rather than the
    request's Host header: a proxy that rewrites Host (or an attacker-chosen
    Host) can't change where Google sends the code."""
    return settings.app_base_url.rstrip("/") + "/auth/callback"


def _login_failed(request: Request, text: str, status_code: int = 303):
    _flash(request, "error", text)
    return RedirectResponse(url="/login", status_code=status_code)


@app.get("/auth/callback")
def auth_callback(
    request: Request, session: Session = Depends(get_session),
    code: str = "", state: str = "", error: str = "",
):
    # each state is good for one callback; the other pending ones stay
    pending = dict(request.session.get("oauth_states") or {})
    known = bool(state) and state in pending
    consented = pending.pop(state, False) if known else False
    request.session["oauth_states"] = pending
    if error:
        # e.g. access_denied: they cancelled on Google's consent screen
        return _login_failed(request, "Google sign-in was cancelled. Try again when you're ready.")
    if not code or not known:
        if request.session.get("user_id"):
            # the other tab's sign-in already finished: this one has nothing to add
            return RedirectResponse(url="/", status_code=303)
        return _login_failed(request, "That sign-in link expired. Please sign in again.")
    redirect_uri = oauth_redirect_uri()
    try:
        tokens = auth_mod.exchange_code(
            settings.google_client_id, settings.google_client_secret, code, redirect_uri
        )
        if not tokens.get("access_token"):
            raise auth_mod.AuthError("token response had no access_token")
        email = auth_mod.fetch_email(tokens["access_token"])
    except auth_mod.AuthError:
        # expired or reused code, Google unreachable, unverified email
        return _login_failed(request, "Google sign-in didn't complete. Please try again.")
    if not email_allowed(email):
        return _login_failed(
            request, f"{email} isn't allowed to sign in here. Use your university account.")
    if (not tokens.get("refresh_token") and not consented
            and not auth_mod.refresh_token_for(auth_mod.find_user(session, email))):
        # Google skips the refresh token without a consent screen, and we
        # have none stored (new user, or theirs was revoked): ask once more
        return _google_redirect(request, consent=True, login_hint=email)
    user = auth_mod.sign_in(session, email, tokens.get("refresh_token"))
    if tokens.get("refresh_token"):
        # a fresh Classroom (+ Drive) grant: pull their classes now
        from app.jobs import enqueue_sync_once

        enqueue_sync_once(session, "classroom", user.email)
    # a fresh session: nothing from before sign-in (CSRF token, flash) carries over
    request.session.clear()
    if pending:
        # another tab's sign-in is still at Google; let it land too
        request.session["oauth_states"] = pending
    request.session["user_id"] = str(user.id)
    request.session["session_version"] = user.session_version
    return RedirectResponse(url="/", status_code=303)


def _revoke_user_sessions(session: Session, user_id, version) -> None:
    user = session.get(User, UUID(user_id)) if _is_uuid(user_id) else None
    # only a live session may revoke: an already-revoked copy of the cookie
    # must not be able to keep signing the user out
    if user is not None and user.session_version == version:
        auth_mod.revoke_sessions(session, user)


@app.post("/logout")
async def logout(request: Request, session: Session = Depends(get_session)):
    await checked_form(request)
    # server-side too: a copied cookie stops working, not just this browser's
    await run_in_threadpool(_revoke_user_sessions, session, request.session.get("user_id"),
                            request.session.get("session_version"))
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)


@app.get("/", response_class=HTMLResponse)
def course_list(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    from app.jobs import sync_state

    mine = session.exec(
        select(Course)
        .where(Course.user_id == user.id)
        .order_by(Course.name)
    ).all()
    courses = [c for c in mine if not c.archived]
    ids = [c.id for c in courses]
    n_topics = dict(session.exec(
        select(Topic.course_id, func.count())
        .where(Topic.course_id.in_(ids))
        .group_by(Topic.course_id)
    ).all())
    n_resources = dict(session.exec(
        select(Topic.course_id, func.count(Resource.id))
        .join(Resource, Resource.topic_id == Topic.id)
        .where(Topic.course_id.in_(ids))
        .group_by(Topic.course_id)
    ).all())
    counts = {
        str(c.id): {"topics": n_topics.get(c.id, 0), "resources": n_resources.get(c.id, 0)}
        for c in courses
    }
    return templates.TemplateResponse(
        request,
        "courses.html",
        {
            "courses": courses,
            "archived": [c for c in mine if c.archived],
            "counts": counts,
            # explains an empty list; with courses, only "syncing" shows
            "sync_state": sync_state(session, user),
            "flash": request.session.pop("flash", None),
            "csrf_token": csrf_token(request),
            "active_page": "courses",
        },
    )


def _request_sync(session: Session, user: User) -> tuple[str, str] | None:
    """Queue a sync for `user`; returns a (kind, text) flash when nothing
    was queued and the course list's own sync banner won't say why."""
    from app.jobs import request_sync

    outcome, wait = request_sync(session, user)
    if outcome == "disconnected":
        return "error", "Nothing to sync yet. Connect Moodle or Google Classroom in Settings."
    if outcome == "wait":
        minutes = int(wait.total_seconds() // 60) + 1
        return "warning", ("Your courses were synced a few minutes ago. You can sync "
                           f"again in {minutes} minute{'' if minutes == 1 else 's'}.")
    return None


@app.post("/sync")
async def sync_now(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    await checked_form(request)
    flash = await run_in_threadpool(_request_sync, session, user)
    if flash:
        _flash(request, *flash)
    return RedirectResponse("/", status_code=303)


@app.get("/courses/{course_id}", response_class=HTMLResponse)
def course_detail(
    course_id: UUID,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    course = owned_course(session, user, course_id)
    topics = session.exec(
        select(Topic).where(Topic.course_id == course.id).order_by(Topic.order)
    ).all()
    resources_by_topic: dict[str, list] = {str(t.id): [] for t in topics}
    for r in session.exec(
        select(Resource).join(Topic, Topic.id == Resource.topic_id)
        .where(Topic.course_id == course.id).order_by(Resource.title)
        .options(defer(Resource.extracted_text))  # the page lists titles only
    ):
        resources_by_topic[str(r.topic_id)].append(r)
    upcoming, past = split_assignments(session.exec(
        select(Assignment).where(Assignment.course_id == course.id)
    ).all(), settings.zone(user.timezone))
    return templates.TemplateResponse(
        request,
        "course.html",
        {
            "course": course,
            "topics": topics,
            "resources_by_topic": resources_by_topic,
            "assignments": upcoming,
            "past_assignments": past,
            "course_due": 0 if course.archived else due_count(session, user.id, course.id),
            "csrf_token": csrf_token(request),
            "active_page": "courses",
        },
    )


def _set_archived(session: Session, user: User, course_id: UUID, archived: bool) -> UUID:
    """Returns the stored course's id, so the redirect after it is built
    from our own row rather than from the request path."""
    course = owned_course(session, user, course_id)
    stored_id = course.id
    course.archived = archived
    session.add(course)
    session.commit()
    return stored_id


@app.post("/courses/{course_id}/archive")
async def archive_course(
    course_id: UUID,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    await checked_form(request)
    await run_in_threadpool(_set_archived, session, user, course_id, True)
    return RedirectResponse("/", status_code=303)


@app.post("/courses/{course_id}/unarchive")
async def unarchive_course(
    course_id: UUID,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    await checked_form(request)
    stored_id = await run_in_threadpool(_set_archived, session, user, course_id, False)
    return RedirectResponse(f"/courses/{stored_id}", status_code=303)


def split_assignments(assignments, zone, now: datetime | None = None):
    """(upcoming, past): upcoming are due from the start of today in `zone`,
    nearest first, then undated ones; past are the rest, latest first."""
    from app.srs import local_day_start

    today = local_day_start(now or datetime.now(timezone.utc), zone)

    def due(a):  # SQLite drops the zone
        return a.due_date.replace(tzinfo=a.due_date.tzinfo or timezone.utc)

    dated = [a for a in assignments if a.due_date is not None]
    upcoming = sorted((a for a in dated if due(a) >= today), key=due)
    past = sorted((a for a in dated if due(a) < today), key=due, reverse=True)
    return upcoming + [a for a in assignments if a.due_date is None], past


# The resource page shows only this much extracted text; Copy fetches the rest.
RESOURCE_PREVIEW_CHARS = 20_000


def _owned_resource(session: Session, user: User, resource_id: UUID):
    resource = session.get(Resource, resource_id)
    topic = session.get(Topic, resource.topic_id) if resource else None
    course = session.get(Course, topic.course_id) if topic else None
    if resource is None or course is None or course.user_id != user.id:
        raise HTTPException(404, "resource not found")
    return resource, topic, course


# Text shown on each side of a highlighted source passage
SOURCE_CONTEXT_CHARS = 400


def source_passage(text: str | None, chunk: Chunk) -> dict:
    """The chunk's span in the resource text with some context around it, or
    the chunk's own content when its offsets are missing or out of range."""
    start, end = chunk.start_char, chunk.end_char
    if (not text or start is None or end is None
            or not 0 <= start < end <= len(text)):
        return {"before": "", "passage": chunk.content, "after": "", "located": False}
    lo = max(0, start - SOURCE_CONTEXT_CHARS)
    hi = min(len(text), end + SOURCE_CONTEXT_CHARS)
    return {
        "before": ("…" if lo else "") + text[lo:start],
        "passage": text[start:end],
        "after": text[end:hi] + ("…" if hi < len(text) else ""),
        "located": True,
    }


def _original_url(resource: Resource) -> str | None:
    """Where "Open the original" points. A Moodle file's raw_url is a
    webservice URL that needs the token, so link its browser form instead.

    raw_url is whatever the course linked (a Moodle URL module, a Classroom
    link), so only an absolute http(s) URL is linked: autoescaping doesn't
    stop a javascript: or data: href from running on our origin."""
    url = resource.raw_url
    if not url:
        return None
    # A malformed URL (an unclosed IPv6 bracket, say) raises in either parse:
    # drop the link rather than fail the whole page
    try:
        if resource.source == "moodle" and resource.type == "file":
            url = browser_url(url)
        # urlsplit drops the tabs/newlines and leading C0 controls a browser
        # ignores too, so "java\tscript:" is seen as the javascript: it is
        parts = urlsplit(url)
    except ValueError:
        return None
    return url if parts.scheme.lower() in ("http", "https") and parts.hostname else None


@app.get("/resources/{resource_id}", response_class=HTMLResponse)
def resource_detail(
    resource_id: UUID,
    request: Request,
    chunk: UUID | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    resource, topic, course = _owned_resource(session, user, resource_id)
    chunks = session.exec(
        select(Chunk).where(Chunk.resource_id == resource.id).order_by(Chunk.order)
    ).all()
    # ?chunk= from a question's "source" link; a stale or foreign id is ignored
    source = next((c for c in chunks if c.id == chunk), None)
    return templates.TemplateResponse(
        request,
        "resource.html",
        {
            "resource": resource,
            "topic": topic,
            "course": course,
            "chunks": chunks,
            "source": source,
            "passage": source_passage(resource.extracted_text, source) if source else None,
            "original_url": _original_url(resource),
            "preview_chars": RESOURCE_PREVIEW_CHARS,
            "active_page": "courses",
        },
    )


@app.get("/resources/{resource_id}/text", response_class=PlainTextResponse)
def resource_text(
    resource_id: UUID,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    resource, _, _ = _owned_resource(session, user, resource_id)
    if not resource.extracted_text:
        raise HTTPException(404, "no extracted text")
    return PlainTextResponse(resource.extracted_text)


def _review_course(session: Session, user: User, course_id: UUID | None) -> Course | None:
    """The course ?course= narrows a review to, or None for every course."""
    return owned_course(session, user, course_id) if course_id else None


def _course_id(course: Course | None) -> UUID | None:
    return course.id if course else None


def _scoped(path: str, course: Course | None) -> str:
    """`path` kept inside a single-course review. The id is the stored
    course's, not the request's."""
    return f"{path}?course={course.id}" if course else path


@app.get("/review", response_class=HTMLResponse)
def review_queue(
    request: Request,
    course: UUID | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    scope = _review_course(session, user, course)
    items = due_items(session, user.id, course_id=_course_id(scope))
    return _queue_page(request, session, user, items, scope)


def _queue_page(
    request: Request, session: Session, user: User, items: list,
    course: Course | None = None,
):
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "items": items,
            "review_course": course,
            "course_due": due_count(session, user.id, course.id) if course else None,
            "scope": _scoped("", course),
            "suspended_count": len(suspended_items(session, user.id)),
            "active_page": "review",
        },
    )


def _take_page(
    request: Request, session: Session, user: User, item: QuizItem,
    course: Course | None = None, status_code: int = 200, **ctx,
):
    # the answered item is no longer due; an unanswered one still counts itself
    remaining = due_count(session, user.id, _course_id(course))
    if not ctx.get("result"):
        remaining = max(0, remaining - 1)
    return templates.TemplateResponse(
        request,
        "take.html",
        {
            "item": item,
            "remaining": remaining,
            "review_course": course,
            "scope": _scoped("", course),
            "result": None,
            "error": None,
            "answer": "",
            "max_answer_chars": MAX_ANSWER_CHARS,
            "suspend_reasons": SUSPEND_REASONS,
            "max_note_chars": MAX_NOTE_CHARS,
            "csrf_token": csrf_token(request),
            "active_page": "review",
        } | ctx,
        status_code=status_code,
    )


@app.get("/review/take", response_class=HTMLResponse)
def review_take(
    request: Request,
    course: UUID | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    scope = _review_course(session, user, course)
    queue = due_items(session, user.id, course_id=_course_id(scope))
    if not queue:
        return _queue_page(request, session, user, [], scope)
    return _take_page(request, session, user, queue[0], scope)


@app.get("/review/suspended", response_class=HTMLResponse)
def review_suspended(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    return templates.TemplateResponse(
        request,
        "suspended.html",
        {
            "suspended": suspended_items(session, user.id),
            "reasons": SUSPEND_REASONS,
            "csrf_token": csrf_token(request),
            "active_page": "review",
        },
    )


def _flag_owned_item(
    session: Session, user: User, item_id: UUID, change, *args,
    course_id: UUID | None = None,
) -> str:
    """Apply a grade.*_item change to one of the user's own items, else 404.
    Returns where the review goes on: the next question, in `course_id`'s
    course when the review is narrowed to one (the item must be in it)."""
    course = _review_course(session, user, course_id)
    item = session.get(QuizItem, item_id)
    if item is None or not user_owns_item(session, user.id, item_id, _course_id(course)):
        raise HTTPException(404, "quiz item not found")
    change(session, user.id, item.id, *args)
    return _scoped("/review/take", course)


@app.post("/review/{item_id}/skip")
async def review_skip(
    item_id: UUID,
    request: Request,
    course: UUID | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    await checked_form(request)
    next_url = await run_in_threadpool(
        _flag_owned_item, session, user, item_id, skip_item, course_id=course)
    return RedirectResponse(next_url, status_code=303)


@app.post("/review/{item_id}/suspend")
async def review_suspend(
    item_id: UUID,
    request: Request,
    course: UUID | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    form = await checked_form(request)
    reason, note = str(form.get("reason", "")), str(form.get("note", ""))
    next_url = await run_in_threadpool(
        _flag_owned_item, session, user, item_id, suspend_item, reason, note,
        course_id=course)
    return RedirectResponse(next_url, status_code=303)


@app.post("/review/{item_id}/restore")
async def review_restore(
    item_id: UUID,
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    await checked_form(request)
    await run_in_threadpool(_flag_owned_item, session, user, item_id, restore_item)
    return RedirectResponse("/review/suspended", status_code=303)


def _result_path(item: QuizItem, course: Course | None = None) -> str:
    # built from the stored item's id via the route table, not from request input
    return _scoped(app.url_path_for("review_result", item_id=str(item.id)), course)


@app.post("/review/{item_id}/answer", response_class=HTMLResponse)
async def review_answer(
    item_id: UUID,
    request: Request,
    course: UUID | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    form = await checked_form(request)
    answer = str(form.get("answer", ""))
    # the DB work and grading are blocking: keep them off the event loop
    return await run_in_threadpool(
        _answer_and_redirect, request, session, user, item_id, answer, course)


def _answer_and_redirect(
    request: Request, session: Session, user: User, item_id: UUID, answer: str,
    course_id: UUID | None = None,
):
    course = _review_course(session, user, course_id)
    item = session.get(QuizItem, item_id)
    # in a single-course review the item has to be that course's
    if item is None or not user_owns_item(session, user.id, item_id, _course_id(course)):
        raise HTTPException(404, "quiz item not found")
    try:
        llm = None
        if item.question_type == "short_answer":
            # raises LLMError when unconfigured: handled like an outage below
            llm = LLMClient(
                settings.llm_base_url, settings.llm_api_key, settings.llm_grade_model,
                timeout=settings.llm_grade_timeout,
                max_attempts=settings.llm_grade_attempts, max_backoff=5,
            )
        submit_answer(session, user.id, item.id, answer, llm)
    except NotDue:
        # a replayed or double submit: show what was already recorded
        return RedirectResponse(_result_path(item, course), status_code=303)
    except InvalidAnswer as e:
        return _take_page(request, session, user, item, course, status_code=400,
                          error=str(e), answer=answer)
    except LLMError:
        # Nothing was recorded; hand the answer back so it isn't lost.
        return _take_page(
            request, session, user, item, course, status_code=503, answer=answer,
            error="The grader is unavailable right now. Your answer is below — try again shortly.",
        )
    # Post/Redirect/Get: refresh or back can't resubmit the answer
    # only the id: the result itself is read back from ReviewState, since
    # feedback can outgrow the signed session cookie
    request.session["review_result"] = str(item.id)
    return RedirectResponse(_result_path(item, course), status_code=303)


@app.get("/review/{item_id}/result", response_class=HTMLResponse)
def review_result(
    item_id: UUID,
    request: Request,
    course: UUID | None = None,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    scope = _review_course(session, user, course)
    item = session.get(QuizItem, item_id)
    state = session.exec(select(ReviewState).where(
        ReviewState.user_id == user.id, ReviewState.quiz_item_id == item_id
    )).first()
    if (request.session.get("review_result") != str(item_id) or item is None
            or state is None
            or not user_owns_item(session, user.id, item_id, _course_id(scope))):
        return RedirectResponse(_scoped("/review/take", scope), status_code=303)
    result = {
        "correct": state.last_result == "correct",
        "verdict": state.last_result,
        "feedback": state.last_feedback or "",
        "interval_days": state.interval_days,
        "answer": state.last_answer,  # NULL on rows answered before 0017
    }
    if item.question_type == "mcq":
        result["chosen"] = mcq_index(state.last_answer, item)
        result["correct_index"] = correct_mcq_index(item)
    # where the question came from: shown only after answering, as the
    # passage gives the answer away
    chunk = session.get(Chunk, item.chunk_id)
    resource = session.get(Resource, chunk.resource_id) if chunk else None
    if resource is not None:
        result["source"] = {"resource": resource, "chunk": chunk}
    return _take_page(request, session, user, item, scope, result=result)


@app.get("/stats", response_class=HTMLResponse)
def stats_page(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    return templates.TemplateResponse(
        request,
        "stats.html",
        {
            "stats": compute_stats(session, user.id),
            "active_page": "stats",
        },
    )


@app.get("/settings/moodle", response_class=HTMLResponse)
def moodle_settings(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    from app.moodle_tokens import REJECTED, decrypt_token, token_for

    own = decrypt_token(user.moodle_token) is not None
    google_own = auth_mod.refresh_token_for(user) is not None
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "connected": own,
            "shared": not own and token_for(user) is not None,
            "stale": bool(user.moodle_token) and not own,
            "rejected": user.moodle_token == REJECTED,
            "google_connected": google_own,
            "google_shared": not google_own and auth_mod.classroom_token_for(user) is not None,
            "google_stale": bool(user.google_refresh_token) and not google_own,
            "moodle_url": settings.moodle_base_url,
            "timezones": TIMEZONES,
            "user_timezone": settings.zone(user.timezone).key,
            "notify_email": user.notify_email,
            "email": user.email,
            "flash": request.session.pop("flash", None),
            "csrf_token": csrf_token(request),
            "active_page": "settings",
        },
    )


def _connect_moodle(session: Session, user: User, token: str) -> str:
    """Verify `token`, store it encrypted, queue a first sync; returns the Moodle name."""
    from app.jobs import enqueue_sync_once
    from app.moodle_tokens import encrypt_token, verify_token

    info = verify_token(settings.moodle_base_url, token)
    user.moodle_token = encrypt_token(token)
    session.add(user)
    session.commit()
    # once: reconnecting, or a double-submitted form, shouldn't stack syncs
    enqueue_sync_once(session, "moodle", user.email)
    return str(info.get("fullname") or info.get("username") or "your account")


async def _connect_and_redirect(request, session, user, get_token) -> RedirectResponse:
    from app.moodle import MoodleError

    try:
        token = await run_in_threadpool(get_token)
        name = await run_in_threadpool(_connect_moodle, session, user, token)
    except MoodleError as e:
        _flash(request, "error", f"Moodle said: {e}")
    else:
        _flash(request, "success",
               f"Connected as {name}. Your courses will sync in the next few minutes.")
    return RedirectResponse("/settings/moodle", status_code=303)


MOODLE_LOGIN_LIMIT = (5, 15 * 60)  # attempts per window, per account and per username


def _moodle_login_wait(request: Request, session: Session, user: User,
                       username: str) -> float | None:
    """Seconds to wait before another Moodle password attempt, else None
    (and the attempt is counted).

    The form checks passwords against Moodle, so the global POST budget alone
    would let one account guess another student's password 120 times a
    minute. Limit by our account (one user trying many usernames) and by the
    Moodle username (many accounts trying one username). Counted in the
    database (app.throttle), so every web instance shares the limit."""
    from app.throttle import attempt

    limit, window = getattr(request.app.state, "moodle_login_limit", MOODLE_LOGIN_LIMIT)
    return attempt(session, (f"user:{user.id}", f"moodle:{username.lower()}"),
                   limit, window)


@app.post("/settings/moodle/login")
async def moodle_login(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    from app.moodle_tokens import fetch_token

    form = await checked_form(request)
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    if not username or not password:
        _flash(request, "error", "Enter your Moodle username and password.")
        return RedirectResponse("/settings/moodle", status_code=303)
    wait = await run_in_threadpool(_moodle_login_wait, request, session, user, username)
    if wait is not None:
        _flash(request, "error", "Too many Moodle sign-in attempts. Try again in "
               f"{int(wait // 60) + 1} minute(s), or paste your key below instead.")
        return RedirectResponse("/settings/moodle", status_code=303)
    return await _connect_and_redirect(
        request, session, user,
        lambda: fetch_token(settings.moodle_base_url, username, password),
    )


@app.post("/settings/moodle/token")
async def moodle_token(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    form = await checked_form(request)
    token = str(form.get("token", "")).strip()
    if not token:
        _flash(request, "error", "Paste your Moodle mobile web service key.")
        return RedirectResponse("/settings/moodle", status_code=303)
    return await _connect_and_redirect(request, session, user, lambda: token)


def _disconnect_moodle(session: Session, user: User) -> None:
    user.moodle_token = None
    session.add(user)
    session.commit()


@app.post("/settings/moodle/disconnect")
async def moodle_disconnect(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    await checked_form(request)
    await run_in_threadpool(_disconnect_moodle, session, user)
    _flash(request, "success",
           "Disconnected. Already-synced courses stay; new material won't sync.")
    return RedirectResponse("/settings/moodle", status_code=303)


def _save_timezone(session: Session, user: User, name: str) -> None:
    # the app default is stored as NULL, so it follows a later TIMEZONE change
    user.timezone = None if name == settings.timezone else name
    session.add(user)
    session.commit()


def _save_notify_email(session: Session, user: User, on: bool) -> None:
    from app.notify import opt_out

    if on:
        user.notify_email = True
        session.add(user)
        session.commit()
    else:
        opt_out(session, user)


@app.post("/settings/timezone")
async def set_timezone(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    form = await checked_form(request)
    name = str(form.get("timezone", ""))
    if name not in TIMEZONES:
        _flash(request, "error", "Pick a time zone from the list.")
    else:
        await run_in_threadpool(_save_timezone, session, user, name)
        _flash(request, "success", f"Time zone set to {name}. Reviews now fall due at "
               "local midnight.")
    return RedirectResponse("/settings/moodle", status_code=303)


@app.post("/settings/notifications")
async def set_notifications(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    form = await checked_form(request)
    await run_in_threadpool(_save_notify_email, session, user,
                            form.get("notify_email") == "on")
    _flash(request, "success", "Email notifications turned "
           + ("on." if user.notify_email else "off."))
    return RedirectResponse("/settings/moodle", status_code=303)


def _unsubscribe_target(session: Session, token: str) -> User:
    from app.notify import unsubscribe_user

    user = unsubscribe_user(session, token)
    if user is None:
        raise HTTPException(404, "unknown unsubscribe link")
    return user


@app.get("/unsubscribe/{token}", response_class=HTMLResponse)
def unsubscribe_page(request: Request, token: str, session: Session = Depends(get_session)):
    """Confirmation only: mail scanners follow links, so GET changes nothing."""
    user = _unsubscribe_target(session, token)
    return templates.TemplateResponse(
        request, "unsubscribe.html",
        {"done": not user.notify_email, "email": user.email, "token": token})


@app.post("/unsubscribe/{token}", response_class=HTMLResponse)
def unsubscribe(request: Request, token: str, session: Session = Depends(get_session)):
    """One-click unsubscribe (RFC 8058): the signed token is the credential,
    so no session or CSRF token; mail clients POST here directly."""
    from app.notify import opt_out

    user = _unsubscribe_target(session, token)
    opt_out(session, user)  # also when already off: fails anything still queued
    return templates.TemplateResponse(
        request, "unsubscribe.html", {"done": True, "email": user.email, "token": token})


@app.post("/settings/google/disconnect")
async def google_disconnect(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    await checked_form(request)
    if await run_in_threadpool(auth_mod.revoke_google_access, session, user):
        _flash(request, "success", "Google access revoked. Already-synced Classroom "
               "courses stay; sign in again to reconnect.")
    else:
        _flash(request, "error", "We've deleted your Google key, but couldn't reach Google "
               "to revoke it. Remove Study Buddy at myaccount.google.com/permissions.")
    return RedirectResponse("/settings/moodle", status_code=303)


@app.post("/settings/account/delete")
async def delete_account(
    request: Request,
    session: Session = Depends(get_session),
    user: User = Depends(current_user),
):
    form = await checked_form(request)
    # typed out, so a stray click or a replayed form can't delete anything
    typed = auth_mod.normalize_email(str(form.get("confirm_email", "")))
    if typed != auth_mod.normalize_email(user.email):
        _flash(request, "error", "That isn't this account's email address. "
               "Nothing was deleted.")
        return RedirectResponse("/settings/moodle", status_code=303)
    try:
        revoked = await run_in_threadpool(account.delete_account, session, user)
    except account.SyncRunning:
        _flash(request, "error", "Your courses are syncing right now. Nothing was "
               "deleted; try again in a few minutes.")
        return RedirectResponse("/settings/moodle", status_code=303)
    request.session.clear()
    if revoked:
        _flash(request, "success", "Your account and everything synced for it "
               "have been deleted.")
    else:
        _flash(request, "warning", "Your account and everything synced for it have been "
               "deleted, but we couldn't reach Google to revoke access. Remove Study "
               "Buddy at myaccount.google.com/permissions.")
    return RedirectResponse("/login", status_code=303)
