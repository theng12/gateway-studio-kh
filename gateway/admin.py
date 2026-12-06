"""Admin API — provider credentials, enable/disable, discovery, model curation.

This is the "in-app" surface: paste a key, discover that provider's models, turn
providers and individual models on or off, and see exactly what Story Studio
will be offered.

Authentication posture: the server binds loopback by default, so admin routes
are open from loopback and require the bearer token otherwise. That keeps the
browser experience click-free without leaving an unauthenticated control plane
on the LAN. Both the configured bind and actual request peer are checked.
"""

from __future__ import annotations

import hmac
import html
import json
import math
import re
import secrets
import subprocess
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4
from urllib.parse import urlsplit

import httpx
from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    Header,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .activity import story_activity
from .adapters import BackendError, BackendRequest, adapter_for, serves, support_status
from .catalog import MODALITIES, catalog, decode_model_id
from . import fleet
from . import fleet_history
from . import price_evidence
from . import pricing
from .pricing import row_price
from . import qualification
from . import admin_session, claim_pool, maintenance, model_share, operator_key, pairing, render_optin, startup_control
from . import orphans
from .config import is_loopback, request_is_loopback
from .hub import hub_status
from .providers import definitions, registry
from .runtime import STARTED_AT, store, worker
from .store import artifacts_of, requested_by_label, requested_by_of
from .voices import search_library, voice_registry

router = APIRouter(prefix="/admin")

_UI_PATH = Path(__file__).resolve().parent / "admin_ui.html"


class AdminError(Exception):
    def __init__(self, status: int, detail: str, code: str | None = None) -> None:
        self.status = status
        self.detail = detail
        # A machine-readable reason when the caller may have to branch on it — a guest
        # refused the console and a guest refused a paid model must not read the same.
        self.code = code


def _key_matches(candidate: str) -> bool:
    from .config import accepts_gateway_api_key

    return accepts_gateway_api_key(candidate)


def _refuse_worker_key(authorization: str | None) -> None:
    # A scoped worker/manager/fleet-join/controller-join credential must never inherit this Mac's ambient admin trust.
    if any(part.startswith(("ekw_", "ewm_", "gwe_", "gwc_")) for part in (authorization or "").split()):
        raise AdminError(403, "Worker, manager, and fleet join tokens only authorize their scoped worker routes.",
                         "WORKER_SCOPE_REFUSED")


def refuse_hold_credential(request: Request, authorization: str | None) -> None:
    """The Launcher token opens the drain route and nothing else."""
    bearer = (authorization or "")
    bearer = bearer[7:].strip() if bearer.lower().startswith("bearer ") else ""
    if "x-hub-token" in request.headers or (bearer and maintenance.matches_current(bearer)):
        raise AdminError(401, "The Launcher hold token only authorizes Gateway's maintenance drain.",
                         "MAINTENANCE_SCOPE_REFUSED")


def require_admin(
    request: Request, authorization: str | None = Header(default=None)
) -> None:
    """Loopback is trusted; anything else presents the gateway key or a browser session.

    The session is the cookie `/admin/login` sets (`admin_session`). SameSite=Strict
    keeps other sites from sending it, and a write carried by it must also name this
    origin, so a cross-site form cannot act with it.

    **A guest session is refused here, always.** This is the owner's door, and every route
    that has not explicitly opted into guests uses it — so a route added tomorrow is
    owner-only by default rather than by anybody remembering. The handful of routes a guest
    may use take `Depends(require_guest_or_admin)` instead, and the app's `/admin`
    middleware repeats the same allowlist as a backstop.

    **A guest API key is refused for the same reason, before loopback is trusted.** Loopback
    means "this Mac", and the key is exactly the credential an agent on another machine
    holds; letting it through because the process happens to run here would make the key
    owner-level on the owner's own Mac.
    """
    _refuse_worker_key(authorization)
    refuse_hold_credential(request, authorization)
    if bearer_guest(request) is not None:
        raise AdminError(403, "A guest account may only use the Create page.",
                         "GUEST_NOT_ALLOWED")
    identity = admin_session.session(request.cookies.get(admin_session.COOKIE))
    if identity is not None and identity.get("role") == "guest":
        raise AdminError(403, "A guest account may only use the Create page.",
                         "GUEST_NOT_ALLOWED")
    if is_loopback() and request_is_loopback(request):
        return
    if not authorization or not authorization.lower().startswith("bearer "):
        if identity is not None:
            if request.method not in ("GET", "HEAD", "OPTIONS") and not admin_session.same_origin(request):
                raise AdminError(403, "Cross-site request refused.")
            return
        raise AdminError(401, "Admin API requires a bearer token when not bound to loopback.")
    from .config import gateway_api_key

    if not gateway_api_key():
        raise AdminError(503, "Set GATEWAY_API_KEY before using the gateway beyond loopback.")
    if not _key_matches(authorization[7:].strip()):
        raise AdminError(403, "Invalid API key.")



def bearer_guest(request: Request) -> dict[str, Any] | None:
    """The guest an `Authorization: Bearer gwk_…` key belongs to, or `None`.

    **Only a token with the guest key's own prefix is even looked up**, so the owner's gateway
    key — which every Story Studio request carries — never reads the guest file.
    """
    headers = getattr(request, "headers", None) or {}
    authorization = headers.get("authorization") or ""
    if not authorization.lower().startswith("bearer "):
        return None
    return admin_session.guest_by_key(authorization[7:].strip())


def guest_identity(request: Request) -> dict[str, Any] | None:
    """The guest behind this request, or `None` for the owner, the key and this Mac.

    Two doors, one identity: the browser's session cookie a person signs in with, and the
    **guest API key** an agent holds (`admin_session.guest_by_key`). Everything downstream —
    the free/local model gate, job and file ownership, "Requested by" — reads this function,
    so an agent key reaches exactly what that guest's browser reaches and nothing more.
    `via` says which door it came through, because a cookie is ambient and must name its
    origin on a write, while a bearer key is not.
    """
    identity = admin_session.session(request.cookies.get(admin_session.COOKIE))
    if identity is not None and identity.get("role") == "guest":
        return {**identity, "via": "cookie"}
    return bearer_guest(request)


def require_guest_or_admin(
    request: Request, authorization: str | None = Header(default=None)
) -> None:
    """The same door, plus guests — for the Create page's own routes and nothing else.

    A guest is still *authenticated here*: the same cookie or guest API key, the same origin
    rule on a write. What a guest may reach is decided by which routes take this dependency;
    what a guest may *see* (their own jobs, their own files) is decided inside each of them.
    """
    guest = guest_identity(request)
    if guest is not None:
        # **CSRF is about ambient credentials.** A session cookie rides along with whatever
        # page the browser is on, so a write must name this origin; a bearer key is sent
        # deliberately by an agent and there is no page for it to be tricked by.
        if (guest.get("via") != "key" and request.method not in ("GET", "HEAD", "OPTIONS")
                and not admin_session.same_origin(request)):
            raise AdminError(403, "Cross-site request refused.")
        return
    authorization = authorization or ""
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token.startswith(admin_session.GUEST_KEY_PREFIX) and not _key_matches(token):
            # **One sentence for every dead key.** Revoked, disabled, removed and never-existed
            # read alike, so the answer cannot be used to ask which guest ids were real.
            raise AdminError(
                401,
                "That guest API key is not valid — it may have been revoked, or its guest "
                "disabled or removed. Ask the Gateway's owner for a new one.",
                "GUEST_KEY_INVALID",
            )
    require_admin(request, authorization)



def require_local_app(
    request: Request, authorization: str | None = Header(default=None)
) -> None:
    """The app's own window on this Mac, never a browser session: the key from this Mac.

    Used for the browser password itself, so a signed-in browser cannot change it.
    """
    _refuse_worker_key(authorization)
    refuse_hold_credential(request, authorization)
    if bearer_guest(request) is not None:
        raise AdminError(403, "A guest account may only use the Create page.",
                         "GUEST_NOT_ALLOWED")
    if not request_is_loopback(request):
        raise AdminError(403, "Set the browser password in the Gateway app on its own Mac.")
    if is_loopback():
        return
    bearer = (authorization or "")
    if not bearer.lower().startswith("bearer ") or not _key_matches(bearer[7:].strip()):
        raise AdminError(403, "Set the browser password in the Gateway app on its own Mac.")


def require_admin_or_scope(scope: str):
    """`require_admin`, **or** an operator key that carries `scope` (0.2.297, step 1 of the design).

    Additive on purpose: a request that carries no `kho_` token goes through `require_admin`
    exactly as before, so nothing loses a guard it has today. A request that does carry one is
    checked against the key's own scopes and refused by name when it lacks the one asked for.
    """
    def dependency(request: Request, authorization: str | None = Header(default=None)) -> None:
        record = operator_key.matches(authorization)
        if record is None:
            # **A key that is presented but not valid is refused here, not downgraded.** Falling
            # through to `require_admin` would accept it on a loopback-bound install — every Mac
            # in the fleet — which would make revocation a no-op exactly where it matters most.
            if operator_key.looks_like_key(authorization):
                raise AdminError(
                    403,
                    "That operator key is not valid, has been revoked, or is spelled wrong. "
                    "Issue a new one in Settings → Operator keys.",
                    "OPERATOR_KEY_REFUSED",
                )
            return require_admin(request, authorization)
        if not operator_key.allows(record, scope):
            raise AdminError(
                403,
                f"This operator key does not carry the {scope!r} scope. Its scopes are "
                f"{', '.join(record.get('scopes') or [])}.",
                "OPERATOR_SCOPE_REQUIRED",
            )
        operator_key.touch(record)
    return dependency


def require_owner(request: Request, authorization: str | None = Header(default=None)) -> None:
    """The owner: the Gateway app on this Mac, or a browser signed in with the owner's password.

    Never the bare gateway key from another machine, which Story Studio also holds, so a Story client
    can never flip an owner-only switch (remote final rendering). The signed-in browser is what lets the
    owner change it once the Gateway runs on a Mac they do not sit at (owner, 2026-10-24).
    """
    # A guest is not the owner's, whatever door it came through — including an agent's key
    # on this Mac's loopback, which the loopback branch below would otherwise trust.
    if guest_identity(request) is not None:
        raise AdminError(403, "Only the owner can change this: use the Gateway app, or sign in to the Gateway in a browser.")
    if request_is_loopback(request):
        return require_local_app(request, authorization)
    # A guest session is not the owner's, whatever route is asking.
    if admin_session.valid_session(request.cookies.get(admin_session.COOKIE)):
        if request.method not in ("GET", "HEAD", "OPTIONS") and not admin_session.same_origin(request):
            raise AdminError(403, "Cross-site request refused.")
        return
    raise AdminError(403, "Only the owner can change this: use the Gateway app, or sign in to the Gateway in a browser.")


def requested_by(request: Request) -> dict[str, Any]:
    """Who asked, as the Gateway knows it — the owner, the key, or a named guest.

    Three labels and no guessing: a guest session is the guest's name; a browser session is
    the owner's; the gateway key from another machine is the client that named itself or
    "Story Studio"; anything left is **this Mac** — the app's own window, or a script beside
    the gateway. "This Mac" is used rather than "owner" because a script holding the key is
    not a person, and a wrong name on a job is worse than a plain one.
    """
    guest = guest_identity(request)
    if guest is not None:
        # **" (guest)" is not decoration.** A guest called "Maria" and an owner-side job both
        # read as a name; the column exists to tell them apart, so the label says which it is.
        # Reserved names are refused at sign-up as well, because a guest called "Owner" would
        # still be a lie with the suffix on.
        return {"role": "guest", "guest_id": guest.get("guest_id"),
                "label": f"{str(guest.get('name') or 'Guest')} (guest)"}
    if admin_session.session(request.cookies.get(admin_session.COOKIE)) is not None:
        return {"role": "owner", "label": "Owner"}
    if request_is_loopback(request):
        return {"role": "owner", "label": "This Mac"}
    from .api import caller_hint

    return {"role": "key", "label": caller_hint(request) or "Story Studio"}


def require_owner_console_for(what: str):
    """The owner's own Gateway app window and nothing else: not the key, a browser session or loopback alone.

    Checked on top of `require_admin` for actions that cannot be undone or that are owner
    information (a permanent Trash delete, the operator keys). `what` is the refused action, so
    the sentence names what the caller was trying to do rather than whatever route registered
    this guard first — the operator-key routes were telling people a Trash delete had failed.
    The proof is the per-launch secret only the app holds (`admin_session.OWNER_HEADER`).
    """
    def dependency(request: Request) -> None:
        if not (request_is_loopback(request)
                and admin_session.owner_console(request.headers.get(admin_session.OWNER_HEADER))):
            raise AdminError(403, f"{what} works only from the Gateway app on its own Mac. "
                                  "If the app did not start this gateway, restart it from the app.")
    return dependency


require_owner_console = require_owner_console_for(
    "Permanent delete (Fleet > Machines > … > Trash…)")


def require_maintenance(
    request: Request,
    authorization: str | None = Header(default=None),
    x_hub_token: str | None = Header(default=None, alias="X-Hub-Token"),
) -> None:
    """The Launcher's hold token only — no owner fallback, no ambient loopback trust.

    The maintenance drain route is safety-critical: an unauthenticated or mis-scoped caller
    must never be able to pause dispatch. This guard accepts ONLY a valid hold-token verified
    by reading the Launcher's 0600 file per request. It refuses worker keys, guest credentials,
    cookies, query parameters, Origin headers, forwarded headers, non-loopback peers and
    conflicting/malformed tokens BEFORE any side effect. There is no owner-key or session
    fallback: an invalid scoped attempt cannot become valid through another credential path.
    """
    _refuse_worker_key(authorization)
    if bearer_guest(request) is not None:
        raise AdminError(403, "A guest account may only use the Create page.",
                         "GUEST_NOT_ALLOWED")
    identity = admin_session.session(request.cookies.get(admin_session.COOKIE))
    if identity is not None and identity.get("role") == "guest":
        raise AdminError(403, "A guest account may only use the Create page.",
                         "GUEST_NOT_ALLOWED")
    if maintenance.verify(authorization, x_hub_token, request):
        return
    raise AdminError(
        401,
        "Maintenance requires a valid Launcher hold token.",
        "MAINTENANCE_UNAUTHORIZED",
    )


# FastAPI needs the exception registered on the app, so the router returns a
# plain JSONResponse from handlers that can fail instead of raising a custom type.
def _error(status: int, detail: str, code: str | None = None) -> JSONResponse:
    """A refusal the console can act on.

    `code` is carried through where there is one, because the console and Story
    Studio must read the same vocabulary for the same refusal — a 404 that says
    `MODEL_NOT_FOUND` on `/v1` and nothing on `/admin` is one fact spelled two ways,
    and the caller that has to branch on it is the one that gets less.
    """
    body: dict[str, Any] = {"detail": detail}
    if code:
        body["code"] = code
    return JSONResponse(status_code=status, content=body)


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------
@router.get("/api/whats-new", dependencies=[Depends(require_admin)])
def whats_new() -> dict[str, Any]:
    from . import __version__

    path = Path(__file__).resolve().parent.parent / "CHANGELOG.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AdminError(503, "This build's CHANGELOG.md is missing.") from exc
    sections = re.split(r"^## ", text, flags=re.MULTILINE)
    section = next((part for part in sections[1:]
                    if part.splitlines()[0].startswith(__version__ + " — ")), None)
    if section is None:
        raise AdminError(503, f"CHANGELOG.md has no notes for version {__version__}.")
    return {"version": __version__, "release": section.splitlines()[0],
            "changes": [line[2:].strip() for line in section.splitlines()[1:]
                        if line.startswith("- ")]}


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def admin_ui(request: Request) -> HTMLResponse:
    # The page holds no secrets — every figure on it comes from `/admin/api`, which
    # authenticates on its own — so this Mac (the app's window) always gets it. A
    # browser elsewhere signs in first, so it lands on a page that works.
    token = request.cookies.get(admin_session.COOKIE)
    identity = admin_session.session(token)
    signed_in = identity is not None
    if not (request_is_loopback(request) or signed_in):
        return _login_page()
    if not _UI_PATH.exists():
        return HTMLResponse("<h1>Gateway Studio KH</h1><p>Admin UI file is missing.</p>", status_code=500)
    # **`no-store`, because the page is read from disk on every request and a cached
    # copy is a UI that cannot be seen to have changed.** The app hosts this in a
    # WKWebView, so without it a reload after an edit can serve the previous page and
    # a fix looks like it did not apply — which is exactly how a styling change gets
    # reported as broken twice.
    html = _UI_PATH.read_text(encoding="utf-8")
    if identity is not None and identity.get("role") == "guest":
        # The page draws itself from this. It hides the owner's views so a guest is not shown
        # doors that will refuse them — but **the refusal is server-side**, in `require_admin`
        # and the `/admin` middleware; this only keeps the page honest about what it offers.
        guest = admin_session.get_guest(str(identity.get("guest_id") or "")) or {}
        html = html.replace(
            "</head>",
            "<script>window.__GATEWAY_GUEST__ = "
            + json.dumps({"name": identity.get("name") or "",
                          "paid_allowed": bool(guest.get("paid_allowed"))})
            + ";</script></head>",
            1,
        )
    page = HTMLResponse(html, headers={"Cache-Control": "no-store, must-revalidate"})
    if signed_in:
        _set_session_cookie(page, token)  # sliding: 30 days from the last visit
    return page


# ---------------------------------------------------------------------------
# Browser sign-in (password set in the app, or the gateway key)
# ---------------------------------------------------------------------------
_LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Gateway Studio KH — sign in</title>
<style>
  :root { color-scheme: light dark; }
  body { margin: 0; background: Canvas; color: CanvasText;
    font: 15px/1.5 -apple-system, BlinkMacSystemFont, system-ui, sans-serif; }
  main { max-width: 380px; margin: 12vh auto 0; padding: 0 16px; }
  h1 { font-size: 26px; font-weight: 600; margin: 0 0 8px; }
  p { color: color-mix(in srgb, CanvasText 60%, Canvas); margin: 0 0 16px; }
  input { width: 100%; box-sizing: border-box; font: inherit; padding: 10px 12px; border-radius: 8px;
    border: 1px solid color-mix(in srgb, CanvasText 20%, Canvas); background: Canvas; color: CanvasText; }
  button { width: 100%; margin-top: 12px; font: inherit; font-weight: 600; padding: 10px; border: 0;
    border-radius: 8px; background: AccentColor; color: AccentColorText; }
  .bad { color: #d70015; }
  @media (prefers-color-scheme: dark) { .bad { color: #ff6961; } }
</style></head>
<body><main>
  <h1>Gateway Studio KH</h1>
  <p>__NOTE__</p>
  __ERROR__
  <form method="post" action="/admin/login">
    <input type="text" name="username" placeholder="Your name — guests only, leave blank if you are the owner" autocomplete="username">
    <input type="password" name="password" placeholder="__PLACEHOLDER__" autocomplete="current-password" autofocus required>
    <button type="submit">Sign In</button>
  </form>
</main></body></html>
"""


def _login_page(error: str = "", status: int = 200) -> HTMLResponse:
    if admin_session.password_set():
        note = "Sign in with the browser password set in the Gateway app."
        placeholder = "Password"
    else:
        # **The key is not a way in here.** It used to be offered as the fallback, and it
        # minted an owner session; it stays a bearer token for API clients.
        note = ("No browser password is set yet. Set one in the Gateway app on the Mac: "
                "Settings, Browser password. The gateway key is a bearer token for API "
                "clients, not a browser password.")
        placeholder = "Password"
    body = (_LOGIN_HTML.replace("__NOTE__", html.escape(note))
            .replace("__PLACEHOLDER__", html.escape(placeholder))
            .replace("__ERROR__", f'<p class="bad">{html.escape(error)}</p>' if error else ""))
    return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def _set_session_cookie(response: Response, token: str) -> None:
    # Not `secure`: the Tailscale address is plain http, where a Secure cookie is never sent back.
    response.set_cookie(admin_session.COOKIE, token, max_age=admin_session.IDLE_SECONDS,
                        httponly=True, samesite="strict", path="/admin")


@router.get("/login", response_class=HTMLResponse)
def admin_login_page() -> HTMLResponse:
    return _login_page()


@router.post("/login")
async def admin_login(request: Request) -> Response:
    from urllib.parse import parse_qs

    if not admin_session.same_origin(request):
        return _login_page("This sign-in did not come from this page. Open it again and retry.", 403)
    address = request.client.host if request.client else "?"
    wait = admin_session.retry_after(address)
    if wait:
        return _login_page(f"Too many attempts. Try again in {wait} seconds.", 429)
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    secret = (form.get("password") or [""])[0]
    name = (form.get("username") or [""])[0].strip()
    if name:
        # **A name means a guest, and only a guest.** The gateway key is not accepted on this
        # path: a guest session must never be minted for a holder of the owner's key, or the
        # name on a job would say "Maria" while the access was the owner's.
        guest = await run_in_threadpool(admin_session.check_guest, name, secret)
        if guest is None:
            admin_session.note_failure(address)
            return _login_page("That name and password do not match a guest account.", 401)
        admin_session.note_success(address)
        response = RedirectResponse("/admin", status_code=303)
        _set_session_cookie(response, admin_session.create_session(
            role="guest", guest_id=str(guest["id"]), name=str(guest["name"])))
        return response
    # **The browser password and nothing else.** This also accepted the gateway key, which
    # minted an *owner* session — and `require_owner` deliberately allows a signed-in browser
    # while refusing the bare key, because Story Studio holds that key. Accepting it here
    # handed the distinction back: any Story client (or any process that read `.env`) could
    # sign in to the console and flip owner-only switches. The key stays a bearer token, which
    # is exactly what it was for (review 2026-10-29).
    if not admin_session.password_set():
        return _login_page(
            "No browser password is set, so there is nothing to sign in with. Set one in the "
            "Gateway app on its own Mac: Settings, Browser password. The gateway key is a "
            "bearer token for API clients, not a browser password.", 403)
    ok = await run_in_threadpool(admin_session.check_password, secret)
    if not ok:
        admin_session.note_failure(address)
        return _login_page("That is not the password.", 401)
    admin_session.note_success(address)
    response = RedirectResponse("/admin", status_code=303)
    _set_session_cookie(response, admin_session.create_session())
    return response


@router.post("/logout")
def admin_logout(request: Request) -> Response:
    if not admin_session.same_origin(request):
        return _error(403, "Cross-site request refused.")
    admin_session.end_session(request.cookies.get(admin_session.COOKIE))
    response = JSONResponse({"signed_out": True})
    response.delete_cookie(admin_session.COOKIE, path="/admin")
    return response


@router.get("/api/settings/browser-password", dependencies=[Depends(require_admin)])
def get_browser_password() -> dict[str, Any]:
    return {"set": admin_session.password_set(), "min_length": admin_session.MIN_LENGTH}


@router.put("/api/settings/browser-password", dependencies=[Depends(require_local_app)])
async def set_browser_password(payload: dict[str, Any]) -> Any:
    """Set or replace it. Every signed-in browser is signed out."""
    try:
        await run_in_threadpool(admin_session.set_password, payload.get("password"))
    except ValueError as exc:
        return _error(422, str(exc), "BROWSER_PASSWORD_REFUSED")
    return {"set": True, "min_length": admin_session.MIN_LENGTH}


@router.delete("/api/settings/browser-password", dependencies=[Depends(require_local_app)])
def remove_browser_password() -> dict[str, Any]:
    admin_session.remove_password()
    return {"set": False, "min_length": admin_session.MIN_LENGTH}


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
@router.post("/api/maintenance/drain", dependencies=[Depends(require_maintenance)])
def maintenance_drain(timeout_s: float = 20.0, pause_s: float = 120.0) -> dict[str, Any]:
    """Prepare a restart: take no new work, wait for in-flight sends, say when a restart is safe.

    `safe` means a restart now holds nothing: every running job has an id the next start resumes.
    Queued jobs stay queued. Dispatch resumes by itself after `pause_s`, so an install that aborts
    never leaves the queue paused, or at once on `DELETE`."""
    timeout_s, pause_s = maintenance.clamp_drain_params(timeout_s, pause_s)
    left = worker.drain(timeout_s, pause_s=pause_s)
    return {"safe": not left, "unsettled": left, "dispatch_paused_s": pause_s,
            "in_flight": worker.active()}


@router.delete("/api/maintenance/drain", dependencies=[Depends(require_maintenance)])
def maintenance_resume() -> dict[str, Any]:
    worker.resume_dispatch()
    return {"dispatch_paused": worker.dispatch_paused()}


@lru_cache(maxsize=1)
def computer_name() -> str | None:
    """This Mac's Computer Name, read once; `None` when macOS cannot say.

    `scutil` is the only source. A hostname is not the Computer Name the owner
    sees in System Settings, so nothing is substituted for it.
    """
    try:
        result = subprocess.run(
            ["/usr/sbin/scutil", "--get", "ComputerName"],
            capture_output=True, text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return (result.stdout.strip() or None) if result.returncode == 0 else None


@router.get("/api/status", dependencies=[Depends(require_admin)])
def status() -> dict[str, Any]:
    from . import __version__
    return {
        "version": __version__,
        "computer_name": computer_name(),
        "hub": hub_status(),
        # Proof of life for the integration question: did Story Studio call this
        # gateway, when, and did it authenticate?
        "story_studio": story_activity(),
        "models": registry.models.summary(),
        "providers": registry.provider_counts(),
        "jobs_processed": worker.processed,
        "jobs": store.stats(),
        # **Whether a hold is in effect right now.** Only `POST /api/maintenance/drain` — the route
        # guarded by the Launcher's hold-token — pauses dispatch, so `true` here is the Gateway's own
        # proof that the Updater asked for this moment. The app reads it to tell an Updater's stop
        # from a person's: attendance is not authorship (`QuitAuthorship` in `menubar/main.swift`).
        "dispatch_paused": worker.dispatch_paused(),
        "uptime_seconds": int(time.time() - STARTED_AT),
        "catalog": {
            modality: len(catalog.rows(modality))
            for modality in ("chat", "image", "video", "tts", "transcription", "music")
        },
    }


# ---------------------------------------------------------------------------
# Providers that the owner adds himself
#
# **The file already existed; this is the half that was missing.** `providers.local.json` has been
# read at import since the custom-provider support was written, and the console already *reports* an
# entry it could not load. What it never had was a way to write one — so adding a provider meant
# finding a file in Application Support and getting its schema right by hand. The owner asked for
# the other half: *"i think we can allow an add custom option. that would make future providers
# really easy until we can update native support."*
#
# **A new provider needs a restart, and the answer says so rather than pretending otherwise.**
# Definitions are loaded at import — a deliberate trade-off recorded in `definitions.py`, because a
# provider definition selects an adapter and the catalogue must not change shape underneath an
# in-flight job. A form that appeared to add a working provider and left it invisible until the next
# restart would be a control that does nothing, which is the state this project keeps having to fix.
# The route returns `restart_required: true` and the page says it in words.
_CUSTOM_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


def _custom_providers_file() -> Path:
    from .config import CUSTOM_PROVIDERS_PATH
    return CUSTOM_PROVIDERS_PATH


def _read_custom_providers() -> list[dict[str, Any]]:
    """The entries in the file, as written. Never the loaded definitions: an entry that was
    *skipped* is precisely what the operator needs to see, and it has no definition."""
    path = _custom_providers_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    entries = raw.get("providers") if isinstance(raw, dict) else raw
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _write_custom_providers(entries: list[dict[str, Any]]) -> None:
    # Through `write_secret`: the file names which vendors are configured and, for a provider whose
    # key is stored rather than read from the environment, can carry it. Same reasoning as
    # `models_cache.json`, which is owner-only for the same reason.
    from .config import write_secret
    write_secret(_custom_providers_file(), json.dumps({"providers": entries}, indent=2) + "\n")


@router.get("/api/custom-providers", dependencies=[Depends(require_admin)])
def list_custom_providers() -> dict[str, Any]:
    """Providers the owner added, and which of them could not be loaded."""
    from .providers.definitions import IMPLEMENTED_KINDS

    skipped = {row["id"]: row["reason"] for row in definitions.skipped_custom_providers()}
    return {
        "providers": [
            {
                "id": str(entry.get("id") or ""),
                "display_name": str(entry.get("display_name") or entry.get("id") or ""),
                "kind": str(entry.get("kind") or ""),
                "base_url": str(entry.get("base_url") or ""),
                "modalities": list(entry.get("modalities") or ["chat"]),
                # An entry in the file that is not a running provider is the failure this page
                # exists to make visible. `None` means it loaded.
                "skipped_reason": skipped.get(str(entry.get("id") or "")),
            }
            for entry in _read_custom_providers()
        ],
        # What a new entry may declare. From `IMPLEMENTED_KINDS` itself, never a second list: a
        # copy is how `_VALID_KINDS` fell behind and silently dropped `xai`.
        "kinds": sorted(IMPLEMENTED_KINDS),
        "path": str(_custom_providers_file()),
    }


@router.post("/api/custom-providers", dependencies=[Depends(require_admin)])
def add_custom_provider(body: dict[str, Any]) -> dict[str, Any]:
    """Add one provider to `providers.local.json`.

    Refused, with the reason, for every way an entry can be unloadable — so the operator learns now
    rather than after a restart that the provider they just added will not appear.
    """
    from .providers.definitions import IMPLEMENTED_KINDS
    from .fleet import FLEET_PROVIDER_ID, PROVIDER_PREFIX

    provider_id = str(body.get("id") or "").strip().lower()
    if not _CUSTOM_ID_PATTERN.match(provider_id):
        raise AdminError(400, "The id must be 2–64 characters of lower-case letters, digits, dot, dash or underscore, and start with a letter or digit.")
    if provider_id in definitions.PROVIDERS_BY_ID:
        raise AdminError(400, f"'{provider_id}' is already a built-in provider. Choose another id.")
    if provider_id == FLEET_PROVIDER_ID:
        raise AdminError(400, f"'{provider_id}' is reserved — it is the namespace every Studio Hub location's models are published under.")
    kind = str(body.get("kind") or "").strip()
    if kind not in IMPLEMENTED_KINDS:
        # Named, and naming what *is* possible: the loader skips an unknown kind in silence, which
        # reads as "my file did not load" rather than "nothing can run that kind".
        raise AdminError(400, f"'{kind}' is not a kind this gateway can run. Choose one of: {', '.join(sorted(IMPLEMENTED_KINDS))}.")
    if kind != "studio_hub" and provider_id.startswith(PROVIDER_PREFIX):
        raise AdminError(400, f"An id starting with '{PROVIDER_PREFIX}' is treated as a Studio Hub location. Use another id, or the 'studio_hub' kind.")
    base_url = str(body.get("base_url") or "").strip()
    if not base_url.startswith(("http://", "https://")):
        raise AdminError(400, "The base URL must start with http:// or https://")
    modalities = [str(m).strip() for m in (body.get("modalities") or ["chat"]) if str(m).strip()]
    if not modalities:
        raise AdminError(400, "Choose at least one operation this provider serves.")
    key_env = str(body.get("key_env_var") or "").strip() or f"CUSTOM_{provider_id.upper().replace('-', '_')}_KEY"

    entries = _read_custom_providers()
    if any(str(e.get("id") or "").strip().lower() == provider_id for e in entries):
        raise AdminError(400, f"'{provider_id}' is already in {_custom_providers_file().name}.")
    entries.append({
        "id": provider_id,
        "display_name": str(body.get("display_name") or provider_id).strip(),
        "category": "custom",
        "kind": kind,
        "base_url": base_url,
        "modalities": modalities,
        "discovery": str(body.get("discovery") or "openai_models"),
        "description": str(body.get("description") or "Added by the operator.").strip(),
        "credential_fields": ([{"key": "api_key", "label": "API key", "env_var": key_env}]
                              if body.get("needs_key", True) else []),
    })
    _write_custom_providers(entries)
    return {
        "added": provider_id,
        # Stated, not implied. See the note above this route.
        "restart_required": True,
        "note": f"Added to {_custom_providers_file().name}. Restart the gateway to use it — providers are read when it starts.",
    }


@router.delete("/api/custom-providers/{provider_id}", dependencies=[Depends(require_admin)])
def remove_custom_provider(provider_id: str) -> dict[str, Any]:
    """Remove one, and say if it was not there — the file is the authority, not this process."""
    entries = _read_custom_providers()
    kept = [e for e in entries if str(e.get("id") or "").strip().lower() != provider_id.strip().lower()]
    if len(kept) == len(entries):
        raise AdminError(404, f"'{provider_id}' is not in {_custom_providers_file().name}.")
    _write_custom_providers(kept)
    return {"removed": provider_id, "restart_required": True,
            "note": "Removed. Restart the gateway for it to stop being offered."}


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Model pools
# ---------------------------------------------------------------------------
# A pool is one name for several of this gateway's own models, tried in order.
# It is what a caller saves when it wants "whichever free lane still works"
# rather than one vendor.
#
# **Edits are live, and that is the point.** A custom provider is read when the
# process starts, so adding one answers `restart_required: true`; a pool is read
# from its file by `pools.definition()` on every catalogue build, so a pool the
# owner just wrote is pickable without a restart. Answering "restart" here out of
# symmetry would be false, and a control that appears to do nothing is the
# failure this codebase keeps paying for.
@router.get("/api/pools", dependencies=[Depends(require_admin)])
def list_pools() -> dict[str, Any]:
    """Every pool, with whether each member still resolves."""
    from . import pools

    return {
        "pools": pools.describe_all(),
        "provider_id": pools.POOL_PROVIDER_ID,
        "path": str(pools.POOLS_PATH),
        # What a caller sends back to use one.
        "namespace": f"{pools.POOL_PROVIDER_ID}::",
    }


@router.post("/api/pools", dependencies=[Depends(require_admin)])
def create_pool(body: dict[str, Any]) -> Any:
    from . import pools

    try:
        pool = pools.create(
            str(body.get("name") or ""),
            [str(m) for m in (body.get("members") or [])],
            display_name=str(body.get("display_name") or ""),
            description=str(body.get("description") or ""),
            routing_policy=str(body.get("routing_policy") or ""),
            modality=str(body.get("modality") or "chat"),
            tier_models=body.get("tier_models") if isinstance(body.get("tier_models"), dict) else None,
        )
    except ValueError as exc:
        raise AdminError(422, str(exc)) from exc
    if pool.get("modality") == "image":
        _sync_image_models_soon()
    return {
        "created": pool["name"],
        "pool": pools.describe(pool["name"]),
        "restart_required": False,
    }


def _sync_image_models_soon() -> None:
    """Send the per-Mac image models now, off the request thread (the refresher retries anyway)."""
    import threading
    from . import image_assignment

    threading.Thread(target=lambda: _quietly(image_assignment.sync), name="image-assignment-sync",
                     daemon=True).start()


def _quietly(work: Any) -> None:
    try:
        work()
    except Exception:  # noqa: BLE001 - the next fleet refresh sends it again
        pass


@router.get("/api/image-assignments", dependencies=[Depends(require_admin)])
def image_assignments() -> Any:
    """Every Mac's image-pool model: Auto (by RAM) or pinned, and whether its Hub has it yet."""
    from . import image_assignment

    try:
        return {"machines": image_assignment.view()}
    except RuntimeError as exc:
        raise AdminError(409, str(exc)) from exc


@router.put("/api/image-assignments/{controller_id}/{machine_id}", dependencies=[Depends(require_admin)])
def set_image_assignment(controller_id: str, machine_id: str, body: dict[str, Any]) -> Any:
    """Pin one Mac to an image model (`{"model": "<id>"}`), or return it to Auto (`{"model": null}`)."""
    from . import image_assignment

    if "model" not in body or not (body["model"] is None or (isinstance(body["model"], str) and body["model"].strip())):
        raise AdminError(400, "send model: a model id, or null for Auto")
    try:
        image_assignment.set_override(controller_id, machine_id, body["model"])
    except RuntimeError as exc:
        raise AdminError(409, str(exc)) from exc
    _sync_image_models_soon()
    return {"machines": image_assignment.view()}


@router.patch("/api/pools/{name}", dependencies=[Depends(require_admin)])
def update_pool(name: str, body: dict[str, Any]) -> Any:
    from . import pools

    try:
        pool = pools.update(
            name,
            members=[str(m) for m in body["members"]] if "members" in body else None,
            display_name=str(body["display_name"]) if "display_name" in body else None,
            description=str(body["description"]) if "description" in body else None,
            routing_policy=str(body["routing_policy"]) if "routing_policy" in body else None,
            modality=str(body["modality"]) if "modality" in body else None,
            tier_models=body.get("tier_models") if "tier_models" in body else None,
        )
    except ValueError as exc:
        raise AdminError(422, str(exc)) from exc
    if pool is None:
        raise AdminError(404, f"no pool named '{name}'")
    if pool.get("modality") == "image":
        _sync_image_models_soon()
    return {
        "updated": pool["name"],
        "pool": pools.describe(pool["name"]),
        "restart_required": False,
    }


@router.delete("/api/pools/{name}", dependencies=[Depends(require_admin)])
def delete_pool(name: str) -> Any:
    from . import pools

    if not pools.remove(name):
        raise AdminError(404, f"no pool named '{name}'")
    return {"removed": name, "restart_required": False}


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------
@router.get("/api/providers", dependencies=[Depends(require_admin)])
def list_providers(scope: str | None = None) -> dict[str, Any]:
    """Cloud APIs and local runners are different things and are listed separately.

    `scope=cloud` is the provider console (a key and a model list per vendor);
    `scope=local` is the fleet (a machine, its studios and its running work).
    Both are still providers to the dispatch path — this is about how they are
    managed, not about who can generate.
    """
    items = []
    every = registry.describe_all()
    for described in every:
        if scope and described.get("scope") != scope:
            continue
        definition = registry.definition(described["id"])
        supported, reason = support_status(definition) if definition else (False, "unknown")
        described["generation_supported"] = supported
        described["unsupported_reason"] = reason
        # A provider can be supported *as a kind* and still declare a lane its
        # adapter cannot serve — Google declares six modalities and the adapter
        # serves three. The catalogue already withholds those rows, so the console
        # should be able to say which ones rather than leaving the owner to
        # discover it by enabling a model that never appears.
        described["unserved_modalities"] = (
            sorted(
                m for m in definition.modalities
                if not serves(definition, m)
            )
            if definition
            else []
        )
        # **A free lane is a trade, not just a price.** The console shows this
        # beside the provider so "free" never silently means "your prompts may train
        # someone's model" — the owner has private voices, and this is the one place
        # the difference is visible. `unverified` is published as itself rather than
        # omitted: "nobody has checked" must not render as "safe".
        described["data_use"] = (definition.data_use if definition else "unverified")
        described["free_tier"] = bool(definition.free_tier) if definition else False
        # **What it serves, as a heading the page can group by.** Derived from the
        # definition's own `modalities` — the first lane it serves — so this is not a
        # second list of vendors to keep in step, and it is display only: nothing in
        # dispatch, enablement or discovery reads it.
        #
        # **Filed by the lanes it can *serve*, not the ones it declares.** Kie.ai
        # declares chat and nothing on the gateway can run it (`unserved_modalities`
        # above says so), and a card grouped under "Text & chat" would be grouped by
        # a lane that will never answer. A provider that serves nothing at all falls
        # back to what it declares, so a kind with no adapter is still filed where the
        # owner expects it rather than under "Other".
        declared_modalities = definition.modalities if definition else ()
        served_modalities = (
            [m for m in declared_modalities if serves(definition, m)] if definition else []
        )
        described["service_group"] = definitions.service_group(
            served_modalities or declared_modalities
        )
        described["service_group_label"] = definitions.service_group_label(
            described["service_group"]
        )
        items.append(described)
    # Configured and enabled first: the list is long and the useful rows matter.
    items.sort(key=lambda p: (not p["enabled"], not p["configured"], p["display_name"].lower()))
    # The headings, in a fixed order over the scope-filtered rows — so a group's
    # members are the cards the page actually holds, and a provider in no group would
    # be invisible, which is worse than unsorted.
    groups = definitions.group_by_service(items)
    return {
        "providers": items,
        "service_groups": [dict(group) for group in groups],
        # An entry in `providers.local.json` that was not loaded. The file is
        # hand-written, so a skip is otherwise indistinguishable from "my file did
        # not load": the provider is simply not in the list, and nothing says why.
        "skipped_custom_providers": list(definitions.skipped_custom_providers()),
        "scopes": {
            "cloud": sum(1 for p in every if p.get("scope") == "cloud"),
            "local": sum(1 for p in every if p.get("scope") == "local"),
        },
    }


@router.post("/api/providers/{provider_id}/credentials", dependencies=[Depends(require_admin)])
def set_credentials(provider_id: str, payload: dict[str, Any]) -> Any:
    if registry.definition(provider_id) is None:
        return _error(404, f"unknown provider '{provider_id}'")
    values = payload.get("values")
    if not isinstance(values, dict):
        return _error(422, "expected {'values': {field: value}}")
    registry.set_credentials(provider_id, {str(k): str(v) for k, v in values.items()})
    # No `reload_env()` here any more: `.env` is read live by `config.get`, so
    # there is no snapshot to invalidate and no way for the two readers of one
    # file to disagree about whether an edit had landed.
    described = registry.describe(provider_id)
    # Discovering immediately is what makes "paste key -> models appear" work
    # without a second click.
    if payload.get("discover", True) and described and described["configured"]:
        registry.refresh(provider_id)
    return {"provider": registry.describe(provider_id)}


@router.post("/api/providers/{provider_id}/enabled", dependencies=[Depends(require_admin)])
def set_enabled(provider_id: str, payload: dict[str, Any]) -> Any:
    if registry.definition(provider_id) is None:
        return _error(404, f"unknown provider '{provider_id}'")
    registry.set_enabled(provider_id, bool(payload.get("enabled")))
    return {"provider": registry.describe(provider_id)}


@router.delete("/api/providers/{provider_id}/credentials", dependencies=[Depends(require_admin)])
def clear_credentials(provider_id: str) -> Any:
    if registry.definition(provider_id) is None:
        return _error(404, f"unknown provider '{provider_id}'")
    registry.clear_credentials(provider_id)
    return {"provider": registry.describe(provider_id)}


@router.post("/api/providers/{provider_id}/refresh", dependencies=[Depends(require_admin)])
def refresh_provider(provider_id: str) -> Any:
    if registry.definition(provider_id) is None:
        return _error(404, f"unknown provider '{provider_id}'")
    # Which Hub build is answering, so the manual path records the same baseline
    # the automatic one does. Without it a manual Refresh would be redone by the
    # next refresher pass — one wasted discovery per press, and a cache that
    # cannot say what it describes.
    result = registry.refresh(provider_id, hub_version=fleet.hub_version_for(provider_id) or None)
    return {
        "provider_id": provider_id,
        "discovered": len(result.models),
        "error": result.error,
    }


@router.post("/api/refresh-all", dependencies=[Depends(require_admin)])
def refresh_all() -> dict[str, Any]:
    return {"outcomes": registry.models.refresh_all()}


# ---------------------------------------------------------------------------
# Price research evidence (imported, never fetched: CONTRACT-price-evidence.md)
# ---------------------------------------------------------------------------
@router.get("/api/pricing/evidence", dependencies=[Depends(require_admin)])
def pricing_evidence() -> dict[str, Any]:
    """What is accepted and dropped, and the informational rate-limit tiers per provider."""
    return price_evidence.current()


@router.post("/api/pricing/evidence", dependencies=[Depends(require_admin)])
def import_pricing_evidence(payload: dict[str, Any]) -> Any:
    """Validate and store a research file. Enables, routes and changes nothing else: it only adds
    `provider_page` prices to rows that the provider itself does not price."""
    try:
        result = price_evidence.import_evidence(
            payload,
            lambda pid: {m["model_id"]: m["modality"] for m in registry.models.models_for(pid)},
        )
    except ValueError as exc:
        return _error(422, str(exc))
    catalog.rebuild(force=True)
    return result


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
def _price(definition: Any, model: dict[str, Any]) -> dict[str, Any]:
    """The catalogue's own price fields (`price_source`, `price_usd`, `price_as_of`, and for a
    page price `price_url` + `price_variants`) for one admin model row, so the console shows exactly
    what `/v1/models` publishes. Same call, same arguments as `catalog._story_row`."""
    location = fleet.is_location_provider(definition.id)
    return row_price(
        definition.kind, str(model["modality"]), model.get("raw"),
        None if location else registry.models.cached(definition.id).get("fetched_at"),
        definition.id, str(model["model_id"]),
    )


@router.get("/api/providers/{provider_id}/models", dependencies=[Depends(require_admin)])
def provider_models(provider_id: str) -> Any:
    if registry.definition(provider_id) is None:
        return _error(404, f"unknown provider '{provider_id}'")
    definition = registry.definition(provider_id)
    cached = registry.models.cached(provider_id)
    rows = registry.models.models_for(provider_id, include_disabled=True)
    return {
        # Whether each row could ever reach Story Studio. Without it the console
        # said "live" for models the catalogue silently drops — the same two
        # readers of one rule that `can_publish` exists to keep from drifting.
        #
        # **And why, when it cannot.** A Hub gains lanes on its own schedule, so a
        # model in one this build has no lane for is discovered and withheld —
        # and a tick box that changes nothing, with no sentence beside it, is the
        # "control that does nothing" the console is supposed to have stopped
        # shipping. `withhold_reason` is that sentence, and it is the same function
        # `can_publish` is derived from, so the reason and the verdict cannot part.
        "models": [
            {
                **model,
                "publishable": registry.models.can_publish(definition, model),
                **_price(definition, model),
                # **The reason, from the same function that decides.** It used to
                # fall back to a lane-level sentence and then to a flat "this model
                # cannot be offered", which printed eleven times on this Mac for
                # eleven correctly-withheld models — nine with no files installed,
                # two that are a codec and a tokenizer rather than models. The owner
                # asked why, and the answer was already in the row.
                "withheld_reason": registry.models.withhold_reason(definition, model),
            }
            for model in rows
        ],
        "last_refresh": cached.get("fetched_at"),
        "last_error": cached.get("error"),
        # What this provider listed that discovery could not place at all, by
        # engine. Published beside the models because the *models* list cannot
        # answer it: an unrecognised engine produces no row here, so without this
        # "the Hub has nothing" and "I did not understand what it sent" are the
        # same answer.
        "skipped": list(cached.get("skipped") or []),
    }


@router.post("/api/providers/{provider_id}/models/enabled", dependencies=[Depends(require_admin)])
def set_models_enabled(provider_id: str, payload: dict[str, Any]) -> Any:
    if registry.definition(provider_id) is None:
        return _error(404, f"unknown provider '{provider_id}'")
    model_ids = payload.get("model_ids")
    if not isinstance(model_ids, list):
        return _error(422, "expected {'model_ids': [...], 'enabled': bool}")
    changed = registry.models.set_many(
        provider_id, [str(m) for m in model_ids], bool(payload.get("enabled"))
    )
    return {"changed": changed}


@router.post("/api/providers/{provider_id}/models", dependencies=[Depends(require_admin)])
def add_model(provider_id: str, payload: dict[str, Any]) -> Any:
    """Add a model a provider released but discovery cannot see."""
    definition = registry.definition(provider_id)
    if definition is None:
        return _error(404, f"unknown provider '{provider_id}'")
    model_id = str(payload.get("model_id") or "").strip()
    modality = str(payload.get("modality") or "")
    if not model_id or not modality:
        return _error(422, "expected {'model_id': ..., 'modality': ...}")
    try:
        registry.models.add_user_model(
            provider_id, model_id, str(payload.get("display_name") or model_id), modality
        )
    except ValueError as exc:
        return _error(422, str(exc))
    return {"models": registry.models.models_for(provider_id, include_disabled=True)}


@router.delete("/api/providers/{provider_id}/models/{model_id:path}", dependencies=[Depends(require_admin)])
def remove_model(provider_id: str, model_id: str) -> Any:
    if registry.definition(provider_id) is None:
        return _error(404, f"unknown provider '{provider_id}'")
    registry.models.remove_user_model(provider_id, model_id)
    return {"models": registry.models.models_for(provider_id, include_disabled=True)}


# ---------------------------------------------------------------------------
# Global model browser
#
# Discovery and availability are deliberately separate: a provider publishing
# 300 models should not put 300 rows into Story Studio's picker. These routes
# exist so the owner can search across every provider at once and switch models
# on, rather than opening eighteen panels to do it.
# ---------------------------------------------------------------------------
def _is_free_lane(definition: Any, model_id: str) -> bool:
    """The Models page's Free badge; the rule lives in `pricing.is_free_lane` so the catalogue's
    `chargeable` cannot disagree with it."""
    return pricing.is_free_lane(definition.free_tier, model_id)


def _model_row(
    definition: Any, model: dict[str, Any], provider_enabled: bool, *, location: bool
) -> dict[str, Any]:
    """One row of the model browser, before location merging.

    Every field the page and the API already publish stays exactly as it was —
    this is a presentation change, so nothing is renamed, removed or re-typed.
    The fields a location row adds are additive:

      * `is_location` — whether this row stands for machines rather than a vendor;
      * `locations` — one sub-row per machine, each carrying the `provider_id`
        that addresses **that** Mac's toggle, its own name, enabled state and
        modality (a cloud row publishes `null`, never an invented one-entry list);
      * `locations_enabled` / `locations_total` — the "N of M machines" cell;
      * `provider_ids` — every provider id in the row, which is what the provider
        filter matches and what a bulk action must act on. Without it a merged
        row's bulk action would change one Mac and call the model done.
    """
    model_id = str(model["model_id"])
    return {
        "provider_id": definition.id,
        "provider_name": definition.display_name,
        "provider_enabled": provider_enabled,
        "provider_ids": [definition.id],
        "model_id": model["model_id"],
        "display_name": model["display_name"],
        "modality": model["modality"],
        "source": model["source"],
        "enabled": model["enabled"],
        # **The trade travels with the row.** A free model's privacy
        # stance is its provider's, so the picker shows it without a
        # second lookup, and both facts come from one place so they
        # cannot disagree.
        "free_lane": _is_free_lane(definition, model_id),
        "data_use": definition.data_use,
        "is_location": location,
        "locations": [] if location else None,
        "locations_enabled": (1 if model["enabled"] else 0) if location else None,
        "locations_total": 1 if location else None,
        # **On the Mac whose console this is**, never "somewhere in the fleet": the Models
        # overview answers "what can I run here", and a model only a remote location holds is
        # installed on *a* Mac, not this one (`_finish_location_row` recomputes the merge).
        "installed_local": bool(location and definition.id == fleet.provider_id_for(fleet.LOCAL_ID)),
        **_price(definition, model),
    }


def _merge_location_row(
    merged: dict[str, Any], definition: Any, model: dict[str, Any], provider_enabled: bool
) -> None:
    """Fold one machine's copy of a model into the row it shares with the others."""
    merged["provider_ids"].append(definition.id)
    merged["locations"].append(
        {
            "provider_id": definition.id,
            "provider_name": definition.display_name,
            "provider_enabled": provider_enabled,
            "display_name": model["display_name"],
            "modality": model["modality"],
            "source": model["source"],
            "enabled": model["enabled"],
            "free_lane": _is_free_lane(definition, str(model["model_id"])),
            "data_use": definition.data_use,
        }
    )


def _finish_location_row(merged: dict[str, Any]) -> None:
    """Set the row's own state from its machines, once every machine is in it."""
    machines = merged["locations"]
    merged["locations_total"] = len(machines)
    merged["locations_enabled"] = sum(1 for machine in machines if machine["enabled"])
    # **"Enabled" on a merged row means "offered to Story Studio"**, which is the
    # question the catalogue asks: one machine serving it is enough. The N-of-M
    # cell beside it is where a partially-rolled-out model is visible, and the
    # sub-rows are where it is fixed.
    merged["enabled"] = merged["locations_enabled"] > 0
    merged["provider_enabled"] = any(machine["provider_enabled"] for machine in machines)
    # This Mac first: it is the source of the inherited decisions, so a row whose
    # display name, modality or privacy stance differ between machines reads from
    # the Hub the owner is looking at. Otherwise the first location that reported it.
    primary = next(
        (
            machine
            for machine in machines
            if machine["provider_id"] == fleet.provider_id_for(fleet.LOCAL_ID)
        ),
        machines[0],
    )
    merged["provider_id"] = primary["provider_id"]
    # `Studio Hub`, exactly as Story Studio is told: a location is not a product,
    # and the machines are named in the sub-rows.
    merged["provider_name"] = fleet.FLEET_DISPLAY_NAME
    merged["display_name"] = primary["display_name"]
    merged["modality"] = primary["modality"]
    merged["source"] = primary["source"]
    merged["free_lane"] = any(machine["free_lane"] for machine in machines)
    merged["data_use"] = primary["data_use"]
    merged["installed_local"] = any(
        machine["provider_id"] == fleet.provider_id_for(fleet.LOCAL_ID) for machine in machines)


def _flat_models() -> list[dict[str, Any]]:
    """Every model the console can show, minus the ones that could never run.

    A model whose modality its provider's adapter does not serve is **not listed
    at all**. It could never be published, so offering it as something to tick is
    a control that does nothing — and the owner asked for exactly that to stop
    happening with OpenRouter's two Lyria rows, which its catalogue lists while
    publishing no music request path for them. The cache still holds them, so
    nothing discovered is lost; the console just stops advertising the impossible.

    **A location's models are published once, not once per Mac.** This used to be
    one row per (model, provider), so a model every location ran appeared six
    times with the same name, differing only by a provider name, and nothing said
    it was already running elsewhere — the owner ticked the same model on every
    Mac, one at a time. Every location provider now contributes to **one** merged
    row per (model_id, modality), which names the model once, counts the machines
    that offer it (`locations_enabled` of `locations_total`) and lists each Mac's
    own state beneath it. The namespace is keyed by model **and modality**: a
    group whose rows disagreed about the operation could not be filtered or
    faceted honestly, and the modality is what the operator shops by.

    A cloud provider keeps one row per model. Two vendors offering the same model
    *are* different products, and there is no machine in the question — its
    `locations` is `null`, never a fabricated single-entry list. The two shapes
    share every field the page already read, so filters, facets, sorting and the
    bulk route see one row list either way.
    """
    rows: list[dict[str, Any]] = []
    merged_rows: dict[tuple[str, str], dict[str, Any]] = {}
    for definition in registry.definitions():
        provider_enabled = registry.credentials.is_enabled(definition.id)
        by_location = fleet.is_location_provider(definition.id)
        for model in registry.models.models_for(definition.id, include_disabled=True):
            if not registry.models.can_publish(definition, model):
                continue
            if not by_location:
                rows.append(_model_row(definition, model, provider_enabled, location=False))
                continue
            key = (str(model["model_id"]), str(model["modality"]))
            merged = merged_rows.get(key)
            if merged is None:
                merged = _model_row(definition, model, provider_enabled, location=True)
                merged["locations"] = []
                merged["provider_ids"] = []
                merged_rows[key] = merged
                rows.append(merged)
            _merge_location_row(merged, definition, model, provider_enabled)
    for merged in merged_rows.values():
        _finish_location_row(merged)
    return rows


#: How the browser may order rows. `modality` **is** the operation a model performs —
#: the axis the owner shops by ("LLM, image, video, transcription"), so it sorts as a
#: whole tier rather than a badge to scan. Every key falls through to a stable,
#: human-readable tiebreak so two rows never swap places between refreshes.
_MODEL_SORTS: dict[str, Any] = {
    "modality": lambda r: (r["modality"], r["display_name"].lower(), r["provider_name"].lower()),
    "name": lambda r: (r["display_name"].lower(), r["provider_name"].lower(), r["modality"]),
    "provider": lambda r: (r["provider_name"].lower(), r["modality"], r["display_name"].lower()),
    "status": lambda r: (not r["enabled"], r["modality"], r["display_name"].lower()),
}


def _model_search_text(value: object) -> str:
    """Fold case and make common model-id separators read like spaces."""
    separated = "".join(
        " " if character in "-_/." else character
        for character in str(value).casefold()
    )
    return " ".join(separated.split())


def _filter_models(
    rows: list[dict[str, Any]],
    *,
    q: str | None = None,
    modality: str | None = None,
    provider_id: str | None = None,
    source: str | None = None,
    status: str | None = None,
    lane: str | None = None,
    privacy: str | None = None,
    provider_lane: str | None = None,
    location_id: str | None = None,
    only_enabled: bool = False,
) -> list[dict[str, Any]]:
    """The model browser's one filter, shared by the browse route and the bulk route.

    An unrecognised value for any filter is a no-op rather than a refusal: the
    console sends `""` for "any", and a filter that means "everything" must not be
    the one thing that empties the page. `only_enabled` is the older spelling of
    `status=enabled`, kept because the bulk route's own test and a saved query both
    still speak it.
    """
    if status is None and only_enabled:
        status = "enabled"
    if provider_id:
        if provider_id == fleet.FLEET_PROVIDER_ID:
            # The fleet is **one provider**: every merged row, whichever Mac is primary in it.
            rows = [r for r in rows if r.get("is_location")]
        else:
            # A merged location row belongs to **every** machine in it, so selecting
            # one Mac has to find the model it shares rather than only the rows whose
            # primary provider happens to be that Mac. Cloud rows carry the single id.
            rows = [
                r
                for r in rows
                if provider_id in (r.get("provider_ids") or [r["provider_id"]])
            ]
    if location_id:
        # The **locations** sub-filter: only a merged fleet row can match one Mac.
        rows = [
            r for r in rows
            if location_id in (r.get("provider_ids") or [])
            and (r.get("is_location") or r.get("locations"))
        ]
    if modality:
        rows = [r for r in rows if r["modality"] == modality]
    if source:
        rows = [r for r in rows if r["source"] == source]
    if status == "enabled":
        rows = [r for r in rows if r["enabled"]]
    elif status == "disabled":
        rows = [r for r in rows if not r["enabled"]]
    if lane == "free":
        rows = [r for r in rows if r["free_lane"]]
    elif lane == "paid":
        rows = [r for r in rows if not r["free_lane"]]
    if privacy:
        rows = [r for r in rows if r["data_use"] == privacy]
    if provider_lane == "on":
        rows = [r for r in rows if r["provider_enabled"]]
    elif provider_lane == "off":
        rows = [r for r in rows if not r["provider_enabled"]]
    if q:
        literal = q.strip().casefold()
        needle = _model_search_text(literal)
        if needle:
            rows = [
                r
                for r in rows
                if needle in _model_search_text(r["display_name"])
                or needle in _model_search_text(r["model_id"])
            ]
        elif literal:
            # A query made only of model-id separators normalises to empty. An
            # empty string matches every row, which would turn a bulk `-` search
            # into "all models", so a nonblank empty key matches nothing.
            rows = []
    return rows


def _counts(
    rows: list[dict[str, Any]], value: Any, universe: tuple[str, ...] | list[str] = ()
) -> dict[str, int]:
    """Count a dimension, with every value in `universe` present even at zero.

    A key that is simply absent and a key that is zero are the same thing only if
    the reader already knows the full value set — and the whole point of a facet is
    that the reader does not. So the universe is stated: "no free lanes match this"
    is published as `0`, never as a missing key that renders as an empty chip.
    """
    counts = {str(key): 0 for key in universe}
    for row in rows:
        key = str(value(row))
        counts[key] = counts.get(key, 0) + 1
    return counts


def _model_facets(everything: list[dict[str, Any]], **filters: Any) -> dict[str, Any]:
    """Chip counts for each filter, each computed with *its own* filter removed.

    A facet that counted the set it also filters would read zero for every value
    once one was chosen — the operation chips would tell the owner there is no
    image the moment they look at image. Excluding only the dimension being counted
    keeps every other choice in force, so each number says what picking that chip
    *would* show. A dimension with no active filter is unaffected.
    """

    def subset(exclude: str) -> list[dict[str, Any]]:
        narrowed = {k: v for k, v in filters.items() if k != exclude}
        return _filter_models(everything, **narrowed)

    status_rows = subset("status")
    lane_rows = subset("lane")
    provider_rows = subset("provider_lane")
    return {
        # The operation set is whatever the catalogue actually holds, so a chip that
        # appears is one the console can filter to. Source and privacy are fixed
        # vocabularies, so they keep their shape even when a value matches nothing.
        "modality": _counts(
            subset("modality"), lambda r: r["modality"], sorted({r["modality"] for r in everything})
        ),
        "source": _counts(
            subset("source"), lambda r: r["source"], ("curated", "discovered", "user")
        ),
        "privacy": _counts(
            subset("privacy"), lambda r: r["data_use"], ("non_private", "private", "unverified")
        ),
        "status": {
            "enabled": sum(1 for r in status_rows if r["enabled"]),
            "disabled": sum(1 for r in status_rows if not r["enabled"]),
        },
        "lane": {
            "free": sum(1 for r in lane_rows if r["free_lane"]),
            "paid": sum(1 for r in lane_rows if not r["free_lane"]),
        },
        "provider_lane": {
            "on": sum(1 for r in provider_rows if r["provider_enabled"]),
            "off": sum(1 for r in provider_rows if not r["provider_enabled"]),
        },
    }


@router.get("/api/models", dependencies=[Depends(require_admin)])
def search_models(
    q: str | None = None,
    modality: str | None = None,
    provider_id: str | None = None,
    source: str | None = None,
    status: str | None = None,
    lane: str | None = None,
    privacy: str | None = None,
    provider_lane: str | None = None,
    location_id: str | None = None,
    only_enabled: bool = False,
    sort: str | None = None,
    order: str = "asc",
    limit: int = Query(400, ge=1, le=2000),
) -> dict[str, Any]:
    everything = _flat_models()
    filters: dict[str, Any] = {
        "q": q,
        "modality": modality,
        "provider_id": provider_id,
        "source": source,
        "status": status,
        "lane": lane,
        "privacy": privacy,
        "provider_lane": provider_lane,
        "location_id": location_id,
    }
    matched = _filter_models(everything, only_enabled=only_enabled, **filters)
    # **Sort before slicing, not after.** With more models than one page holds, a
    # client-side sort could only reorder the rows it was given — "sort by operation"
    # would order a page that was chosen without regard to operation. The full match
    # is ordered first, then the page is cut.
    descending = order == "desc"
    if sort in _MODEL_SORTS:
        matched = sorted(matched, key=_MODEL_SORTS[sort], reverse=descending)
    return {
        "models": matched[:limit],
        "matched": len(matched),
        "returned": min(len(matched), limit),
        # **Not `total`.** `/health` publishes `total_models`, which is a different
        # question — models belonging to providers that are switched on, publishable
        # or not — and one word answering two questions is how a reader ends up
        # comparing two numbers that were never about the same set. This one is
        # exactly what the browser can list: every model whose provider and adapter
        # could actually serve it, whether or not it is ticked.
        "listable_total": len(everything),
        "enabled_total": sum(1 for r in everything if r["enabled"]),
        "modalities": sorted({r["modality"] for r in everything}),
        "sources": sorted({r["source"] for r in everything}),
        "privacy_values": sorted({r["data_use"] for r in everything}),
        "providers": _provider_options(everything),
        "locations": _location_options(everything),
        # **The "Your models" dashboard, counted over the whole catalogue** — not over the
        # page's own `limit`, which would make a type's number shrink when another filter
        # narrowed the list. `installed_local` is this Mac; `enabled` is offered to Story.
        "summary": {
            modality: {
                "total": len(rows),
                "enabled": sum(1 for row in rows if row["enabled"]),
                "installed_local": sum(1 for row in rows if row.get("installed_local")),
            }
            for modality, rows in _by_modality(everything).items()
        },
        # Echoed so the page can show what it actually asked for rather than what it
        # meant to ask for — an ignored sort would otherwise look applied.
        "sort": sort if sort in _MODEL_SORTS else None,
        "order": "desc" if descending else "asc",
        "facets": _model_facets(everything, **filters),
    }


def _provider_options(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """The (id, name) pairs the **provider** filter can select.

    **A provider, not a Mac** (0.2.257). This used to offer every machine, so the filter named
    six Macs and no provider, while the owner asked by provider ("ElevenLabs, Anthropic, Hub
    Studio KH (local)"). The fleet is one provider entry — `fleet.FLEET_PROVIDER_ID`, the same
    namespace Story Studio is told — and the Macs are its **locations**, offered by
    `_location_options` below. Enablement still goes to concrete machine ids (`_apply`); the
    filter translating `studio-hub` to its members is the only thing the namespace id does here.
    """
    options: set[tuple[str, str]] = set()
    for row in rows:
        if row.get("is_location"):
            options.add((fleet.FLEET_PROVIDER_ID, "Hub Studio KH (local)"))
        else:
            options.add((str(row["provider_id"]), str(row["provider_name"])))
    return sorted(options)


def _by_modality(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The rows bucketed by operation, in the order each first appears."""
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        out.setdefault(str(row["modality"]), []).append(row)
    return out


def _location_options(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """The Macs a merged fleet row stands for, for the locations sub-filter and Show locations."""
    options: set[tuple[str, str]] = set()
    for row in rows:
        for machine in row.get("locations") or []:
            options.add((str(machine["provider_id"]), str(machine["provider_name"])))
    return sorted(options)


def _apply(
    rows: list[dict[str, Any]], enabled: bool
) -> int:
    by_provider: dict[str, list[str]] = {}
    for row in rows:
        # **Every machine in a merged row.** This read `row["provider_id"]`
        # alone, which for a merged location row is one Mac: a bulk "disable all
        # matching" would have switched the model off on the local Hub, left the
        # other five serving it, and reported the row done — the same "the number
        # in the sentence is not the set acted on" defect the bulk route already
        # paid for once with `only_enabled`.
        members = row.get("provider_ids") or [row["provider_id"]]
        for provider_id in dict.fromkeys(members):
            by_provider.setdefault(provider_id, []).append(row["model_id"])
    changed = 0
    for provider_id, model_ids in by_provider.items():
        # A row can only reach here from `_flat_models`, whose ids are concrete.
        # This guard is for the *other* route into `_apply` — the explicit-items
        # endpoint, which a client can hand any string. `studio-hub` is the
        # published namespace Story Studio reads; it is not a provider, and
        # enablement written under it would never be swept.
        if registry.definition(provider_id) is None:
            continue
        changed += registry.models.set_many(provider_id, model_ids, enabled)
    return changed


@router.post("/api/models/enabled", dependencies=[Depends(require_admin)])
def set_models_enabled(payload: dict[str, Any]) -> Any:
    """Toggle an explicit list of models — what a checkbox click sends."""
    items = payload.get("items")
    if not isinstance(items, list):
        return _error(422, "expected {'items': [{'provider_id','model_id'}], 'enabled': bool}")
    rows = [
        {"provider_id": str(i["provider_id"]), "model_id": str(i["model_id"])}
        for i in items
        if isinstance(i, dict) and i.get("provider_id") and i.get("model_id")
    ]
    changed = _apply(rows, bool(payload.get("enabled")))
    return {"changed": changed, "enabled": bool(payload.get("enabled"))}


@router.post("/api/models/bulk", dependencies=[Depends(require_admin)])
def bulk_models(payload: dict[str, Any]) -> Any:
    """Enable or disable everything matching a filter.

    This is the "search for a family, click once" path: the same filters the
    browser uses, applied server-side so it covers every match rather than only
    the rows the page happened to load.

    **`only_enabled` is honoured**, and it has to be. It was hardcoded off here
    while the page sent it, so with "Enabled only" ticked the button said *"Disable
    all 23 matching"* and the request would have disabled **all 445** OpenRouter
    models — a bulk action doing far more than the sentence the owner agreed to.
    A confirmation that names a number must be the number acted on.

    **An unfiltered call is refused.** With no filter at all this matched every
    model in the catalogue and disabled all 1,624 of them; a single malformed
    request (`{}`) was enough, and it took the whole picker with it. A bulk action
    is only ever meant to act on a *set the owner described* — a search, a
    modality, a provider, or the enabled ones — so one of those has to be present.
    Doing it to everything is still possible, but it has to be said out loud with
    `scope: "all"`, because "I did not say which" and "I said all of them" must
    not look the same. That is the same rule the voice permission follows, and for
    the same reason.
    """
    described = any(
        payload.get(field)
        for field in (
            "q",
            "modality",
            "provider_id",
            "source",
            "status",
            "lane",
            "privacy",
            "provider_lane",
            "only_enabled",
        )
    )
    if not described and payload.get("scope") != "all":
        return _error(
            400,
            "A bulk action has to say which models it means: pass a search, a "
            "modality, a provider, or only_enabled. To act on every model in the "
            "catalogue, pass scope: \"all\".",
        )
    matched = _filter_models(
        _flat_models(),
        q=payload.get("q"),
        modality=payload.get("modality"),
        provider_id=payload.get("provider_id"),
        source=payload.get("source"),
        status=payload.get("status"),
        lane=payload.get("lane"),
        privacy=payload.get("privacy"),
        provider_lane=payload.get("provider_lane"),
        only_enabled=bool(payload.get("only_enabled")),
    )
    enabled = bool(payload.get("enabled"))
    return {"changed": _apply(matched, enabled), "matched": len(matched), "enabled": enabled}


@router.get("/api/settings/retention", dependencies=[Depends(require_admin)])
def get_retention() -> dict[str, Any]:
    """The four limits, and nothing else.

    **Deliberately no `usage` here.** The report walks every artifact and trash file, and
    `_safe_path` resolves each one, so it costs seconds on a real store — measured on this Mac's
    10,350 artifacts and 41,668 trash entries: 3.1 s warm, past 15 s cold, and minutes once walks
    queue behind each other. The limits are one small JSON read. The Settings form *is* the four
    numbers, and while they rode on that walk the app abandoned the read at its ceiling and blanked
    the whole form. The report has its own route so it can be slow alone.
    """
    from . import retention

    return retention.settings()


@router.get("/api/settings/retention/usage", dependencies=[Depends(require_admin)])
def get_retention_usage() -> dict[str, Any]:
    """What is stored now, for the Settings page's "in use" line.

    Slow by nature: it walks the artifact store and the Trash Folder. Read it on its own so a
    caller's own ceiling can be about the walk rather than about the limits beside it.
    """
    from . import retention

    return {"usage": retention.shared_usage()}


@router.put("/api/settings/retention", dependencies=[Depends(require_admin)])
def set_retention(payload: dict[str, Any]) -> Any:
    """Change the limits. Whichever is reached first prunes; the Trash Folder has its own pair.

    The answer is the saved limits alone, for the same reason the read is: a write that answers in
    a second is one the app can report honestly, and this one used to carry the usage walk too.
    """
    from . import retention

    return retention.save(
        max_age_days=payload.get("max_age_days"),
        max_bytes=payload.get("max_bytes"),
        trash_days=payload.get("trash_days"),
        trash_cap_bytes=payload.get("trash_cap_bytes"),
    )


@router.get("/api/settings/telegram", dependencies=[Depends(require_admin)])
def get_telegram() -> dict[str, Any]:
    """The Telegram notification settings. The bot token is never returned: `token_set` says only that one is saved."""
    from .notifier import notifier

    return notifier.public_settings()


@router.put("/api/settings/telegram", dependencies=[Depends(require_admin)])
def set_telegram(payload: dict[str, Any]) -> Any:
    """Change them. A key that is absent is left alone; `bot_token` replaces the token, `clear_token` removes it."""
    from .notifier import SettingsRefused, notifier

    try:
        return notifier.save_settings(payload)
    except SettingsRefused as exc:
        return _error(422, str(exc), "TELEGRAM_SETTINGS_REFUSED")


@router.post("/api/settings/telegram/test", dependencies=[Depends(require_admin)])
def test_telegram(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Send one test message now. `bot_token` / `chat_id` in the body are tried without being saved."""
    from .notifier import notifier

    body = payload or {}
    return notifier.send_test(body.get("bot_token"), body.get("chat_id"))


@router.get("/api/alerts", dependencies=[Depends(require_admin)])
def alerts_view(limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    """What the notifier has open now, and what it recently resolved.

    The same incidents it messages the owner about, read from the same state file, so the Settings
    page's Alerts list is what the notifier acted on rather than a second opinion derived from the
    fleet. Empty until something has been wrong; it is not a log of every check.
    """
    from .notifier import notifier

    return notifier.alerts(limit=limit)


@router.get("/api/settings/fleet-warnings", dependencies=[Depends(require_admin)])
def get_fleet_warnings() -> dict[str, Any]:
    """Which kinds of Fleet warning the owner hid (macOS automatic updates, Time Machine)."""
    return fleet.warnings_setting()


@router.put("/api/settings/fleet-warnings", dependencies=[Depends(require_admin)])
def set_fleet_warnings(payload: dict[str, Any]) -> Any:
    """Replace the hidden list. Disk-space warnings are never hideable: that is a 422."""
    try:
        fleet.set_hidden_warning_kinds(payload.get("hidden"))
    except ValueError as exc:
        return _error(422, str(exc), "WARNING_NOT_HIDEABLE")
    return fleet.warnings_setting()


@router.get("/api/settings/pairing", dependencies=[Depends(require_admin)])
def get_pairing_settings() -> dict[str, Any]:
    """The automatic-pairing switch and where its endpoint file lives. Never the token itself."""
    from . import pairing

    return pairing.status()


@router.put("/api/settings/pairing", dependencies=[Depends(require_local_app)])
def set_pairing_settings(payload: dict[str, Any]) -> Any:
    """Turn the endpoint file and its narrow pairing token on or off. Off removes both."""
    from . import pairing

    if type(payload.get("enabled")) is not bool:
        return _error(422, "enabled must be an explicit boolean", "PAIRING_SETTING_INVALID")
    return pairing.set_enabled(payload["enabled"])


@router.get("/api/settings/fleet-health", dependencies=[Depends(require_admin)])
def get_fleet_health() -> dict[str, Any]:
    """When a Mac counts as *problematic*: drops in 24 h, with the bounds the page draws."""
    return fleet_history.settings()


@router.put("/api/settings/fleet-health", dependencies=[Depends(require_admin)])
def set_fleet_health(payload: dict[str, Any]) -> Any:
    """Change the flapping threshold. A number outside the range is a 422 naming the range."""
    try:
        return fleet_history.set_settings(payload)
    except ValueError as exc:
        return _error(422, str(exc), "FLEET_HEALTH_SETTING_INVALID")


@router.get("/api/settings/fleet-orphans", dependencies=[Depends(require_admin)])
def get_fleet_orphans() -> dict[str, Any]:
    """The two orphan switches, each with the value the owner chose.

    **Both default off** (owner, 2026-10-30). `auto_stop` is a batch no Gateway job names;
    `superseded_stop` is a copy this Gateway itself replaced. An automatic stop is a deliberate
    choice, so a switch is on only when a `true` is saved — which is how the site that asked for
    the cleanup keeps it, and changing the default rewrote no stored file. A saved value wins in
    either direction, neither switch changes the other, and both go through the same
    `orphans.stop_allowed` guard as the Fleet Stop button.
    """
    return orphans.settings()


@router.put("/api/settings/fleet-orphans", dependencies=[Depends(require_admin)])
def set_fleet_orphans(payload: dict[str, Any]) -> Any:
    """The orphan switches, one or both. A value that is not a real boolean is a 422, never a
    coercion, and a key left out keeps what it has — so turning one off cannot quietly move the
    other."""
    try:
        return orphans.set_settings(payload)
    except ValueError as exc:
        return _error(422, str(exc), "FLEET_ORPHANS_SETTING_INVALID")


@router.get("/api/settings/concurrency", dependencies=[Depends(require_admin)])
def get_concurrency() -> dict[str, Any]:
    """How many jobs may run at once — the pool, each lane, and each provider.

    Every row carries the `source` of its number, so the page can say *why* a lane
    is running at one rather than leaving the owner to guess. The provider list is
    seeded from the providers this gateway actually knows about, because a
    provider missing from the settings file is the row that most needs a control.

    Each row also carries its **`scope`** (`cloud` | `local`), taken from the same
    `describe_all()` the rest of this console reads, so the page can draw the two kinds as
    separate tabs. They are governed by different rules — a cloud limit is a number the owner
    chooses, a location's is a cap on what the site reports — and one list mixing them put
    eighteen vendors and six controllers under a single heading.
    """
    from . import concurrency

    from . import catalog

    described = registry.describe_all()
    known = [row["id"] for row in described if row.get("id")]
    scopes = {str(row["id"]): row.get("scope") for row in described if row.get("id")}
    # The lane vocabulary comes from the catalogue's own modality tuple, so a lane the gateway
    # serves cannot be missing from the page and a lane it does not serve cannot appear on it.
    return concurrency.settings_view(known, scopes, lane_names=catalog.MODALITIES)


@router.put("/api/settings/concurrency", dependencies=[Depends(require_admin)])
def set_concurrency(payload: dict[str, Any]) -> Any:
    """Change the ceilings. A key that is absent is left alone, never cleared."""
    from . import concurrency

    try:
        return concurrency.save_settings(payload)
    except concurrency.SettingsRefused as exc:
        return _error(422, exc.message, "SETTINGS_REFUSED")


@router.post("/api/admin/key/rotate", dependencies=[Depends(require_admin)])
def rotate_api_key() -> dict[str, Any]:
    """Replace the Gateway API key, keeping the old one valid for the overlap window.

    The publisher presses this; nothing rotates on its own. The old value keeps working for
    `ROTATION_WINDOW_S` so a Mac that is asleep through the press still works when it wakes, and the
    sentence returned says when it stops — a refusal that lived only in a log would be the silent
    control the owner keeps reporting.
    """
    from .config import ROTATION_WINDOW_S, gateway_api_key_previous, rotate_gateway_api_key

    try:
        result = rotate_gateway_api_key()
    except RuntimeError as problem:
        raise AdminError(409, str(problem), "KEY_ROTATION_UNAVAILABLE")
    previous, until = gateway_api_key_previous()
    return {
        "key": result["key"],
        "previous_works_until": until,
        "window_seconds": ROTATION_WINDOW_S,
        "previous_set": bool(previous),
    }


@router.get("/api/settings/model-limits", dependencies=[Depends(require_admin)])
def get_model_limits() -> dict[str, Any]:
    """The owner's curated model limits: they fill gaps a provider leaves, and never override it."""
    from . import limits

    return {"models": limits.entries(), "path": str(limits.LIMITS_PATH)}


@router.put("/api/settings/model-limits", dependencies=[Depends(require_admin)])
def set_model_limits(payload: dict[str, Any]) -> Any:
    """Set one model's curated limits: `{"model": key, "limits": {field: n | null}}`; no fields removes it."""
    from . import limits

    if not isinstance(payload, dict) or set(payload) - {"model", "limits"} or "model" not in payload:
        return _error(400, "send model and limits", "BAD_MODEL_LIMITS")
    fields = payload.get("limits")
    if fields is not None and not isinstance(fields, dict):
        return _error(400, "limits must be an object", "BAD_MODEL_LIMITS")
    try:
        return {"models": limits.set_entry(str(payload["model"]), fields), "path": str(limits.LIMITS_PATH)}
    except ValueError as exc:
        return _error(422, str(exc), "BAD_MODEL_LIMITS")


@router.get("/api/backup", dependencies=[Depends(require_admin)])
def get_backup() -> dict[str, Any]:
    """What a backup holds, where it goes, and how the last one went."""
    from . import backup

    return backup.status()


@router.get("/api/backup/nightly", dependencies=[Depends(require_admin)])
def get_nightly_backup() -> dict[str, Any]:
    from . import backup

    return backup.nightly_settings_status()


@router.get("/api/backup/nightly/download", dependencies=[Depends(require_admin)])
def download_nightly_backup() -> Any:
    from fastapi.responses import FileResponse
    from . import backup, config

    latest = backup.nightly_settings_status()["latest"]
    if latest is None:
        return _error(404, "No nightly settings archive is available.", "BACKUP_NOT_FOUND")
    path = Path(config.DATA_DIR) / "backups/nightly" / latest["name"]
    return FileResponse(path, media_type="application/gzip", filename=latest["name"])


@router.put("/api/settings/backup", dependencies=[Depends(require_admin)])
def set_backup(payload: dict[str, Any]) -> Any:
    from . import backup

    try:
        backup.save_settings(payload)
    except backup.BackupError as exc:
        return _error(422, str(exc), "BACKUP_SETTINGS_REFUSED")
    return backup.status()


@router.post("/api/backup/run", dependencies=[Depends(require_admin)])
def run_backup() -> Any:
    """Back Up Now. About 180 MB with the Content Packs, so it answers when it is done (seconds)."""
    from . import backup

    try:
        result = backup.run("manual")
    except backup.BackupError as exc:
        return _error(409, str(exc), "BACKUP_BUSY")
    return {"result": result, **backup.status()}


@router.post("/api/backup/inspect", dependencies=[Depends(require_admin)])
def inspect_backup(payload: dict[str, Any]) -> Any:
    """Check a backup file before restoring it: what it holds, when and where it was made."""
    from . import backup

    try:
        return backup.inspect(Path(str(payload.get("path") or "")))
    except backup.BackupError as exc:
        return _error(422, str(exc), "BACKUP_UNREADABLE")


@router.post("/api/backup/restore", dependencies=[Depends(require_admin)])
def restore_backup(payload: dict[str, Any]) -> Any:
    """Restore a checked backup; every file it replaces is moved to _trash first."""
    from . import backup

    try:
        return backup.restore(Path(str(payload.get("path") or "")))
    except backup.BackupError as exc:
        return _error(422, str(exc), "BACKUP_UNREADABLE")
    except OSError as exc:
        return _error(500, f"The restore stopped part way: {exc}", "BACKUP_RESTORE_FAILED")


@router.post("/api/artifacts/prune", dependencies=[Depends(require_admin)])
def prune_artifacts() -> dict[str, Any]:
    """Run the policy now, and report what it did rather than that it ran."""
    from . import retention

    result = retention.prune()
    if result.get("blocked_reason"):
        return _error(503, result["blocked_reason"], "RETENTION_PROTECTION_UNAVAILABLE")
    return {**result, "usage": retention.shared_usage()}


@router.get("/api/artifacts/kept", dependencies=[Depends(require_admin)])
def list_kept_artifacts() -> dict[str, Any]:
    """Every pinned artifact, each saying whether its file is still on disk.

    No `usage` since 0.2.162: the Jobs window polls this every 5 s and never read it, and
    computing it walked the whole artifact store per poll. Settings reads usage from
    `/api/settings/retention`.
    """
    from . import retention

    return {"artifacts": retention.kept()}


@router.post("/api/artifacts/keep", dependencies=[Depends(require_guest_or_admin)])
def set_artifact_kept(request: Request, payload: dict[str, Any]) -> Any:
    """Pin or release one artifact of one job.

    Addressed by **job and asset id**, not by path: a path is an implementation
    detail, and the asset id is exactly the one the job envelope publishes, so the
    control names the thing the owner can see rather than something they cannot.
    """
    from . import retention
    from .runtime import store
    from .store import artifacts_of

    job_id = str(payload.get("job_id") or "")
    asset_id = str(payload.get("asset_id", "0"))
    job = store.get(job_id)
    if job is None or not _guest_owns(request, job):
        return _no_such_job(job_id)
    rows = artifacts_of(job)
    chosen = next((r for r in rows if str(r.get("asset_id")) == asset_id), None)
    if chosen is None:
        return _error(
            404, f"job '{job_id}' has no artifact '{asset_id}'; it has {len(rows)}"
        )
    result = (
        retention.keep(chosen["path"], job_id=job_id, asset_id=asset_id)
        if bool(payload.get("keep", True))
        else retention.unkeep(chosen["path"])
    )
    return {**result, "artifacts": retention.kept(), "usage": retention.shared_usage()}


@router.get(
    "/api/artifacts/{job_id}/outputs/{asset_id}",
    dependencies=[Depends(require_guest_or_admin)],
)
def download_artifact(
    request: Request, job_id: str, asset_id: str, download: bool = Query(default=False)
) -> Any:
    """Serve one artifact's bytes to the console, so preview and Save both work.

    The customer route (`/v1/jobs/…/outputs/…`) wants the Story Studio API key,
    which a browser page does not hold — this is the same bytes behind the door the
    console already authenticates against. `download=1` adds an attachment
    disposition for Save; without it the bytes stay inline, because an attachment
    disposition makes `<img>` and `<audio>` fetch nothing.
    """
    from pathlib import Path

    from .runtime import store
    from .store import artifacts_of

    job = store.get(job_id)
    # **Someone else's file is not yours to fetch.** A guest gets the same "no job" answer
    # they get for an id that never existed, so the refusal cannot be used to discover ids.
    if job is None or not _guest_owns(request, job):
        return _no_such_job(job_id)
    rows = artifacts_of(job)
    chosen = next((r for r in rows if str(r.get("asset_id")) == asset_id), None)
    if chosen is None:
        return _error(
            404, f"job '{job_id}' has no artifact '{asset_id}'; it has {len(rows)}"
        )
    path = Path(str(chosen["path"]))
    headers: dict[str, str] = {}
    if download:
        stem = f"{job.get('modality') or 'artifact'}-{str(job_id)[:8]}-{asset_id}"
        headers["Content-Disposition"] = f'attachment; filename="{stem}{path.suffix}"'
    from .api import stream_file

    try:
        return stream_file(
            path, str(chosen.get("media_type") or "application/octet-stream"), headers
        )
    except FileNotFoundError:
        return _error(410, "the artifact file is gone — it was pruned or removed", "ARTIFACT_GONE")


# ---------------------------------------------------------------------------
# Guests — sharing the Create page without handing over the console.
#
# Every route here is `require_admin`, i.e. owner-only: a guest cannot create, reset, disable
# or remove a guest, and cannot read this list. The account store lives in `admin_session`
# beside the owner's own password (same scrypt parameters, same 0600 file, same file format
# family); removal is a **soft retire** — the record and its history stay and the account can
# never sign in again.
# ---------------------------------------------------------------------------
@router.get("/api/guests", dependencies=[Depends(require_admin)])
def list_guests() -> dict[str, Any]:
    """Every guest, with the one number that says whether they are using it.

    **Spend is reported as not recorded, not as zero.** This gateway keeps no per-job money
    record, so `spend_recorded` is `false` and the page says "not recorded" — a `0` there
    would read as "this guest cost nothing", which nothing here can know.
    """
    counts = store.requested_by_counts()
    rows = []
    for row in admin_session.guests():
        bucket = counts.get(str(row["id"]), {})
        rows.append({
            **row,
            "jobs": int(bucket.get("jobs", 0)),
            "unfinished": int(bucket.get("unfinished", 0)),
            "spend_recorded": False,
            "spend": None,
        })
    return {"guests": rows,
            "password_min_length": admin_session.MIN_LENGTH,
            "spend_recorded": False}


@router.post("/api/guests", dependencies=[Depends(require_admin)])
def create_guest(payload: dict[str, Any]) -> Any:
    try:
        row = admin_session.add_guest(
            str(payload.get("name") or ""), str(payload.get("password") or ""),
            paid_allowed=bool(payload.get("paid_allowed")),
        )
    except ValueError as exc:
        return _error(422, str(exc))
    return {"guest": row, "guests": list_guests()["guests"]}


@router.post("/api/guests/{guest_id}", dependencies=[Depends(require_admin)])
def update_guest(guest_id: str, payload: dict[str, Any]) -> Any:
    """Rename, allow paid models, or disable. Only the fields the body names are touched."""
    try:
        row = admin_session.update_guest(
            guest_id,
            name=None if payload.get("name") is None else str(payload.get("name") or ""),
            paid_allowed=None if "paid_allowed" not in payload else bool(payload.get("paid_allowed")),
            disabled=None if "disabled" not in payload else bool(payload.get("disabled")),
        )
    except KeyError:
        return _error(404, f"no guest '{guest_id}'")
    except ValueError as exc:
        return _error(422, str(exc))
    return {"guest": row, "guests": list_guests()["guests"]}


@router.post("/api/guests/{guest_id}/password", dependencies=[Depends(require_admin)])
def reset_guest_password(guest_id: str, payload: dict[str, Any]) -> Any:
    """A reset signs that guest out everywhere: the session they hold is not the new password's."""
    try:
        row = admin_session.set_guest_password(guest_id, str(payload.get("password") or ""))
    except KeyError:
        return _error(404, f"no guest '{guest_id}'")
    except ValueError as exc:
        return _error(422, str(exc))
    return {"guest": row, "guests": list_guests()["guests"]}


@router.delete("/api/guests/{guest_id}", dependencies=[Depends(require_admin)])
def remove_guest(guest_id: str) -> Any:
    """Remove = retire. The account stops working; the record and its job count stay."""
    try:
        row = admin_session.retire_guest(guest_id)
    except KeyError:
        return _error(404, f"no guest '{guest_id}'")
    return {"guest": row, "guests": list_guests()["guests"]}


@router.post("/api/guests/{guest_id}/key", dependencies=[Depends(require_admin)])
def issue_guest_key(guest_id: str) -> Any:
    """Give this guest **one** API key for an agent. The key is in this answer and nowhere else.

    It is stored as its SHA-256, so it cannot be shown again; issuing another replaces it.
    The guest is not otherwise changed — same free/local gate, same own jobs, same
    "Requested by" — because the key resolves to the guest, it is not a second account.
    """
    try:
        token = admin_session.issue_guest_key(guest_id)
    except KeyError:
        return _error(404, f"no guest '{guest_id}'")
    except ValueError as exc:
        return _error(422, str(exc))
    # **`Cache-Control: no-store`**, because this response is the only copy of the key that
    # will ever exist and a cached page would keep it in a browser history.
    return JSONResponse(
        {"guest": admin_session.get_guest(guest_id), "key": token,
         "guests": list_guests()["guests"],
         "shown_once": "This is the only time the key is shown. Copy it now."},
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/api/guests/{guest_id}/key", dependencies=[Depends(require_admin)])
def revoke_guest_key(guest_id: str) -> Any:
    """Stop the key working. It takes effect on the next request; the guest's account stays."""
    try:
        row = admin_session.revoke_guest_key(guest_id)
    except KeyError:
        return _error(404, f"no guest '{guest_id}'")
    return {"guest": row, "guests": list_guests()["guests"]}


# ---------------------------------------------------------------------------
# Create — the console's own door to generation.
#
# The customer routes under `/v1` need the Story Studio API key, which a browser
# page does not hold, so the console cannot start work through them. These wrap
# **the same `_submit`** the customer routes call rather than a second copy of the
# rules, so resolution, the enablement gate, the idempotency-key cross-modality
# refusal and the modality dispatch all stay in one place: a model the catalogue
# offers is exactly a model this can run, and one it withholds cannot be started
# here either.
# ---------------------------------------------------------------------------

#: The modalities the Create surface can start. Transcription is absent on purpose:
#: it carries a file, so it has its own route rather than a JSON body.
CREATE_MODALITIES = ("chat", "image", "video", "music", "tts")


def _guest_paid_allowed(request: Request) -> bool:
    """Whether this guest may use paid models. The owner and the key always may."""
    guest = guest_identity(request)
    if guest is None:
        return True
    row = admin_session.get_guest(str(guest.get("guest_id") or "")) or {}
    return bool(row.get("paid_allowed"))


def _guest_model_refusal(request: Request, modality: str, model_id: str) -> str | None:
    """The sentence a guest gets for a model they may not use, or `None`.

    **Read from the published row, not from the model's name or provider.** `chargeable` is
    the same field Story Studio prices against, so a guest is offered exactly what the
    anywhere-else answer says is free; an id that is not in the catalogue is left to the
    ordinary resolution refusal, which already names it.
    """
    if _guest_paid_allowed(request):
        return None
    row = next((r for r in catalog.rows(modality) if r.get("id") == model_id), None)
    if row is None or row.get("chargeable") is not True:
        return None
    name = row.get("display_name") or model_id
    return (f"{name} is a paid model. This guest account may use free and local models only; "
            f"the owner can allow paid models for it in Guests.")


def _guest_owns(request: Request, job: dict[str, Any]) -> bool:
    """Is this job the guest's own? The owner's answer is always yes.

    Identity comes from the **stored** `requested_by`, never from anything the client sends.
    """
    guest = guest_identity(request)
    if guest is None:
        return True
    data = requested_by_of(job) or {}
    return data.get("role") == "guest" and data.get("guest_id") == guest.get("guest_id")


def _no_such_job(job_id: str) -> JSONResponse:
    """The same answer for "there is no such job" and "that job is not yours".

    A guest must not be able to learn which job ids exist by the shape of the refusal, so the
    owner's 404 and the guest's refusal are byte-identical.
    """
    return _error(404, f"no job '{job_id}'")



@router.get("/api/create/models", dependencies=[Depends(require_guest_or_admin)])
def create_models(request: Request) -> dict[str, Any]:
    """What Create may pick, per modality — the offered, switched-on catalogue.

    Reuses the published catalogue and its configured/enabled eligibility rule.
    Keep the merged fleet identity and capabilities instead of listing each site.

    **A guest is offered free and local models only** unless the owner allowed paid models
    for that guest. The filter is here and enforced again on submit, because a picker is a
    convenience and the refusal is the rule.
    """
    paid = _guest_paid_allowed(request)
    from . import image_assignment, pools
    from .api import upload_limit_bytes

    wanted = set(CREATE_MODALITIES) | {"transcription"}
    by_modality: dict[str, list[dict[str, Any]]] = {m: [] for m in wanted}
    for modality in wanted:
        metadata = {}
        for definition, model in registry.models.enabled_models(modality):
            provider_id = fleet.publish_id(definition.id)
            compound = f"{provider_id}::{model['model_id']}"
            metadata[compound] = {
                "model_id": model["model_id"], "provider_id": provider_id,
                "provider_name": fleet.FLEET_DISPLAY_NAME if fleet.is_location_provider(definition.id) else definition.display_name,
                "free_lane": _is_free_lane(definition, model["model_id"]), "data_use": definition.data_use,
            }
            if modality == "transcription":
                # **The number the upload door will enforce, published where the file is
                # picked** (§1: a limit that is enforced must also be shown). Read from the same
                # function the route refuses with, so the page and the refusal cannot disagree;
                # a Hub takes 100 MiB and a cloud API 25 MiB, which a constant on either side
                # got wrong in one direction or the other (review 2026-10-29d, finding 4).
                metadata[compound]["upload_limit_bytes"] = upload_limit_bytes(compound)
        if modality == "image":
            for pool in pools.image_pools():
                for member in image_assignment.pool_models(pool):
                    member_metadata = metadata.get(f"studio-hub::{member}")
                    if member_metadata is not None:
                        metadata[f"studio-hub::{pool['name']}"] = {**member_metadata, "model_id": pool["name"]}
                        break
        for row in catalog.rows(modality):
            if row["id"] in metadata:
                if not paid and row.get("chargeable") is True:
                    continue
                by_modality[modality].append({**row, **metadata[row["id"]]})
    for rows in by_modality.values():
        rows.sort(key=lambda m: (m["provider_name"].lower(), m["model_id"]))
    # **Why a lane can be ticked and still empty.** A model switched on at a provider with no
    # key never reaches this list; the page says so instead of "enable one on the Models page",
    # which the owner already did (0.2.257 critic: music was enabled and Create stayed empty).
    not_ready: dict[str, int] = {modality: 0 for modality in wanted}
    not_ready_detail: dict[str, list[dict[str, Any]]] = {modality: [] for modality in wanted}
    for definition in registry.definitions():
        if (registry.credentials.is_configured(definition.id)
                or not registry.credentials.is_enabled(definition.id)):
            continue
        by_modality_names: dict[str, list[str]] = {}
        for model in registry.models.models_for(definition.id, include_disabled=True):
            modality = str(model.get("modality") or "")
            if (modality in not_ready and model.get("enabled")
                    and registry.models.can_publish(definition, model)):
                not_ready[modality] += 1
                by_modality_names.setdefault(modality, []).append(str(model.get("model_id") or ""))
        for modality, names in by_modality_names.items():
            # The page names the provider and the model, not just a count (0.2.257 critic N1).
            not_ready_detail[modality].append({
                "provider": definition.display_name, "provider_id": definition.id,
                "models": names,
            })
    return {
        "by_modality": by_modality,
        "counts": {k: len(v) for k, v in by_modality.items()},
        "not_ready": not_ready,
        "not_ready_detail": not_ready_detail,
        "paid_models": paid,
    }


@router.post("/api/create", dependencies=[Depends(require_guest_or_admin)])
def create_submit(request: Request, payload: dict[str, Any]) -> Any:
    """Queue one generation. Returns the job envelope, which is also how it polls."""
    from .api import GatewayError, _job_envelope, _submit

    modality = str(payload.get("modality") or "")
    if modality not in CREATE_MODALITIES:
        return _error(
            422, f"modality must be one of {', '.join(CREATE_MODALITIES)}"
        )
    model_id = str(payload.get("model_id") or "").strip()
    if not model_id:
        return _error(422, "model_id is required")
    # **The picker is a convenience; this is the rule.** A guest is offered free and local
    # models, and a paid one is refused here even if the field was typed by hand.
    refusal = _guest_model_refusal(request, modality, model_id)
    if refusal:
        return _error(403, refusal, "GUEST_PAID_MODEL")
    params = payload.get("params")
    if not isinstance(params, dict):
        params = {}
    # **No client names an internal field.** A leading `_` marks a key the *Gateway* fills
    # in — a staged upload's path, the staged reference clip, the pool a job was assigned to —
    # and the adapters read several of them straight off disk and send the bytes to a
    # provider. `{"params": {"_reference_path": "/Users/…/.env"}}` was enough to have the
    # Gateway read any file this process can and ship it upstream (review 2026-10-28). Only
    # server code writes these (the transcription route below, `_stage_video_reference`, the
    # image pool), so anything starting with `_` from a client is refused rather than
    # silently dropped: a caller should be told its field did nothing.
    internal = sorted(str(key) for key in params if str(key).startswith("_"))
    if internal:
        return _error(
            422,
            f"{', '.join(internal)} is not a field this page sets; it is the Gateway's own.",
            "INTERNAL_PARAM",
        )
    guest = guest_identity(request)
    if guest and modality == "tts":
        from .voices import resolve
        for field in ("voice_id", "reference_id"):
            value = str(params.get(field) or "")
            if not value:
                continue
            voice = resolve(value)
            if voice is None:
                voice = resolve("studio-hub-local::" + value)
            if voice is None or not _guest_can_see_voice(guest, voice) or (not (voice.raw or {}).get("guest_owner") and not voice_registry().is_enabled(voice)):
                return _error(404, "Voice not found.")
            if (voice.raw or {}).get("guest_owner") and (voice.raw or {}).get("guest_status") != "ready":
                return _error(409, "This voice is not ready: " + str((voice.raw or {}).get("guest_error") or (voice.raw or {}).get("guest_status") or "transcription is pending"))
    # The model id belongs in the params the adapter reads; the console sends the
    # rest of the fields and never has to know which of them a lane wants.
    params = {**params, "model_id": model_id}
    # A key per attempt: the console sends one so a retry after a dropped response
    # reattaches to the job it already made rather than making a second one.
    key = str(payload.get("idempotency_key") or "").strip() or str(uuid4())
    try:
        job, created = _submit(modality, model_id, params, key,
                               requested_by=requested_by(request))
    except GatewayError as exc:
        return _error(exc.status, exc.detail, exc.code)
    return {"created": created, **_job_envelope(job, native=True)}


@router.post("/api/create/transcription", dependencies=[Depends(require_guest_or_admin)])
async def create_transcription(
    request: Request,
    model_id: str = Form(...),
    file: UploadFile = File(...),
    language: str = Form(default=""),
    idempotency_key: str = Form(default=""),
) -> Any:
    """Queue a transcription from an uploaded file.

    The `/v1` lane stages the upload between a quote and a confirm; the console has
    the bytes already, so it stages them once and queues. Both end in the same
    `_submit("transcription", …)` with a `_upload_path`, which is why this is a
    route and not a second implementation.
    """
    from .api import GatewayError, _job_envelope, _submit, upload_limit_bytes
    from .config import ARTIFACT_DIR
    from pathlib import Path

    refusal = _guest_model_refusal(request, "transcription", model_id)
    if refusal:
        return _error(403, refusal, "GUEST_PAID_MODEL")
    # **413, never 402**, and with the number in it: every cloud transcription API
    # on this gateway caps one upload at 25 MB, so a bigger file is refused here
    # rather than staged, queued, and failed after the bytes have travelled.
    limit = upload_limit_bytes(model_id)
    size_text = (f"{limit // (1024 * 1024)} MB" if limit >= 1024 * 1024 else f"{limit} bytes")

    def too_big(size: int | None) -> JSONResponse:
        what = f"{size // (1024 * 1024)} MB" if size else "larger than this model accepts"
        return _error(413, f"That file is {what}; this model accepts {size_text} per request.")

    # **Read against the number, never into memory first.** `await file.read()` held the
    # whole body before the limit was looked at, so a 5 GB POST was a 5 GB allocation and
    # the 413 arrived after it (review 2026-10-28). The declared length is checked before a
    # byte is read, and a body without one (a chunked upload) is streamed and stopped at the
    # limit — never held beyond it.
    # **Compared with the envelope allowed**, because `Content-Length` is the whole multipart
    # body and the limit is the *file's*: the boundary, the part headers and the other fields
    # pushed a file of exactly the published size past it. The file's own size is measured
    # below and decides; this early check only refuses a body that cannot be one file of the
    # limit at all (review 2026-10-29e, finding 4).
    from .api import UPLOAD_ENVELOPE_BYTES

    declared = (request.headers.get("content-length") or "").strip()
    if declared.isdigit() and int(declared) > limit + UPLOAD_ENVELOPE_BYTES:
        return too_big(None)
    content = bytearray()
    while True:
        chunk = await file.read(1 << 20)
        if not chunk:
            break
        content.extend(chunk)
        if len(content) > limit:
            return too_big(None)
    if not content:
        return _error(422, "the uploaded file is empty")
    name = file.filename or "upload.bin"
    upload_dir = Path(str(ARTIFACT_DIR)) / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    staged = upload_dir / f"console-{uuid4().hex}{Path(name).suffix or '.bin'}"
    staged.write_bytes(content)

    key = idempotency_key.strip() or str(uuid4())
    params: dict[str, Any] = {
        "_upload_path": str(staged),
        "_upload_name": name,
        "_upload_type": file.content_type or "application/octet-stream",
    }
    if language.strip():
        params["language"] = language.strip()
    try:
        job, created = _submit("transcription", model_id, params, key,
                               requested_by=requested_by(request))
    except GatewayError as exc:
        return _error(exc.status, exc.detail, exc.code)
    return {"created": created, **_job_envelope(job, native=True)}


@router.post("/api/create/video", dependencies=[Depends(require_guest_or_admin)])
async def create_video_from_image(
    request: Request,
    model_id: str = Form(...),
    file: UploadFile = File(...),
    prompt: str = Form(default=""),
    options: str = Form(default=""),
    idempotency_key: str = Form(default=""),
) -> Any:
    """Queue an **image-to-video** job from an uploaded scene image.

    Image-to-video only: text-to-video is retired, so the image is a required field rather
    than something the Gateway could do without. The console's `_submit` shape is reused —
    the same resolution, enablement gate and idempotency rule as every other submit — and the
    image is staged beside the transcription uploads before queueing, so a job that waits, or
    survives a restart, still carries its own picture (exactly what `/v1/videos/generations`
    does with `_stage_video_reference`).
    """
    import json as _json
    from pathlib import Path

    from . import video_assets
    from .api import GatewayError, _job_envelope, _refuse_when_the_disk_is_low, _submit
    from .config import ARTIFACT_DIR

    refusal = _guest_model_refusal(request, "video", model_id)
    if refusal:
        return _error(403, refusal, "GUEST_PAID_MODEL")
    try:
        extra = _json.loads(options) if options.strip() else {}
    except ValueError:
        return _error(422, "options must be a JSON object, or left empty.")
    if not isinstance(extra, dict):
        return _error(422, "options must be a JSON object, or left empty.")
    internal = sorted(str(key) for key in extra if str(key).startswith("_"))
    if internal:
        return _error(
            422,
            f"{', '.join(internal)} is not a field this page sets; it is the Gateway's own.",
            "INTERNAL_PARAM",
        )
    content = await file.read()
    _refuse_when_the_disk_is_low(len(content))
    if not content:
        return _error(422, "the uploaded scene image is empty")
    if len(content) > video_assets.MAX_SOURCE_IMAGE_BYTES:
        limit_mb = video_assets.MAX_SOURCE_IMAGE_BYTES // (1024 * 1024)
        return _error(413, f"That image is larger than {limit_mb} MB, which is this "
                           f"Gateway's limit per source image.")
    media_type = (file.content_type or "").split(";")[0].strip().lower()
    if media_type not in video_assets.ACCEPTED_MEDIA_TYPES:
        return _error(422, f"Unsupported source image type {media_type or 'unknown'!r}; "
                           f"use one of {', '.join(video_assets.ACCEPTED_MEDIA_TYPES)}.")
    upload_dir = Path(str(ARTIFACT_DIR)) / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    staged = upload_dir / f"console-video-{uuid4().hex}{Path(file.filename or '').suffix or '.png'}"
    staged.write_bytes(content)
    params: dict[str, Any] = {**extra, "model_id": model_id,
                              "_reference_path": str(staged), "_reference_type": media_type}
    if prompt.strip():
        params["prompt"] = prompt.strip()
    key = idempotency_key.strip() or str(uuid4())
    try:
        job, created = _submit("video", model_id, params, key,
                               requested_by=requested_by(request))
    except GatewayError as exc:
        return _error(exc.status, exc.detail, exc.code)
    return {"created": created, **_job_envelope(job, native=True)}


@router.get("/api/create/status/{job_id}", dependencies=[Depends(require_guest_or_admin)])
def create_status(request: Request, job_id: str) -> Any:
    """Poll any modality the console started, through one route.

    A guest sees their own jobs only, and is told the same thing for a job that is not
    theirs as for one that does not exist.
    """
    from .api import _job_envelope

    job = store.get(job_id)
    if job is None or not _guest_owns(request, job):
        return _no_such_job(job_id)
    return {**_job_envelope(job, native=True), "outputs": _admin_outputs(job)}


_DISPATCH_TRACE_GATES = frozenset({
    "admission_refused",
    "batch_cancelled",
    "catalog_missing",
    "execution_lease_expired",
    "faster_machine_preferred",
    "higher_priority_work",
    "item_no_longer_queued",
    "item_temporarily_ineligible",
    "lite_mode_blocked",
    "machine_blocked",
    "machine_disabled",
    "machine_lease_busy",
    "machine_reserved",
    "memory_skip",
    "memory_wait",
    "model_not_cached",
    "model_protected",
    "peer_not_dispatch_ready",
    "remote_local_excluded",
    "revision_evidence_missing",
    "revision_mismatch",
    "routing_excluded",
    "studio_busy",
    "studio_disabled",
    "studio_maintenance",
    "unknown",
    "voice_not_synchronized",
    "worker_not_up",
})
_DISPATCH_TRACE_ID = re.compile(r"^[A-Za-z0-9_.:@-]{1,80}$")
_DISPATCH_TRACE_ROWS = 65
_DISPATCH_TRACE_BYTES = 32 * 1024
_DISPATCH_TRACE_NUMBER_MAX = 10 ** 15
_UPSTREAM_STATES = frozenset({
    "cancel_requested", "cancelled", "complete", "completed", "done", "error",
    "failed", "queued", "running", "succeeded", "uncertain",
})


def _safe_dispatch_trace_id(value: object) -> str:
    text = value if isinstance(value, str) else ""
    return text if _DISPATCH_TRACE_ID.fullmatch(text) else "unknown"


def _safe_dispatch_trace_number(value: object) -> int | float | None:
    if type(value) is int and 0 <= value <= _DISPATCH_TRACE_NUMBER_MAX:
        return value
    if (type(value) is float and math.isfinite(value)
            and 0 <= value <= _DISPATCH_TRACE_NUMBER_MAX):
        return value
    return None


def _bounded_dispatch_trace(value: object) -> dict[str, Any] | None:
    """Project a Hub trace onto the fixed, credential-free admin contract."""
    if not isinstance(value, dict) or value.get("version") != 1:
        return None
    raw_candidates = value.get("candidates")
    raw_queued_items = value.get("queued_items")
    truncated = bool(value.get("truncated"))
    candidates = []
    if isinstance(raw_candidates, list):
        truncated = truncated or len(raw_candidates) > _DISPATCH_TRACE_ROWS
        for row in raw_candidates[:_DISPATCH_TRACE_ROWS]:
            if not isinstance(row, dict):
                truncated = True
                continue
            gate = row.get("gate")
            candidates.append({
                "machine": _safe_dispatch_trace_id(row.get("machine")),
                "studio": _safe_dispatch_trace_id(row.get("studio")),
                "gate": (gate if isinstance(gate, str) and gate in _DISPATCH_TRACE_GATES
                         else "unknown"),
            })
    elif raw_candidates is not None:
        truncated = True
    queued_items = []
    if isinstance(raw_queued_items, list):
        truncated = truncated or len(raw_queued_items) > _DISPATCH_TRACE_ROWS
        for item in raw_queued_items[:_DISPATCH_TRACE_ROWS]:
            safe_item = _safe_dispatch_trace_number(item)
            if type(safe_item) is int:
                queued_items.append(safe_item)
            else:
                truncated = True
    elif raw_queued_items is not None:
        truncated = True
    trace: dict[str, Any] = {
        "version": 1,
        "queued_items": queued_items,
        "candidates": candidates,
        "truncated": truncated,
    }
    blocked_at = _safe_dispatch_trace_number(value.get("blocked_at"))
    if blocked_at is not None:
        trace["blocked_at"] = blocked_at
    elif value.get("blocked_at") is not None:
        trace["truncated"] = True
    selected = value.get("selected")
    if isinstance(selected, dict):
        safe_selected: dict[str, Any] = {
            "machine": _safe_dispatch_trace_id(selected.get("machine")),
            "studio": _safe_dispatch_trace_id(selected.get("studio")),
        }
        selected_at = _safe_dispatch_trace_number(selected.get("at"))
        if selected_at is not None:
            safe_selected["at"] = selected_at
        elif selected.get("at") is not None:
            trace["truncated"] = True
        selected_index = _safe_dispatch_trace_number(selected.get("item_index"))
        if type(selected_index) is int:
            safe_selected["item_index"] = selected_index
        elif selected.get("item_index") is not None:
            trace["truncated"] = True
        trace["selected"] = safe_selected
    elif selected is not None:
        trace["truncated"] = True
    while len(json.dumps(trace, separators=(",", ":")).encode()) > _DISPATCH_TRACE_BYTES and candidates:
        candidates.pop()
        trace["truncated"] = True
    while len(json.dumps(trace, separators=(",", ":")).encode()) > _DISPATCH_TRACE_BYTES and queued_items:
        queued_items.pop()
        trace["truncated"] = True
    if len(json.dumps(trace, separators=(",", ":")).encode()) > _DISPATCH_TRACE_BYTES:
        trace = {"version": 1, "queued_items": [], "candidates": [], "truncated": True}
    return trace


_JOB_STATES = frozenset({"accepted", "queued", "running", "succeeded", "failed", "cancelled"})


def _cancellation_fields(job: dict[str, Any]) -> dict[str, Any] | None:
    """Who stopped this job, why and from where — `None` when it was never cancelled.

    A cancelled row used to say only `state: cancelled`, so Story had nothing to show and a
    retry could not tell a deliberate stop from a failure (0.2.257). The fields are the stored
    record, never inferred from the state.
    """
    if not (job.get("cancelled_at") or job.get("cancel_requested_at")
            or str(job.get("state") or "") == "cancelled"):
        return None
    return {
        "cancelled_by": job.get("cancelled_by"),
        "cancel_reason": job.get("cancel_reason"),
        "cancel_origin": job.get("cancel_origin"),
        "cancelled_at": job.get("cancelled_at"),
        "requested_at": job.get("cancel_requested_at"),
    }


def _dispatch_evidence(job: dict[str, Any]) -> dict[str, Any]:
    """The Gateway's own dispatch decision stored on the job, if any (see `worker._fail`)."""
    raw = job.get("result_json")
    if not isinstance(raw, str):
        return {}
    try:
        result = json.loads(raw)
    except ValueError:
        return {}
    payload = result.get("payload") if isinstance(result, dict) else None
    dispatch = payload.get("dispatch") if isinstance(payload, dict) else None
    return dispatch if isinstance(dispatch, dict) else {}


def _previous_cancellation(job: dict[str, Any]) -> dict[str, Any] | None:
    """The cause of the cancelled job this one replaced (a retry keeps it, 0.2.257)."""
    raw = job.get("previous_cancel_json")
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


@router.get("/api/jobs/{job_id}/upstream", dependencies=[Depends(require_admin)])
def upstream_job_trace(job_id: str) -> Any:
    """Read bounded Hub placement evidence through a stored Gateway job link.

    **A job with no upstream batch still has an answer.** `DISPATCH_NO_ELIGIBLE_MACHINE` and a
    cancellation both happen before any Hub batch exists, and those are exactly the cases Story
    must explain; this used to answer 409 with nothing in it.
    """
    from .adapters import studio_hub
    from .providers.definitions import KIND_STUDIO_HUB

    job = store.get(job_id)
    if job is None:
        return _error(404, "job not found")
    provider_id = str(job.get("provider_id") or "")
    definition = registry.definition(provider_id)
    if definition is None or definition.kind != KIND_STUDIO_HUB:
        return _error(409, "job has no Studio Hub upstream")
    evidence = _dispatch_evidence(job)
    requester = requested_by_of(job) or {}
    common = {
        "job_id": _safe_dispatch_trace_id(job.get("id") or job_id),
        "error_code": job.get("error_code"),
        "error_detail": job.get("error_detail"),
        "failed_at": job.get("finished_at"),
        "origin": (requester.get("label") or job.get("caller") or "gateway"),
        "candidates": evidence.get("candidates") or [],
        "selection": {"selected": evidence.get("selected"),
                      "checked_at": evidence.get("checked_at")},
        "cancellation": _cancellation_fields(job),
        "previous_cancellation": _previous_cancellation(job),
    }
    upstream_id = str(job.get("upstream_job_id") or "")
    if not upstream_id:
        state = str(job.get("state") or "").lower()
        return {
            **common,
            "state": state if state in _JOB_STATES else "unknown",
            "selected_machine": None,
            "dispatch_trace": None,
        }
    values = registry.credentials.resolved(provider_id)
    base_url = str(values.get("base_url") or definition.base_url or "")
    snapshot = studio_hub.batch_snapshot(
        values,
        base_url,
        upstream_id,
        kind=str(job.get("modality") or "image"),
        local=provider_id == fleet.provider_id_for(fleet.LOCAL_ID),
    )
    if snapshot is None:
        return _error(502, "Studio Hub did not answer")
    if not snapshot.get("known"):
        return _error(404, "Studio Hub batch not found")
    summary = snapshot.get("summary")
    trace = _bounded_dispatch_trace(
        summary.get("dispatch_trace") if isinstance(summary, dict) else None
    )
    selected = trace.get("selected") if isinstance(trace, dict) else None
    state = str(snapshot.get("state") or "").lower()
    return {
        **common,
        "state": state if state in _UPSTREAM_STATES else "unknown",
        "selected_machine": selected.get("machine") if isinstance(selected, dict) else None,
        "dispatch_trace": trace,
    }


# ---------------------------------------------------------------------------
# Footage library (M2/M3 inside 0.2.257) — the console's door onto /v1/footage.
#
# The page cannot call `/v1` (it holds no gateway key), so these wrap the same
# functions the customer routes call. The root is **chosen with a picker**: the page
# asks `browse` for directories and posts one of them; no text field takes a path.
# ---------------------------------------------------------------------------

@router.get("/api/footage", dependencies=[Depends(require_admin)])
def footage_overview() -> dict[str, Any]:
    from . import footage_library as footage
    from .stock_sources import describe_all

    root = footage.get_root()
    return {
        "clips": [footage.describe(clip) for clip in footage.list_clips()],
        "quota": footage.quota_status(),
        "sources": describe_all(registry.credentials),
        "root": str(root),
        "default_root": str(footage.default_root()),
        "using_default": root == footage.default_root(),
    }


#: The top of the folder picker. Mounted volumes (the NAS arrives here) and the two
#: places a library realistically lives — never the whole filesystem as a list.
_FOOTAGE_BROWSE_ROOTS = ("/Volumes", "~")


@router.get("/api/footage/browse", dependencies=[Depends(require_admin)])
def footage_browse(path: str | None = None) -> Any:
    """The folder picker's own read: **directories only**, one level at a time.

    No typed paths anywhere (owner, 0.2.257): the page draws what this answers and posts
    a chosen folder back. A path that does not exist or cannot be read is refused with the
    reason, never silently replaced by somewhere else.
    """
    from . import footage_library as footage

    chosen = str(path or "").strip()
    if not chosen:
        places = []
        for top in _FOOTAGE_BROWSE_ROOTS:
            base = Path(top).expanduser()
            if not base.is_dir():
                continue
            if str(base) == str(Path.home()):
                places.append({"name": "Home", "path": str(base)})
                continue
            try:
                places.extend(
                    {"name": item.name, "path": str(item)} for item in sorted(base.iterdir())
                    if item.is_dir() and not item.name.startswith(".")
                )
            except OSError as exc:
                places.append({"name": f"{base} (could not read: {exc.strerror or exc})",
                               "path": str(base)})
        return {"path": "", "parent": None,
                "places": places,
                "current_root": str(footage.get_root())}
    target = Path(chosen).expanduser()
    if not target.is_dir():
        return _error(404, f"Not a folder: {target}")
    entries: list[dict[str, Any]] = []
    try:
        for item in sorted(target.iterdir()):
            if item.name.startswith(".") or not item.is_dir():
                continue
            entries.append({"name": item.name, "path": str(item)})
            if len(entries) >= 200:
                break
    except OSError as exc:
        return _error(403, f"Could not read {target}: {exc.strerror or exc}")
    parent = str(target.parent) if target.parent != target else None
    return {"path": str(target), "parent": parent, "places": entries,
            "current_root": str(footage.get_root())}


@router.post("/api/footage/root", dependencies=[Depends(require_admin)])
def footage_set_root(payload: dict[str, Any]) -> Any:
    """Choose the library's root — a folder the picker offered, never a bare path field."""
    from . import footage_library as footage

    chosen = payload.get("path")
    if not isinstance(chosen, str) or not chosen.strip():
        return _error(422, "Choose a folder for the footage library.")
    try:
        root = footage.set_root(chosen)
    except ValueError as exc:
        return _error(422, str(exc))
    return {"root": str(root)}


@router.post("/api/footage/sources/{source_id}/enable", dependencies=[Depends(require_admin)])
def footage_source_enable(source_id: str, payload: dict[str, Any]) -> Any:
    from .stock_sources import StockSourceError, set_enabled

    try:
        return set_enabled(source_id, bool(payload.get("enabled")), registry.credentials)
    except StockSourceError as exc:
        return _error(exc.status, str(exc), exc.code)
    except ValueError as exc:
        return _error(404, str(exc), "SOURCE_NOT_FOUND")


@router.post("/api/footage/sources/{source_id}/key", dependencies=[Depends(require_admin)])
def footage_source_key(source_id: str, payload: dict[str, Any]) -> Any:
    """Store one stock source's API key. The value is never echoed back."""
    from .providers.credentials import mask
    from .stock_sources import definition as stock_definition

    declared = stock_definition(source_id)
    if declared is None:
        return _error(404, "No such stock source.", "SOURCE_NOT_FOUND")
    value = payload.get(declared.key_field)
    if not isinstance(value, str) or not value.strip():
        return _error(422, f"Enter the {declared.key_label}.")
    try:
        registry.credentials.set_values_for(declared.store_id,
                                            {declared.key_field: value.strip()},
                                            {declared.key_field})
    except ValueError as exc:
        return _error(422, str(exc))
    return {"source": source_id, "saved": True,
            "key_masked": mask(value.strip())}


@router.get("/api/footage/search", dependencies=[Depends(require_admin)])
def footage_search(q: str = "", tag: str | None = None) -> dict[str, Any]:
    """Search the enabled stock connectors and the Gateway's own library."""
    from . import footage_library as footage
    from .stock_sources import all_sources

    results: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    failed = False
    for source in all_sources(registry.credentials):
        if not source.is_available():
            continue
        try:
            results.extend(hit.to_dict() for hit in source.search(q, limit=10))
            reports.append({"id": source.id, "ok": True})
        except Exception as exc:  # noqa: BLE001 - a dead source is reported, not fatal
            failed = True
            reports.append({"id": source.id, "ok": False, "error": str(exc)})
    answer: dict[str, Any] = {
        "results": results,
        "library": [footage.describe(clip) for clip in footage.search_library(q, tag=tag)],
        "sources": reports,
    }
    if failed:
        answer["note"] = ("Could not reach "
                          + ", ".join(r["id"] for r in reports if not r["ok"])
                          + "; the Gateway's own library still answers.")
    return answer


#: A clip id is its sha256, in hex — the same guard the customer route uses, so no path
#: can be built out of a request.
_FOOTAGE_CLIP_ID = re.compile(r"^[0-9a-f]{64}$")


@router.get("/api/footage/file/{sha256}", dependencies=[Depends(require_admin)])
def footage_file(sha256: str) -> Any:
    """Serve one library clip's bytes so the console can play what it lists."""
    from . import footage_library as footage

    if _FOOTAGE_CLIP_ID.fullmatch(sha256.lower()) is None:
        return _error(400, "Not a sha256 clip id.", "INVALID_CLIP_ID")
    path = footage.clip_path(sha256.lower())
    if path is None:
        return _error(404, "No such clip in the library.", "CLIP_NOT_FOUND")
    from .api import stream_file
    return stream_file(path, footage.clip_media_type(path))


@router.post("/api/footage/add", dependencies=[Depends(require_admin)])
def footage_add(payload: dict[str, Any]) -> Any:
    """Fetch one connector clip into the library (licence re-read, commercial-safe only)."""
    from . import footage_library as footage

    source, source_id = payload.get("source"), payload.get("source_id")
    if not source or not source_id:
        return _error(422, "source and source_id are required.")
    try:
        return footage.download_into_library(str(source), str(source_id),
                                             registry.credentials)
    except Exception as exc:  # noqa: BLE001 - the refusal's own status and code travel
        return _error(getattr(exc, "status", 400), str(exc), getattr(exc, "code", None))


@router.post("/api/footage/retire", dependencies=[Depends(require_admin)])
def footage_retire(payload: dict[str, Any]) -> Any:
    """Retire one clip recoverably (moved to `_trash`, never deleted)."""
    from . import footage_library as footage

    sha = str(payload.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        return _error(422, "Not a sha256 clip id.", "INVALID_CLIP_ID")
    try:
        destination = footage.retire(sha)
    except ValueError as exc:
        return _error(404, str(exc), "CLIP_NOT_FOUND")
    return {"retired": sha, "moved_to": str(destination)}


@router.post("/api/footage/generate", dependencies=[Depends(require_admin)])
def footage_generate_admin(payload: dict[str, Any]) -> Any:
    """Free AI stock on the owner's Macs, filed in the library — the console's copy."""
    from .api import _job_envelope, _submit
    from .stock_sources import StockSourceError, assert_free_model, start_generation

    model_id = str(payload.get("model_id") or "")
    try:
        assert_free_model(model_id)
    except StockSourceError as exc:
        return _error(exc.status, str(exc), exc.code)
    params = {key: value for key, value in payload.items()
              if key not in ("model_id", "idempotency_key")}
    try:
        job, _created = _submit("video", model_id, params,
                                str(payload.get("idempotency_key") or uuid4().hex))
    except Exception as exc:  # noqa: BLE001 - GatewayError carries its own status
        return _error(getattr(exc, "status", 400), str(exc), getattr(exc, "code", None))
    start_generation(job["id"], model_id)
    return {**_job_envelope(job, native=True), "footage": {"library": True}}


_REVIEW_NO_STORE = {"Cache-Control": "no-store, private, max-age=0", "Pragma": "no-cache",
                    "X-Content-Type-Options": "nosniff"}


def _review_candidate_source(job_id: str) -> tuple[Any, Any]:
    """The job's protected review locator and its Studio Hub location as stored *now*.

    Read from the locator alone, so a dismissed or archived job still reaches its candidate.
    Nothing here comes from the caller but the job id.
    """
    from .providers.definitions import KIND_STUDIO_HUB

    locator = store.review_locator(job_id)
    if locator is None:
        return None, _error(404, "job has no review candidate")
    provider_id = str(locator["provider_id"])
    definition = registry.definition(provider_id)
    if definition is None or definition.kind != KIND_STUDIO_HUB:
        return None, _error(409, "the job's location is no longer a Studio Hub")
    values = registry.credentials.resolved(provider_id)
    base_url = str(values.get("base_url") or definition.base_url or "")
    local = provider_id == fleet.provider_id_for(fleet.LOCAL_ID)
    return (locator, values, base_url, local), None


@router.get("/api/jobs/{job_id}/review-candidate", dependencies=[Depends(require_admin)])
def job_review_candidate(job_id: str) -> Any:
    """A refused narration section kept for listening: inactive, never delivered or imported."""
    from .adapters import studio_hub

    source, refusal = _review_candidate_source(job_id)
    if refusal is not None:
        return refusal
    locator, values, base_url, local = source
    try:
        receipt = studio_hub.review_candidate_receipt(values, base_url, locator, local=local)
    except studio_hub.ReviewCandidateUnavailable as exc:
        return _error(exc.status, exc.reason)
    return JSONResponse({
        "gateway_job_id": job_id, "provider_id": locator["provider_id"],
        "hub_batch_id": locator["batch_id"], "hub_item_index": locator["item_index"],
        "active": False, "disposition": "review_only", "deliverable": False, "imported": False,
        **{key: receipt.get(key) for key in (
            "worker_job_id", "client_request_id", "section", "settings", "revisions", "quality",
            "audio", "terminal", "captured_at", "published_at", "schema", "receipt_sha256")},
        "audio_url": f"/admin/api/jobs/{job_id}/review-candidate/audio",
    }, headers=_REVIEW_NO_STORE)


@router.get("/api/jobs/{job_id}/review-candidate/audio", dependencies=[Depends(require_admin)])
def job_review_candidate_audio(job_id: str) -> Any:
    """The candidate's WAV for listening, returned only once every byte matched its receipt."""
    from .adapters import studio_hub

    source, refusal = _review_candidate_source(job_id)
    if refusal is not None:
        return refusal
    locator, values, base_url, local = source
    try:
        body = studio_hub.review_candidate_audio(values, base_url, locator, local=local)
    except studio_hub.ReviewCandidateUnavailable as exc:
        return _error(exc.status, exc.reason)
    return Response(content=body, media_type="audio/wav", headers={
        **_REVIEW_NO_STORE, "X-Content-SHA256": locator["pcm_sha256"],
        "Content-Disposition": f'inline; filename="{job_id}-rejected-section.wav"'})


@router.post("/api/create/status/{job_id}/cancel", dependencies=[Depends(require_guest_or_admin)])
def create_cancel(request: Request, job_id: str) -> Any:
    from .api import _job_envelope
    from .worker import cancel_upstream

    job = store.get(job_id)
    if job is None or not _guest_owns(request, job):
        return _no_such_job(job_id)
    store.cancel(job_id, by=requested_by_label(job), origin="console")
    # **Reach the work, not just the row.** This is the route the menu-bar Jobs window and the
    # Create page both call, and it only stamped the cancel locally: a job already dispatched to a
    # Hub kept rendering there while the app said "cancelling". The public `/v1/.../cancel` routes
    # have always asked the Hub (`worker.cancel_upstream`); this one now does the same, with the
    # row as it was before the cancel, as they do (audit 2026-10-01).
    cancel_upstream(job, store)
    return _job_envelope(store.get(job_id), native=True)


@router.post("/api/jobs/{job_id}/discard-uncertain", dependencies=[Depends(require_admin)])
def discard_uncertain_job(job_id: str) -> Any:
    """Abandon an uncertain upstream attempt and release the machine it reserved.

    The controller was allowed to do this from Hub `639fcf9`; before that an
    uncertain item pinned a node's machine until the Hub's own thirty-minute
    sweep. This is the **only** caller of the discard path — it is an explicit
    operator decision, and nothing schedules it.
    """
    from .api import GatewayError, _discard_recovery_hold

    try:
        return _discard_recovery_hold(job_id)
    except GatewayError as exc:
        return _error(exc.status, exc.detail, exc.code)


@router.post("/api/jobs/{job_id}/discard", dependencies=[Depends(require_admin)])
def discard_job(job_id: str, body: dict[str, Any] | None = None) -> Any:
    """End a job for good from the app — a stuck row that is not a recovery hold.

    `cancel` only *requests* for a running job and waits for a worker that may be
    gone (seven Story jobs measured 2026-11-15 at top-level `running` with
    terminal linked Gateway jobs and no way to end them); `discard-uncertain`
    refuses anything that is not a hold. This route ends any live row terminally,
    delegates a hold to the same Hub-discard path, and records who ended it and
    why (`by`/`reason` are optional and recorded when given). Terminal wins: a
    late settlement keeps the verdict rather than reopening the row.
    """
    from .api import GatewayError, _discard_job

    payload = body or {}
    try:
        return _discard_job(
            job_id,
            by=str(payload["by"]) if payload.get("by") else None,
            reason=str(payload["reason"]) if payload.get("reason") else None,
        )
    except GatewayError as exc:
        return _error(exc.status, exc.detail, exc.code)


@router.post("/api/jobs/{job_id}/retry", dependencies=[Depends(require_admin)])
def retry_job(job_id: str, request: Request) -> Any:
    """Queue one finished job again as a new row; a live job is refused with its state.

    Per-job retry (0.2.272): the operator's way to redo one unit without resubmitting a batch.
    The finished row is never reopened — the retry is its own job, billed and counted as one,
    and carries `retry_of` back to the id it came from. The operator is recorded as the new
    job's requester, so re-running a guest's job does not grow that guest's usage.
    """
    from .api import GatewayError, _retry_job

    try:
        return _retry_job(job_id, requested_by=requested_by(request))
    except GatewayError as exc:
        return _error(exc.status, exc.detail, exc.code)


@router.post("/api/jobs/{job_id}/reconcile-hold", dependencies=[Depends(require_admin)])
def reconcile_hold_job(job_id: str) -> Any:
    """Ask the Hub to settle a "Needs recovery" job from its original worker (keeps a finished result).

    Explicit operator action, as `discard-uncertain` is; nothing schedules it. The hold sweep then
    adopts or closes the job from the Hub's answer within a minute.
    """
    from .api import GatewayError, _reconcile_recovery_hold

    try:
        return _reconcile_recovery_hold(job_id)
    except GatewayError as exc:
        return _error(exc.status, exc.detail, exc.code)


@router.post("/api/jobs/clear-failed", dependencies=[Depends(require_admin)])
def clear_failed_jobs(before: float | None = Query(None, ge=0)) -> dict[str, Any]:
    """"Remove Failed From List": hide settled failed jobs (last changed at or before `before`).

    Non-destructive: only `dismissed_at` is written. Rows, totals, analytics, billing and the
    audit trail stay; needs-recovery, running and queued jobs are never touched.
    """
    return {"ok": True, "removed": store.dismiss_failed(before)}


@router.post("/api/jobs/resolve-recovery", dependencies=[Depends(require_admin)])
def resolve_all_recovery(before: float | None = Query(None, ge=0)) -> dict[str, Any]:
    """"Resolve All Needing Recovery": Recover Result where the Hub has it, else Discard/Close."""
    from .api import _resolve_all_recovery_holds

    return _resolve_all_recovery_holds(before)


# ---------------------------------------------------------------------------
# Voices
#
# Every provider models voices differently, so the registry does the unifying
# and these routes just expose it. Library search is live and uncached on
# purpose: ElevenLabs' public library holds tens of thousands of voices and the
# owner wants a handful, so browsing is a query rather than a download.
# ---------------------------------------------------------------------------
def _voice_tag_limits() -> dict[str, int]:
    """The tag limits, published with the voice list so the editor cannot drift."""
    from .voices import MAX_TAGS, TAG_MAX_LENGTH

    return {"max_tags": MAX_TAGS, "max_length": TAG_MAX_LENGTH}


def _guest_can_see_voice(guest: dict, voice: Any) -> bool:
    owner = (voice.raw or {}).get("guest_owner")
    return not owner or owner.get("guest_id") == guest.get("guest_id")


def _voice_attribution(row: dict[str, Any]) -> dict[str, Any]:
    """Who a voice belongs to, and where it can be served — **one row per voice**, always.

    A **local** voice's clip travels with the job, so every enabled Studio Hub location can serve
    it; the Macs are locations inside one provider, `Hub Studio KH (local)`, never separate rows
    (owner, 0.2.257: "with 100 locations the list is still one line per voice"). A provider voice
    belongs to its provider and has no locations — `null`, never an invented one-entry list.
    """
    from .voices import SOURCE_LOCAL

    provider_id = str(row.get("provider_id") or "")
    local = (str(row.get("source") or "") == SOURCE_LOCAL
             or provider_id.startswith(fleet.PROVIDER_PREFIX))
    if local:
        local_id = fleet.provider_id_for(fleet.LOCAL_ID)
        locations = [
            {"provider_id": definition.id,
             "label": ("Hub Studio KH (local) · this Mac" if definition.id == local_id
                      else definition.display_name),
             "enabled": registry.credentials.is_enabled(definition.id)}
            for definition in registry.definitions() if definition.kind == "studio_hub"
        ]
        return {
            "provider": "Hub Studio KH (local)",
            "locations": locations,
            "locations_enabled": sum(1 for item in locations if item["enabled"]),
            "locations_total": len(locations),
        }
    definition = registry.definition(provider_id)
    return {
        "provider": definition.display_name if definition is not None else "provider not recorded",
        "locations": None,
        "locations_enabled": None,
        "locations_total": None,
    }


_VOICE_GENDER_ALIASES = {
    "m": "m",
    "male": "m",
    "f": "f",
    "female": "f",
    "n": "n",
    "neutral": "n",
    "unset": "",
    "none": "",
}


def _filter_and_sort_voices(
    rows: list[dict[str, Any]],
    *,
    q: str | None = None,
    tag: str | None = None,
    language: str | None = None,
    gender: str | None = None,
    only_enabled: bool = False,
    enabled: str | None = None,
    shared: str | None = None,
    sort: str | None = None,
    order: str | None = None,
) -> list[dict[str, Any]]:
    filtered = list(rows)
    if only_enabled:
        filtered = [r for r in filtered if r.get("enabled", True)]
    if enabled is not None and enabled.strip():
        state = enabled.strip().lower()
        if state in {"true", "1", "yes", "enabled", "on"}:
            filtered = [r for r in filtered if r.get("enabled") is True]
        elif state in {"false", "0", "no", "disabled", "off"}:
            filtered = [r for r in filtered if r.get("enabled") is False]
    if tag is not None and tag.strip():
        wanted_tag = tag.strip().casefold()
        filtered = [
            r for r in filtered
            if any(str(t).strip().casefold() == wanted_tag for t in (r.get("tags") or []))
        ]
    if language is not None and language.strip():
        wanted_lang = language.strip().casefold()
        if wanted_lang in {"unset", "none"}:
            filtered = [r for r in filtered if not str(r.get("language") or "").strip()]
        else:
            filtered = [r for r in filtered if str(r.get("language") or "").strip().casefold() == wanted_lang]
    if gender is not None and gender.strip():
        raw_gender = gender.strip().casefold()
        wanted_gender = _VOICE_GENDER_ALIASES.get(raw_gender, raw_gender)
        if wanted_gender == "":
            filtered = [r for r in filtered if not str(r.get("gender") or "").strip()]
        else:
            filtered = [
                r for r in filtered
                if _VOICE_GENDER_ALIASES.get(str(r.get("gender") or "").strip().casefold(),
                                             str(r.get("gender") or "").strip().casefold()) == wanted_gender
            ]
    if shared is not None and shared.strip():
        mode = shared.strip().lower()
        if mode in {"shared", "true", "1", "yes"}:
            filtered = [r for r in filtered if r.get("permission_acknowledged") is True]
        elif mode in {"private", "false", "0", "no"}:
            filtered = [
                r for r in filtered
                if r.get("source") == "local" and r.get("permission_acknowledged") is False
            ]
    if q and q.strip():
        needle = q.strip().lower()
        filtered = [
            r for r in filtered
            if any(
                needle in str(val or "").lower()
                for val in (
                    r.get("display_name"),
                    r.get("description"),
                    r.get("language"),
                    r.get("gender"),
                    r.get("provider"),
                    r.get("source"),
                )
            )
            or any(needle in str(t).lower() for t in (r.get("tags") or []))
        ]

    sort_key = (sort or "").strip().lower()
    if not sort_key:
        return filtered

    order_key = (order or "").strip().lower()
    if order_key not in {"asc", "desc"}:
        order_key = "desc" if sort_key in {"imported_at", "newest", "enabled", "duration"} else "asc"
    descending = order_key == "desc"

    def _name_key(r: dict[str, Any]) -> str:
        return str(r.get("display_name") or "").casefold()

    if sort_key in {"imported_at", "newest", "duration"}:
        field = "duration_seconds" if sort_key == "duration" else "imported_at"

        def _num_val(r: dict[str, Any]) -> tuple[bool, float, str]:
            raw = r.get(field)
            try:
                num = float(raw) if raw is not None else None
            except (TypeError, ValueError):
                num = None
            if num is None:
                return (True, 0.0, _name_key(r))
            return (False, -num if descending else num, _name_key(r))

        return sorted(filtered, key=_num_val)

    if sort_key == "language":
        def _lang_val(r: dict[str, Any]) -> str:
            return str(r.get("language") or "").strip().casefold()

        present = [r for r in filtered if _lang_val(r)]
        absent = [r for r in filtered if not _lang_val(r)]
        present.sort(key=lambda r: (_lang_val(r), _name_key(r)), reverse=descending)
        absent.sort(key=_name_key)
        return present + absent

    if sort_key == "provider":
        filtered.sort(
            key=lambda r: (
                str(r.get("provider") or r.get("provider_id") or "").casefold(),
                _name_key(r),
            ),
            reverse=descending,
        )
        return filtered

    if sort_key == "enabled":
        # Default `desc` puts enabled rows first; `asc` puts disabled rows first.
        def _enabled_val(r: dict[str, Any]) -> tuple[int, str]:
            flag = 1 if r.get("enabled") else 0
            return (-flag if descending else flag, _name_key(r))

        return sorted(filtered, key=_enabled_val)

    if sort_key == "name":
        filtered.sort(key=_name_key, reverse=descending)
        return filtered

    return filtered


@router.get("/api/voices", dependencies=[Depends(require_guest_or_admin)])
def list_voices(
    request: Request,
    provider_id: str | None = None,
    q: str | None = None,
    source: str | None = None,
    only_enabled: bool = False,
    model_id: str | None = None,
    tag: str | None = None,
    language: str | None = None,
    gender: str | None = None,
    enabled: str | None = None,
    shared: str | None = None,
    sort: str | None = None,
    order: str | None = None,
) -> dict[str, Any]:
    """The voice library, or — with `model_id` — the voices one model can actually use.

    **`model_id` is the Create page's question, and it is answered by the same rule the
    customer surface uses.** The page showed every voice in the library for every model,
    so a picker could offer a voice the lane would refuse; `voices_for_model` is the one
    implementation of "which voices match this model" (a local clip against the model's
    own cloning statement, a provider voice against its provider), and asking it here
    keeps the console from answering a different question than `/v1/voices` does.

    The scoped rows are `story_row`-shaped, which is why they carry `display_name` and
    `provider` rather than this route's own field spellings: those are the published
    names, and the console prints the published name.
    """
    from .voices import DESCRIPTION_MAX_LENGTH, tag_suggestions, voices_for_model

    guest = guest_identity(request)
    guest_id = str((guest or {}).get("guest_id") or "")
    if model_id:
        rows = voices_for_model(model_id, guest_id=guest_id) if guest else voices_for_model(model_id)
        if guest:
            own = {v.id: v for v in voice_registry().voices() if _guest_can_see_voice(guest, v)}
            rows = [{**r, **{k: v for k, v in own[r["id"]].as_dict().items()
                              if k in ("guest_owner", "guest_status", "guest_error", "guest_note", "has_preview")}}
                    for r in rows if r["id"] in own]
        rows = _filter_and_sort_voices(
            rows,
            q=q,
            tag=tag,
            language=language,
            gender=gender,
            only_enabled=only_enabled,
            enabled=enabled,
            shared=shared,
            sort=sort,
            order=order,
        )
        discovered = voice_registry().voices(provider_id=provider_id)
        if guest:
            discovered = [v for v in discovered if _guest_can_see_voice(guest, v)]
        languages = sorted({v.language.strip() for v in discovered if v.language.strip()}, key=str.casefold)
        return {
            "voices": rows,
            "matched": len(rows),
            "model_id": model_id,
            # Library-wide figures, labelled as such: the scoped list above is the answer
            # to "for this model", and these are not it.
            "total": len(discovered),
            "enabled": sum(1 for v in discovered if voice_registry().is_enabled(v)),
            "summary": voice_registry().summary() if not guest else {"discovered": len(discovered), "enabled": sum(1 for v in discovered if voice_registry().is_enabled(v))},
            "tag_limits": _voice_tag_limits(),
            "description_max_length": DESCRIPTION_MAX_LENGTH,
            "tag_suggestions": tag_suggestions(discovered),
            "languages": languages,
            "providers": [
                {"id": d.id, "name": d.display_name, "kind": d.kind}
                for d in registry.definitions()
                if d.kind in {"elevenlabs", "fish", "studio_hub"}
            ],
        }

    voices = voice_registry()
    rows = []
    for voice in voices.voices(provider_id=provider_id):
        if guest and not _guest_can_see_voice(guest, voice):
            continue
        data = voice.as_dict()
        rows.append(data | {"enabled": voices.is_enabled(voice)} | _voice_attribution(data))
    if source:
        rows = [r for r in rows if r["source"] == source]
    rows = _filter_and_sort_voices(
        rows,
        q=q,
        tag=tag,
        language=language,
        gender=gender,
        only_enabled=only_enabled,
        enabled=enabled,
        shared=shared,
        sort=sort,
        order=order,
    )

    discovered = voice_registry().voices(provider_id=provider_id)
    if guest:
        discovered = [v for v in discovered if _guest_can_see_voice(guest, v)]
    languages = sorted({v.language.strip() for v in discovered if v.language.strip()}, key=str.casefold)

    return {
        "voices": rows,
        "matched": len(rows),
        "total": len(discovered),
        "enabled": sum(1 for v in discovered if voice_registry().is_enabled(v)),
        "summary": voice_registry().summary() if not guest else {"discovered": len(discovered), "enabled": sum(1 for v in discovered if voice_registry().is_enabled(v))},
        # The editor prints the limits the server enforces, from the same constants.
        "tag_limits": _voice_tag_limits(),
        "description_max_length": DESCRIPTION_MAX_LENGTH,
        "tag_suggestions": tag_suggestions(discovered),
        "languages": languages,
        "providers": [
            {"id": d.id, "name": d.display_name, "kind": d.kind}
            for d in registry.definitions()
            if d.kind in {"elevenlabs", "fish", "studio_hub"}
        ],
    }


@router.get("/api/voices/{voice_id:path}/reference", dependencies=[Depends(require_admin)])
def voice_reference(voice_id: str) -> dict[str, Any]:
    """How one voice's clip stands against every local model that could use it.

    The question this answers is the one the app could not: *will my recording
    actually be used on this model, and if not, what happens instead?* Three
    different things can happen to a clip, and they look identical from the
    outside — it is used whole, the Hub picks a shorter aligned window out of it,
    or the job is refused. Silence about which is what makes a clone sound wrong
    with nothing to point at.

    Every number here is the Hub's own, read from its catalogue; nothing is
    derived from a model name or from a default. Where the Hub states nothing,
    the answer says so rather than guessing a window, because a plausible default
    is exactly what this codebase keeps auditing out.
    """
    from .adapters.studio_hub import segments_text
    from .fleet import publish_id
    from .providers.definitions import KIND_STUDIO_HUB
    from .voices import (
        ID_SEPARATOR,
        reference_contract,
        reference_support,
        resolve,
        voices_for_model,
    )

    voice = resolve(voice_id)
    if voice is None:
        # `_error`, not a raised HTTPException: that is the shape every other
        # route in this module answers with, and `HTTPException` is not imported
        # here at all — raising it was a NameError, which surfaced as a 500 for a
        # voice id that simply does not exist.
        return _error(404, f"no voice {voice_id!r}")

    raw = voice.raw or {}
    # What a clone is actually given: nothing, when the owner turned the words off.
    included = raw.get("include_reference_transcript") is not False
    saved_segments = [s for s in (raw.get("reference_segments") or []) if isinstance(s, dict)]
    segments = saved_segments if included else []
    saved_transcript = str(raw.get("reference_transcript") or "").strip()
    transcript = saved_transcript if included else ""
    duration = raw.get("duration_seconds")
    path = str(raw.get("reference_path") or "")

    # A provider voice — ElevenLabs', Fish's — has **no clip on this Mac at all**;
    # its audio lives with the provider and the provider applies its own rules.
    # Computing a verdict per local model from a clip that does not exist said
    # "used whole" for every one of them: a confident answer to a question nobody
    # asked, and exactly the kind of output the rest of this file exists to avoid.
    if not path and not segments:
        return {
            "voice_id": voice.id,
            "display_name": voice.display_name,
            "clip": {
                "present": False,
                "duration_seconds": duration,
                "speech_seconds": None,
                "segments": 0,
                "has_transcript": bool(transcript),
                "path": "",
            },
            "models": [],
            "note": (
                f"This voice has no reference clip on this Mac. It belongs to "
                f"{voice.provider_id} and is used on that provider's side, which "
                "applies its own rules — reference windows here govern local "
                "voices only."
            ),
        }
    # The Hub trims to speech before it compares against a window, so the span
    # the transcript covers is the honest measure of "will this be cut" — and it
    # is reported next to the clip length rather than instead of it.
    speech_span = None
    if segments:
        try:
            speech_span = round(max(float(s.get("end") or 0) for s in segments)
                                - min(float(s.get("start") or 0) for s in segments), 2)
        except (TypeError, ValueError):
            speech_span = None

    models: list[dict[str, Any]] = []
    for definition, model in registry.models.enabled_models("tts"):
        if definition.kind != KIND_STUDIO_HUB:
            continue
        raw_model = str(model.get("model_id"))
        support = reference_support(definition.id, raw_model)
        contract = reference_contract(definition.id, raw_model)
        maximum = contract.get("maximum_duration_seconds")
        minimum = contract.get("minimum_duration_seconds")
        needs_transcript = str(contract.get("transcript") or "").lower() == "required"

        verdict: str
        warning: str | None = None
        if support is False:
            verdict = "takes no reference clip"
        elif support is None:
            verdict = "limits unverified — the clip is passed through unchanged"
        elif isinstance(minimum, (int, float)) and speech_span is not None and speech_span < minimum:
            verdict = "refused"
            warning = (f"this voice's speech covers {speech_span}s, under this "
                       f"model's {minimum}s floor")
        elif needs_transcript and not transcript:
            verdict = "refused"
            warning = "this model needs a transcript and the voice has none"
        elif isinstance(maximum, (int, float)) and speech_span is not None and speech_span > maximum:
            verdict = f"the Hub picks a shorter aligned window (max {maximum}s)"
        elif isinstance(maximum, (int, float)):
            verdict = f"used whole (under this model's {maximum}s maximum)"
        else:
            verdict = "used whole"

        if not included and support is not False:
            warning = warning or "audio only: the transcript is turned off for this voice"
        elif not segments and support is not False:
            warning = warning or ("no aligned segments: a clip longer than this "
                                  "model's window cannot be cut to match its transcript")
        # The id Story Studio would ask with: locations publish under the maker,
        # so reporting the concrete `studio-hub-<controller>` here would name a
        # provider no picker ever sends. The voice count is asked the same way,
        # through the published id, so it exercises the real lookup path.
        published = f"{publish_id(definition.id)}{ID_SEPARATOR}{raw_model}"
        models.append({
            "model_id": published,
            "display_name": model.get("display_name") or raw_model,
            "support": support,
            "contract": contract,
            "verdict": verdict,
            "warning": warning,
            "voices": len(voices_for_model(published)),
        })

    return {
        "voice_id": voice.id,
        "display_name": voice.display_name,
        "language": voice.language,
        "gender": voice.gender,
        "description": voice.description,
        "clip": {
            "present": True,
            "duration_seconds": duration,
            "speech_seconds": speech_span,
            "segments": len(segments),
            "has_transcript": bool(transcript),
            "path": path,
            "include_reference_transcript": included,
            # The words the owner can edit: their own text, else what the transcriber heard.
            "transcript_text": saved_transcript or segments_text(saved_segments),
        },
        "models": models,
    }


@router.get("/api/voices/library", dependencies=[Depends(require_admin)])
def voice_library(provider_id: str, q: str = "", page: int = 0) -> Any:
    """Live search of a provider's public voice library."""
    definition = registry.definition(provider_id)
    if definition is None:
        return _error(404, f"unknown provider '{provider_id}'")
    if not registry.credentials.is_configured(provider_id):
        return _error(409, f"no API key configured for '{provider_id}'")

    values = registry.credentials.resolved(provider_id)
    voices = search_library(definition, values, q, page)
    known = {v.provider_voice_id for v in voice_registry().voices(provider_id=provider_id)}
    return {
        "provider_id": provider_id,
        "voices": [
            v.as_dict() | {"already_owned": v.provider_voice_id in known, "enabled": False}
            for v in voices
        ],
        "count": len(voices),
        "page": page,
    }


# ponytail: one editable file covers both limits; add a settings screen if owners need one.
GUEST_VOICE_LIMITS = {"max_clip_bytes": 25_000_000, "max_voices": 5}


def guest_voice_limits() -> dict:
    from .config import DATA_DIR
    import json
    try:
        settings = json.loads((DATA_DIR / "guest-voice-limits.json").read_text())
        if not isinstance(settings, dict):
            return dict(GUEST_VOICE_LIMITS)
        from .api import _MAX_UPLOAD_BODY, UPLOAD_ENVELOPE_BYTES
        return {key: min(value, _MAX_UPLOAD_BODY - UPLOAD_ENVELOPE_BYTES) if key == "max_clip_bytes" else value
                for key, default in GUEST_VOICE_LIMITS.items()
                for value in [settings.get(key) if isinstance(settings.get(key), int) and not isinstance(settings.get(key), bool) and settings.get(key) > 0 else default]}
    except (OSError, ValueError):
        return dict(GUEST_VOICE_LIMITS)


@router.get("/api/create/voice-limits", dependencies=[Depends(require_guest_or_admin)])
def create_voice_limits() -> dict:
    return guest_voice_limits()


@router.post("/api/create/voices", dependencies=[Depends(require_guest_or_admin)])
async def create_guest_voice(request: Request) -> Any:
    import tempfile
    import threading
    from . import voice_import
    from .sound_sources import probe_audio

    guest = guest_identity(request)
    if not guest:
        return _error(403, "Sign in as a guest to add your voice here.")
    form = await request.form()
    if len(form.getlist("name")) != 1 or any(len(form.getlist(k)) != 1 for k in ("language", "permission", "file")) or len(form.getlist("transcript")) > 1 or set(form.keys()) - {"transcript"} != {"name", "language", "permission", "file"}:
        await form.close()
        return _error(422, "Only name, language, permission, the words spoken and an audio file are accepted.")
    name, language = str(form.get("name") or "").strip(), str(form.get("language") or "").strip()
    words = str(form.get("transcript") or "").strip()
    if len(words) > 5000:
        await form.close()
        return _error(422, "The words spoken must be 5,000 characters or fewer.")
    upload = form.get("file")
    if (not name or len(name) > 200 or any(c in name for c in "/\\\\") or name.startswith("_")
            or any(ord(c) < 32 for c in name)):
        await form.close()
        return _error(422, "Enter a voice name without a path or control characters.")
    if not voice_import.LANGUAGE_RE.fullmatch(language):
        await form.close()
        return _error(422, "Enter a language code such as km or en.")
    if form.get("permission") != "true":
        await form.close()
        return _error(422, "Confirm that you own this voice or have permission.")
    if not hasattr(upload, "read"):
        await form.close()
        return _error(422, "Choose an audio recording.")
    limits = guest_voice_limits()
    data = await upload.read(limits["max_clip_bytes"] + 1)
    await upload.close()
    if len(data) > limits["max_clip_bytes"]:
        return _error(413, f"The recording exceeds {limits['max_clip_bytes']} bytes.")
    with tempfile.TemporaryDirectory(prefix="gateway-guest-voice-") as directory:
        kind = (".wav" if data[:4] == b"RIFF" and data[8:12] == b"WAVE" else
                ".flac" if data[:4] == b"fLaC" else ".mp3" if data[:3] == b"ID3" or
                (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224) else
                ".m4a" if data[4:8] == b"ftyp" else ".ogg" if data[:4] == b"OggS" else "")
        if not kind:
            return _error(422, "That file is not a readable audio recording.")
        source = Path(directory) / ("upload" + kind)
        source.write_bytes(data)
        probe = probe_audio(source)
        if not probe or not probe.get("channels") or not probe.get("sample_rate"):
            return _error(422, "That file is not a readable audio recording.")
        with voice_import.guest_lock:
            owned = [v for v in voice_import.voices() if (v.get("guest_owner") or {}).get("guest_id") == guest.get("guest_id")]
            if len(owned) >= limits["max_voices"]:
                return _error(409, f"You can add up to {limits['max_voices']} voices. Remove one first.")
            digest = voice_import.clip_digest(source)
            item = {"audio": source, "source": str(source), "digest": digest, "display_name": name,
                    "full_name": name, "language": language, "gender": "", "transcript": "", "slug_id": "",
                    "guest_owner": requested_by(request), "guest_status": "transcribing",
                    "guest_permission": {"who": requested_by(request), "at": time.time()}}
            result = voice_import.import_found([item], [], {str(source): voice_import.KEEP_BOTH})
            if not result["imported"]:
                return _error(409, "This recording could not be added; it may already be in the library.")
            voice_id = result["imported"][0]["id"]
            payload = voice_import._read_catalog()
            entry = next(v for v in payload["voices"] if v.get("id") == voice_id)
            # Whisper cannot read Khmer, and a wrong transcript is worse than none: a Khmer clip
            # with no typed words clones from the sound alone, like the owner's own Khmer voices.
            transcribe = not words and language.lower().split("-")[0] != "km"
            entry.update({"guest_owner": requested_by(request), "guest_status": "transcribing" if transcribe else "ready",
                          "guest_error": None, "guest_permission": {"who": requested_by(request), "at": time.time()},
                          "reference_transcript": words or None, "include_reference_transcript": transcribe or bool(words)})
            voice_import.write_voice_files(entry)
            voice_import._write_catalog(payload)
    if transcribe:
        threading.Thread(target=voice_import.guest_transcribe, args=(voice_id,), daemon=True).start()
    return {"id": "studio-hub-local::" + voice_id, "status": "transcribing" if transcribe else "ready"}


@router.post("/api/create/voices/remove", dependencies=[Depends(require_guest_or_admin)])
def remove_guest_voice(request: Request, payload: dict[str, Any]) -> Any:
    from . import voice_import
    guest = guest_identity(request)
    raw = voice_import.catalogue_id(payload.get("voice_id"))
    with voice_import.guest_lock:
        entry = next((v for v in voice_import.voices() if v.get("id") == raw), None)
        if not guest or not entry or (entry.get("guest_owner") or {}).get("guest_id") != guest.get("guest_id"):
            return _error(404, "Voice not found.")
        try:
            return voice_import.remove(raw)
        except OSError as exc:
            return _error(500, f"Could not move the voice to backups: {exc}")


@router.get("/api/create/voices/{voice_id:path}/preview", dependencies=[Depends(require_guest_or_admin)])
def create_voice_preview(request: Request, voice_id: str) -> Any:
    from .voices import resolve, has_preview
    voice = resolve(voice_id)
    guest = guest_identity(request)
    if not voice or (guest and (not _guest_can_see_voice(guest, voice) or
            (not (voice.raw or {}).get("guest_owner") and not voice_registry().is_enabled(voice)))):
        return _error(404, "Voice not found.")
    if not has_preview(voice):
        return _error(404, "No sample is available for this voice.")
    try:
        content, media = voice_registry().preview(voice_id, stored_only=True)
        if not content:
            return _error(404, "The sample is empty.")
        return Response(content=content, media_type=media)
    except (KeyError, OSError, httpx.HTTPError) as exc:
        return _error(502, f"Could not play the sample: {exc}")


@router.post("/api/voices/add", dependencies=[Depends(require_admin)])
def add_voices(payload: dict[str, Any]) -> Any:
    """Stock the catalogue from audio files, or a folder, the owner picked.

    `files` is what the picker sends for a hand-picked selection (one clip is one voice; a
    folder in it is read like `folder`). `folder` takes two shapes, because both are things
    people actually have: a folder of per-voice folders, and a folder of loose audio files.
    A name that is already taken by a different recording comes back in `conflicts` and
    is added only once `resolutions` says how (`voice_import.import_found`). Each voice's clip is
    copied into the gateway's own library so the voice survives the source folder
    being moved, and then transcribed through Studio Hub to produce the segments
    Qwen3 Base requires. Named `add` rather than `import` because
    `POST /api/voices/import` already means something else here — copying a
    provider's library voice into the owner's account at that provider.
    """
    from . import voice_import

    folder = str(payload.get("folder") or "").strip()
    files = [str(f).strip() for f in payload.get("files") or [] if str(f).strip()]
    # False: the clips are audio only and never transcribed (a language Whisper cannot read).
    transcript = payload.get("include_reference_transcript") is not False
    resolutions = payload.get("resolutions") or {}
    if not isinstance(resolutions, dict):
        return _error(422, "resolutions must be {source: 'keep_both' | 'skip' | 'replace:<voice id>'}")
    if files:
        # Picked one by one: a clip each, or a folder read the same way as `folder`.
        result = voice_import.import_paths([Path(f).expanduser() for f in files], resolutions,
                                           transcript=transcript)
    elif folder:
        result = voice_import.import_folder(Path(folder).expanduser(), resolutions, transcript=transcript)
    else:
        return _error(400, "Pick audio files, or a folder, to add voices from.")
    if not result["imported"] and not result["skipped"] and not result["conflicts"]:
        return _error(400, "That folder has no audio files in it.")
    # Not while names are still in question: the answer comes back as a second add, and a
    # pass already running would not pick up the clips that one replaces.
    if payload.get("annotate", True) and not result["conflicts"]:
        result["annotation"] = voice_import.start_annotation(
            str(payload.get("transcription_model") or ""),
            force=bool(payload.get("force")),
        )
    return result


@router.post("/api/voices/settings", dependencies=[Depends(require_admin)])
def set_voice_settings(payload: dict[str, Any]) -> Any:
    """A voice's language label, reference transcript, description, gender and free-form tags.

    `{voice_id, language?, include?, transcript?, gender?, description?, tags?}`; an absent field
    is left alone. Transcript off is for a recording the transcriber cannot understand:
    its words are never sent and it is never transcribed again. On needs words — the
    `transcript` typed here, one already saved, or timed segments.

    **Tags replace the whole list**, so the editor sends the row's complete set and a
    removed tag is really removed. They are cleaned by the same code every reader
    uses (trimmed, de-duplicated case-insensitively, bounded), and a refusal names
    the limit rather than storing half of what was typed. A local voice's metadata lives
    with its catalogue entry and folder; a provider voice's tags and description overrides
    live in the voice registry's state, keyed by the provider's own id, so a discovery
    refresh cannot erase them.
    """
    from . import voice_import
    from .voices import SOURCE_LOCAL, clean_description, clean_tags

    voice_id = str(payload.get("voice_id") or "").strip()
    include = payload.get("include")
    transcript = payload.get("transcript")
    language = payload.get("language")
    gender = payload.get("gender")
    description = payload.get("description")
    tags = payload.get("tags")
    if tags is not None and not isinstance(tags, list):
        return _error(422, "'tags' must be a list of short strings.")
    try:
        cleaned_tags = None if tags is None else list(clean_tags(tags))
        cleaned_description = None if description is None else clean_description(description)
    except ValueError as exc:
        return _error(422, str(exc))
    if (not voice_id or (include is not None and not isinstance(include, bool))
            or (transcript is not None and not isinstance(transcript, str))
            or (language is not None and not isinstance(language, str))
            or (gender is not None and not isinstance(gender, str))):
        return _error(422, "expected {'voice_id': str, 'language'?: str, 'include'?: bool, "
                           "'transcript'?: str, 'gender'?: 'm'|'f'|'n', 'description'?: str, "
                           "'tags'?: [str]}")
    try:
        if "::" not in voice_id or voice_id.startswith("studio-hub-local::"):
            return voice_import.update_voice(voice_id, language=language, include=include,
                                             transcript=transcript, gender=gender,
                                             tags=cleaned_tags, description=cleaned_description)
        voice = voice_registry().find(voice_id)
        if voice is None:
            raise KeyError(voice_id)
        if voice.source == SOURCE_LOCAL:
            return voice_import.update_voice(voice_id, language=language, include=include,
                                             transcript=transcript, gender=gender,
                                             tags=cleaned_tags, description=cleaned_description)
        if (any(v is not None for v in (include, transcript, language, gender))
                or (cleaned_tags is None and cleaned_description is None)):
            return _error(422, "Only tags and description can be set on a voice from a provider.")
        result: dict[str, Any] = {"id": voice_id}
        if cleaned_tags is not None:
            result.update(voice_registry().set_tags(voice_id, cleaned_tags))
        if cleaned_description is not None:
            result.update(voice_registry().set_description(voice_id, cleaned_description))
        return result
    except KeyError:
        return _error(404, f"no voice {voice_id!r} on this Mac")
    except ValueError as exc:
        return _error(422, str(exc))


@router.get("/api/voices/add/status", dependencies=[Depends(require_admin)])
def voices_add_status() -> dict[str, Any]:
    """Progress of the transcription pass that makes added voices usable."""
    from . import voice_import

    return voice_import.annotation_state()


@router.post("/api/voices/shared", dependencies=[Depends(require_admin)])
def set_voices_shared(payload: dict[str, Any]) -> Any:
    """Grant or withdraw permission to clone and distribute these voices.

    An attestation, so it is explicit and per voice. Import leaves every voice
    private: the owner has voices he does not want distributed, and a default of
    "allowed" would distribute them by accident.
    """
    from . import voice_import

    items = payload.get("items")
    if not isinstance(items, list):
        return _error(422, "expected {'items': [voice_id, ...], 'acknowledged': bool}")
    result = voice_import.set_permission(
        [str(i) for i in items],
        bool(payload.get("acknowledged")),
        license=str(payload.get("license") or ""),
    )
    return result


@router.post("/api/voices/share", dependencies=[Depends(require_admin)])
def share_voices(payload: dict[str, Any]) -> Any:
    """Push voices the owner has allowed to every location.

    Controllers only: the gateway never talks to nodes, and each controller fans out
    to its own. A location needs its **Hub** token for this, not its fleet token —
    the Hub refuses these routes to a fleet token on purpose.
    """
    from . import voice_import

    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return _error(422, "expected {'items': [voice_id, ...]}")

    unshared = [
        v.get("display_name")
        for v in voice_import.voices()
        if voice_import.catalogue_id(v.get("id")) in {voice_import.catalogue_id(i) for i in items}
        and not v.get("permission_acknowledged")
    ]
    if unshared:
        # The permission is the owner's to grant, per voice, and this is the one
        # place it could be bypassed by asking to push something never allowed.
        return _error(
            403,
            "These voices have not been allowed for cloning and distribution: "
            + ", ".join(str(n) for n in unshared),
        )
    return voice_import.share([str(i) for i in items])


@router.put("/api/fleet/controllers/{controller_id}/hub-token", dependencies=[Depends(require_admin)])
def fleet_set_admin_token(controller_id: str, payload: dict[str, Any]) -> Any:
    """Store a controller's Hub token, used only to administer shared voices."""
    try:
        row = fleet.set_admin_token(controller_id, str(payload.get("token") or ""))
    except ValueError as exc:
        return _error(400, str(exc))
    if row is None:
        return _error(404, "No such controller.")
    return {"controller": row, "controllers": fleet.controllers()}


@router.get("/api/voices/shared", dependencies=[Depends(require_admin)])
def list_shared_voices() -> dict[str, Any]:
    """The voices that currently carry permission, and why any could not be pushed."""
    from . import voice_import

    entries = voice_import.shareable()
    return {
        "voices": [
            {
                "id": v.get("id"),
                "display_name": v.get("display_name"),
                "license": v.get("license"),
                "shared_id": voice_import.shared_voice_id(v),
                "readiness": voice_import.shared_readiness(v),
            }
            for v in entries
        ]
    }


@router.post("/api/voices/refresh", dependencies=[Depends(require_admin)])
def refresh_voices(provider_id: str | None = None) -> dict[str, Any]:
    voices = voice_registry()
    if provider_id:
        if registry.definition(provider_id) is None:
            return _error(404, f"unknown provider '{provider_id}'")
        return {"outcomes": {provider_id: voices.refresh(provider_id)}}
    return {"outcomes": voices.refresh_all()}


@router.post("/api/voices/enabled", dependencies=[Depends(require_admin)])
def set_voices_enabled(payload: dict[str, Any]) -> Any:
    items = payload.get("items")
    if not isinstance(items, list):
        return _error(422, "expected {'items': [voice_id, ...], 'enabled': bool}")
    enabled = bool(payload.get("enabled"))
    changed = sum(
        1
        for item in items
        if isinstance(item, str) and voice_registry().set_enabled(item, enabled)
    )
    return {"changed": changed, "enabled": enabled}


@router.post("/api/voices/import", dependencies=[Depends(require_admin)])
def import_voice(payload: dict[str, Any]) -> Any:
    """Copy a library voice into the owner's account so it can be used."""
    provider_id = str(payload.get("provider_id") or "")
    provider_voice_id = str(payload.get("provider_voice_id") or "")
    if not provider_id or not provider_voice_id:
        return _error(422, "expected {'provider_id', 'provider_voice_id'}")

    definition = registry.definition(provider_id)
    if definition is None:
        return _error(404, f"unknown provider '{provider_id}'")

    values = registry.credentials.resolved(provider_id)
    base = (values.get("base_url") or definition.base_url).rstrip("/")
    name = str(payload.get("display_name") or provider_voice_id)

    if definition.kind == "elevenlabs":
        owner_id = str(payload.get("owner_id") or "")
        if not owner_id:
            return _error(422, "ElevenLabs needs the library voice's owner_id")
        try:
            response = httpx.post(
                f"{base}/v1/voices/add/{owner_id}/{provider_voice_id}",
                headers={"xi-api-key": values.get("api_key", ""),
                         "Content-Type": "application/json"},
                json={"new_name": name},
                timeout=httpx.Timeout(30.0, connect=8.0),
            )
        except httpx.HTTPError as exc:
            return _error(502, f"could not reach ElevenLabs: {exc}")
        if response.status_code >= 400:
            return _error(502, f"ElevenLabs rejected the import: {response.text[:200]}")
        # A 200 whose body is not JSON used to raise `json.JSONDecodeError` straight
        # out of the route — a 500 with no sentence, *after* the voice had already
        # been added upstream, which is the worst moment to lose the answer. The id
        # asked for is what the route names and what the provider echoes, so an
        # unreadable body falls back to it rather than dropping the import.
        try:
            payload_body = response.json() if response.content else {}
        except ValueError:
            payload_body = {}
        added_id = provider_voice_id
        if isinstance(payload_body, dict) and payload_body.get("voice_id"):
            added_id = str(payload_body["voice_id"])
        voice = voice_registry().add_custom(
            provider_id, added_id, name, description="Imported from the voice library.",
            raw={"owner_id": owner_id},
        )
        return {"voice": voice.as_dict() | {"enabled": True}}

    # Fish voices are used directly by id — nothing to copy into an account.
    voice = voice_registry().add_custom(
        provider_id, provider_voice_id, name, description="Added from the voice library."
    )
    return {"voice": voice.as_dict() | {"enabled": True}}


@router.get("/api/voices/{voice_id:path}/preview", dependencies=[Depends(require_admin)])
def voice_preview(voice_id: str) -> Any:
    try:
        content, media_type = voice_registry().preview(voice_id)
    except KeyError as exc:
        return _error(404, f"no preview available: {exc}")
    if not content:
        return _error(404, "the provider returned no preview audio")
    return Response(content=content, media_type=media_type)


@router.get("/api/voices/removed", dependencies=[Depends(require_admin)])
def removed_voices() -> dict[str, Any]:
    """Removed voices that can be restored: this Mac's (`voice-backups/`) and provider voices."""
    from . import voice_import

    return {"voices": voice_import.removed(), "provider_voices": voice_registry().hidden_voices()}


def _remove_provider_voices(voice_ids: list[str], confirm_in_use: bool) -> Any:
    """Take provider voices off this Gateway (hidden, so Restore brings them back).

    Nothing is deleted at the provider. Recently used voices are refused (409) unless
    confirmed, as for this Mac's own, and the refusal names them.
    """
    from .voices import SOURCE_LOCAL, resolve

    found = []
    for voice_id in voice_ids:
        voice = resolve(voice_id)
        if voice is None or voice.source == SOURCE_LOCAL:
            return _error(404, f"no provider voice {voice_id!r}")
        found.append(voice)
    used = {v.id: _voice_use(v.provider_voice_id) for v in found}
    busy = [{"id": v.id, "display_name": v.display_name, "used_by": used[v.id]} for v in found if used[v.id]]
    if busy and not confirm_in_use:
        names = ", ".join(f"\u201c{b['display_name']}\u201d" for b in busy)
        return _error(409, f"{names} narrated in the last {VOICE_IN_USE_DAYS} days; confirm to remove anyway.",
                      code="VOICE_IN_USE")
    # Hidden rather than forgotten, saved ones too, so Restore can always bring a voice back.
    for voice in found:
        voice_registry().hide(voice)
    return {"removed": [v.id for v in found], "in_use": busy}


@router.post("/api/voices/remove", dependencies=[Depends(require_admin)])
def remove_provider_voices(payload: dict[str, Any]) -> Any:
    """`{items: [voice_id, ...], confirm_in_use?: bool}` — several provider voices at once."""
    items = payload.get("items")
    if not isinstance(items, list) or not items or not all(isinstance(i, str) for i in items):
        return _error(422, "expected {'items': [voice_id, ...], 'confirm_in_use'?: bool}")
    return _remove_provider_voices(items, bool(payload.get("confirm_in_use")))


@router.post("/api/voices/restore", dependencies=[Depends(require_admin)])
def restore_voice(payload: dict[str, Any]) -> Any:
    from . import voice_import

    if payload.get("voice_id"):
        voice_id = str(payload["voice_id"])
        if not voice_registry().unhide(voice_id):
            return _error(404, f"{voice_id!r} is not a removed provider voice")
        from .voices import resolve
        voice = resolve(voice_id)
        return {"id": voice_id, "display_name": voice.display_name if voice else voice_id}
    try:
        return voice_import.restore(str(payload.get("backup") or ""))
    except (ValueError, OSError) as exc:
        return _error(409, str(exc))


#: How far back a voice counts as "recently used" before it may be removed without a second yes.
VOICE_IN_USE_DAYS = 30


def _voice_use(raw_id: str) -> list[dict[str, Any]]:
    return store.voice_use(raw_id, since=time.time() - VOICE_IN_USE_DAYS * 86400)


@router.get("/api/voices/{voice_id:path}/usage", dependencies=[Depends(require_admin)])
def voice_usage(voice_id: str) -> Any:
    """Who rendered narration with this voice lately, per caller: `[{caller, jobs, last_used_at}]`.

    Asked before a remove, so the confirmation can name it.
    """
    from .voices import split_id

    raw = split_id(voice_id)[1] or voice_id
    return {"voice_id": voice_id, "days": VOICE_IN_USE_DAYS, "used_by": _voice_use(raw)}


@router.delete("/api/voices/{voice_id:path}", dependencies=[Depends(require_admin)])
def forget_voice(voice_id: str, confirm_in_use: bool = False) -> Any:
    """Remove a voice: a provider voice saved here, or one of this Mac's own.

    One of this Mac's own leaves the catalogue and its folder moves to `voice-backups/`
    (`voice_import.remove`; `POST /api/voices/restore` brings it back under the same id).
    **A voice narrated with in the last 30 days is refused (409, `VOICE_IN_USE`) unless
    `confirm_in_use=true`**, and `GET …/usage` names who used it and when, so the app can ask
    a second time naming them: a channel still pointing at it would fail its next
    narration. The gateway cannot see Story's channel settings, so its own job history is
    the evidence; a voice set on a channel but not rendered for 30 days is not caught.
    """
    from . import voice_import

    # Either spelling of one of this Mac's own (`studio-hub-local::voice-…` or `voice-…`).
    raw = voice_import.catalogue_id(voice_id)
    mine = next((v for v in voice_import.voices() if str(v.get("id")) == raw), None)
    if mine is None:
        return _remove_provider_voices([voice_id], confirm_in_use)
    if not confirm_in_use and _voice_use(raw):
        return _error(409, (
            f"\u201c{mine.get('display_name')}\u201d was used for narration in the last "
            f"{VOICE_IN_USE_DAYS} days; confirm to remove it anyway."), code="VOICE_IN_USE")
    try:
        return voice_import.remove(raw)
    except OSError as exc:
        return _error(500, f"Could not move it to the voice backups, so it was not removed: {exc}")


# ---------------------------------------------------------------------------
# What Story Studio will actually see
# ---------------------------------------------------------------------------
@router.get("/api/catalog", dependencies=[Depends(require_admin)])
def catalog_preview(modality: str | None = None) -> dict[str, Any]:
    if modality:
        return {"modality": modality, "models": catalog.rows(modality), "freshness": catalog.freshness()}
    return {
        "modalities": {
            m: [{"id": r["id"], "display_name": r["display_name"]} for r in catalog.rows(m)]
            for m in ("chat", "image", "video", "tts", "transcription", "music")
        },
        "freshness": catalog.freshness(),
    }


@router.get("/api/qualification", dependencies=[Depends(require_admin)])
def qualification_envelope(
    provider_id: str | None = None,
    model_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = qualification.DEFAULT_WINDOW,
) -> dict[str, Any]:
    """What each model has **actually been measured doing**, beside what was stated.

    The catalogue answers "what may I ask"; this answers "what has this lane really
    carried", which is the only figure that qualifies a model for a bigger ask. The
    two are published **side by side and never merged**: `stated` is the producer's
    number with its own `*_source`, every figure on the measured row is ours and the
    row says `source: "gateway"`.

    The join is on the **published** namespace, not the job's provider id, because a
    job routed to `studio-hub-9701220bf30f` is catalogue row `studio-hub::~<model>`.
    Comparing raw ids made every local row read as unknown, which is exactly the lane
    the ceiling question is about.

    `stated: null` means the model is not in the catalogue (disabled, or withheld) —
    *unknown*, not unlimited. A model that has never run is **absent from `rows`**
    rather than present with zeros.

    **The bound lives in `Annotated`, and the default is a real int.** Written the
    usual way — `limit: int = Query(50, ge=1, le=500)` — the default *is* a `Query`
    object, so calling the function directly (a test, or any later caller inside the
    process) hands that object to SQLite and raises `type 'Query' is not supported`.
    The route was reachable only over HTTP. `/api/jobs` above still has the old
    shape; this one does not, and the constraint is identical over the wire.
    """
    stated: dict[tuple[str, str], dict[str, Any]] = {}
    for row in catalog.all_rows():
        key = decode_model_id(str(row.get("id", "")))
        if key[0]:
            stated[key] = {
                "max_output_tokens": row.get("max_output_tokens"),
                "max_output_tokens_source": row.get("max_output_tokens_source"),
                "context_window_tokens": row.get("context_window_tokens"),
                "context_window_tokens_source": row.get("context_window_tokens_source"),
            }

    rows = qualification.envelope(
        store, provider_id=provider_id, model_id=model_id, limit=limit,
    )
    for row in rows:
        row["stated"] = stated.get(
            (fleet.publish_id(row["provider_id"]), row["model_id"])
        )
    return {
        "rows": rows,
        "window": limit,
        "measured_rows": len(rows),
        "note": (
            "Every figure on a row is this gateway's own measurement of real work, "
            "labelled source: gateway. `stated` is what the producer declares, with "
            "its own source; stated: null means the model is not in the catalogue, "
            "which is unknown rather than unlimited."
        ),
    }


def _admin_outputs(job: dict[str, Any], pinned: set[str] | None = None) -> list[dict[str, Any]]:
    """Retained outputs remain inspectable even after an interrupted settlement."""
    from . import retention
    from .store import artifacts_of

    if pinned is None:
        pinned = {str(row["path"]) for row in retention.kept()}
    return [{
        "asset_id": str(row.get("asset_id", index)),
        "url": f"/admin/api/artifacts/{job['id']}/outputs/{row.get('asset_id', index)}",
        "media_type": row.get("media_type"), "bytes": row.get("bytes"),
        "present": Path(row["path"]).is_file(), "kept": str(row["path"]) in pinned,
    } for index, row in enumerate(artifacts_of(job))]


@router.get("/api/analytics", dependencies=[Depends(require_admin)])
def generation_analytics(
    limit: int = Query(20000, ge=1, le=50000),
) -> dict[str, Any]:
    """What this gateway has generated, grouped by lane, model and machine.

    **This is the surface that answers "where should the next job go?"** — totals by
    generation type, mean and median time per model, and what each machine actually
    produced. Until the adapter started carrying `runtime_s` the generation record held a
    figure for chat and `None` for image, voice, music and video, so the lanes that do the
    real work could not be compared at all.

    `limit` is bounded for the reason `/api/jobs` documents: it is bound straight into SQL
    as `LIMIT ?`, and an unbounded `int` here is both an `OverflowError` waiting to be a
    500 and a way to ask for every job ever recorded. The grouping needs individual
    durations rather than a SQL summary, so the bound is real work, not a formality.

    `by_model_class` (D8) is the same record grouped by model × Mac class, the class read from
    the fleet snapshot's machine rows (chip + memory class). Machines no longer in the fleet
    read as "unknown Mac". For ETAs and planning; routing does not read it.
    """
    classes: dict[tuple[str, str], str] = {}
    try:
        for row in fleet.snapshot(allow_stale=True).get("locations") or []:
            for machine in row.get("machines") or []:
                classes[(str(row.get("provider_id") or ""), str(machine.get("machine") or ""))] = \
                    mac_class(machine.get("chip"), machine.get("memory_gb"))
    except Exception:  # noqa: BLE001 - no fleet read leaves every class unknown, not the page empty
        pass
    return store.generation_analytics(
        limit=limit,
        mac_class=lambda provider_id, machine: classes.get((str(provider_id or ""), str(machine or "")), "unknown Mac"),
    )


#: "M4 · 16 GB". Lives in `fleet` now (routing ranks Qwen by it); re-exported for its old callers.
mac_class = fleet.mac_class


@router.get("/api/analytics/daily", dependencies=[Depends(require_admin)])
def daily_analytics(days: int = Query(7, ge=1, le=31)) -> dict[str, Any]:
    """Per day and model: jobs, failures by code, and queue wait p50/p90 (fleet audit 2026-10-07).

    The 500-row `/api/jobs` window was all a reader had, so a 27,000-job day could not be measured
    from the Gateway; this answers the scheduling questions directly. Days are this Mac's local days.
    """
    since = time.time() - days * 86400.0
    return {"since": since, "days": days, "rows": store.daily_by_model(since)}


def superseded_view(job: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The superseded batches a job row publishes — **without each site's address**.

    `/admin/api/jobs` is reachable by a guest session (`require_guest_or_admin`), and a location's
    address is the owner's fleet topology, not part of a guest's own history. The provider id and
    the status stay; the URL is read from the store by the cleanup only.
    """
    entries = job.get("superseded_batches")
    if not isinstance(entries, list):
        return None
    return [{key: value for key, value in entry.items() if key != "location"}
            for entry in entries if isinstance(entry, dict)]


@router.get("/api/jobs", dependencies=[Depends(require_guest_or_admin)])
def list_jobs(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    state: str | None = None,
    modality: str | None = None,
    image_mode: Annotated[str | None, Query(pattern="^(text-to-image|reference-to-image)$")] = None,
    since: float | None = Query(None, ge=0),
    before: float | None = Query(None, ge=0),
    include_removed: bool = False,
) -> dict[str, Any]:
    """Recent jobs, shaped for the app's Jobs window.

    Display names are resolved here rather than in the client, and the failure
    reason travels with the row: a job that failed is only useful if you can see
    why without opening a log file.

    **`limit` is bounded, and it has to be**: it is bound straight into SQL as
    `LIMIT ?`, so `?limit=99999999999999999999999` raised
    `OverflowError: Python int too large to convert to SQLite INTEGER` and
    answered **500** — measured on the live gateway, and the same defect as the
    one already fixed on `/v1/account/jobs`. `limit=-1` was quieter and worse:
    that is SQLite's "no limit", so the Jobs window could be handed every job
    ever recorded. The app asks for 200, so 500 is headroom rather than a wall.
    """
    from . import fleet, retention
    from .api import _lifecycle_fields, recovery_action

    pinned = {str(row["path"]) for row in retention.kept()}
    labels = _model_labels()

    TERMINAL = {"succeeded", "failed", "cancelled"}
    rows: list[dict[str, Any]] = []
    as_of = time.time()
    guest = guest_identity(request)
    for job in store.list_jobs(limit=limit, state=state, modality=modality, image_mode=image_mode,
                               since=since, before=before,
                               hide_dismissed=not include_removed,
                               # A guest's list is their own, narrowed before the limit is cut.
                               requested_by_guest=(guest or {}).get("guest_id")):
        if guest is not None and not _guest_owns(request, job):
            continue  # the page filter is a substring match; this one is the rule
        provider_id = str(job.get("provider_id") or "")
        model_id = str(job.get("model_id") or "")
        definition = registry.definition(provider_id)
        created = job.get("created_at")
        updated = job.get("updated_at")
        duration = (
            round(updated - created, 2)
            if created and updated and job["state"] in TERMINAL
            else None
        )
        # **Which Mac actually ran the job.** The Hub reports this on each item as `machine`;
        # the Gateway stores it at `result_json.payload.hub_machine` on success and on failure
        # evidence. `None` is honest: an older Hub, a job that never dispatched, or a non-Hub
        # lane has nothing to say. Never infer from `provider_id` or `provider_name` — those
        # name the site controller, not the node that did the work.
        executed_by: str | None = None
        reference_count: int | None = None
        # **What the job cost in tokens, and what each pool member cost** (0.2.274). Present on
        # a failed or filtered job too (it burned tokens), `None` when the provider reported
        # nothing — the page prints "not reported by the provider" for that, never 0.
        usage: dict[str, Any] | None = None
        pool_usage: list[dict[str, Any]] = []
        result_raw = job.get("result_json")
        if isinstance(result_raw, str):
            try:
                result_obj = json.loads(result_raw)
                if isinstance(result_obj, dict):
                    payload = result_obj.get("payload")
                    if isinstance(payload, dict):
                        count = payload.get("reference_count")
                        if type(count) is int and count >= 0:
                            reference_count = count
                        candidate = payload.get("hub_machine")
                        if isinstance(candidate, str) and candidate:
                            executed_by = candidate
                        if isinstance(payload.get("usage"), dict) and payload["usage"]:
                            usage = payload["usage"]
                        walk = payload.get("pool_attempts")
                        if not isinstance(walk, list):
                            pool = payload.get("pool") if isinstance(payload.get("pool"), dict) else {}
                            walk = pool.get("attempts")
                        if isinstance(walk, list):
                            pool_usage = [
                                {"member": entry.get("member"), "outcome": entry.get("outcome"),
                                 "usage": (entry.get("usage")
                                           if isinstance(entry.get("usage"), dict) else None)}
                                for entry in walk if isinstance(entry, dict)
                            ]
            except (json.JSONDecodeError, TypeError):
                pass
        execution = None
        hub_machine = executed_by
        if hub_machine is not None:
            location_id = fleet.controller_id_from(provider_id)
            if location_id is not None:
                location_label = definition.display_name if definition else provider_id
                execution = {"location_id": location_id, "location_label": location_label,
                             "machine_id": hub_machine}
                if hub_machine == "local":
                    executed_by = f"{location_label} (controller)"
        rows.append(
            {
                "id": job["id"],
                "short_id": job["id"][:8],
                "modality": job["modality"],
                "provider_id": provider_id,
                "provider_name": definition.display_name if definition else provider_id,
                "model_id": model_id,
                "model_name": labels.get((provider_id, model_id), model_id),
                "state": job["state"],
                "created_at": created,
                "updated_at": updated,
                "duration_s": duration,
                "started_at": job.get("dispatch_started_at"),
                "started_at_source": "gateway_dispatch" if job.get("dispatch_started_at") is not None else None,
                "finished_at": job.get("finished_at"),
                "finished_at_source": "gateway_settlement" if job.get("finished_at") is not None else None,
                "reference_count": reference_count,
                "image_mode": job.get("image_mode"),
                "submitted_reference_count": job.get("submitted_reference_count"),
                # **Which Mac ran this job.** The site controller (`provider_name`) routes the
                # work; the Hub picks a node and reports it as `machine`. `None` means the Hub
                # did not say (older Hub, not dispatched yet, or a non-Hub lane).
                "executed_by": executed_by,
                "hub_machine": hub_machine,
                "execution": execution,
                # **A fleet job, or a cloud lane with no Mac at all.** The Jobs page says which,
                # so a cloud job's empty serving machine reads as "no Mac", never "unknown".
                "fleet": provider_id.startswith(fleet.PROVIDER_PREFIX),
                # **Who asked.** Stored on every job and, until this line, published
                # by nothing — the store had it and the surface the Jobs window
                # reads did not, which is the same defect as a control wired to
                # nothing. `None` means the request said nothing about itself.
                "caller": job.get("caller"),
                # **Who asked, as an identity.** `caller` is what the client *said* about
                # itself; this is what the Gateway knew — the owner, the key, or a named
                # guest. `null` for a job recorded before the field existed, and the page
                # prints "not recorded" for it rather than falling back to "owner".
                "requested_by": requested_by_of(job),
                "requested_by_label": requested_by_label(job),
                "job_group": job.get("job_group"),
                "priority": job.get("priority") or "normal",
                # Why a job is queued rather than running. `accepted` alone cannot
                # tell "not dispatched yet" from "the fleet was busy and we are
                # waiting", and only one of those is worth the owner's attention.
                "defer_reason": job.get("defer_reason"),
                "next_action_at": job.get("next_action_at"),
                # **How far back in the queue this job is, and when it will be tried again.**
                # `defer_reason` alone says *why* it is waiting and leaves the two questions the
                # owner actually has — "am I next?" and "when?" — to be guessed at. The position is
                # a real rank among the waiting jobs of the same modality, and `retry_in_s` is when
                # this gateway will make its next attempt, not a prediction about the provider.
                # **Every `accepted` job is waiting**, not only a deferred one: gating this on
                # `defer_reason` left a freshly queued job looking exactly like a running one.
                "queue_position": (
                    store.queue_position(job["id"]) if job["state"] == "accepted" else None
                ),
                "queue_size": (
                    (store.queue_rank(job["id"]) or {}).get("size")
                    if job["state"] == "accepted" else None
                ),
                "retry_in_s": (
                    max(0, int(round(float(job["next_action_at"]) - time.time())))
                    if job.get("defer_reason") and job.get("next_action_at") is not None
                    else None
                ),
                "has_artifact": bool(job.get("asset_path")),
                # Tokens: the job's own total, and each pool member's, as the lane stated them.
                "usage": usage,
                "usage_source": "provider" if usage else None,
                "pool_usage": pool_usage,
                "error_code": job.get("error_code"),
                "error_detail": job.get("error_detail"),
                # The job this one was queued to replace — an operator's per-job retry
                # (0.2.272) or Story's re-POST of a cancelled key. Null for a first attempt.
                "retry_of": job.get("previous_job_id"),
                **_lifecycle_fields(job),
                # **What an operator can do about this hold, decided here.** The
                # Jobs window used to infer it from `recovery_context`, so a hold
                # recorded by the restart sweep — or one on a cloud lane, which has
                # no discard route at all — showed no action and could never be
                # cleared. Only the gateway knows which lanes can discard, so it
                # publishes the action rather than letting the client guess:
                # `discard_upstream`, `close_hold`, or null when there is no honest
                # action. The context and the last discard answer ride along.
                "recovery_action": recovery_action(job),
                "recovery_context": job.get("recovery_context"),
                "discard_remote": job.get("discard_remote"),
                # The batches this job was moved off when a site went silent (0.2.211), with what
                # the cleanup later found: adopted, stopped, a late duplicate, or still open. The
                # address is left out (`superseded_view`): this door is guest-reachable.
                "superseded_batches": superseded_view(job),
                "outputs": _admin_outputs(job, pinned),
            }
        )

    # **Paging past 500** (fleet audit): ask again with `before` = this, until it is null.
    # ponytail: jobs created in the very same microsecond as the page edge could be skipped.
    next_before = rows[-1]["created_at"] if len(rows) == limit else None
    # The two bulk actions' counts, and the instant they were read: the window passes `as_of` back
    # as `before`, so a press touches only what the confirmation counted.
    if guest is not None:
        # **A guest is not shown the owner's counters.** `stats` is a gateway-wide tally of
        # every job by state and lane, and `bulk` counts everyone's failed and held work — a
        # guest's own list needs neither, and it is a picture of the owner's activity that no
        # page they can reach draws (review 2026-10-28). Omitted, not zeroed: an empty tally
        # would be a claim that nothing has ever run.
        return {"jobs": rows, "stats": None, "next_before": next_before, "bulk": None,
                "scope": "guest"}
    bulk = {
        "as_of": as_of,
        "removable_failed": store.dismissable_failed_count(as_of),
        "needs_recovery": store.needs_recovery_count(as_of),
    }
    return {"jobs": rows, "stats": store.stats(), "next_before": next_before, "bulk": bulk}


def _model_labels() -> dict[tuple[str, str], str]:
    """`(provider_id, model_id) -> display_name`, for every model on every provider.

    One reader for the jobs list and the queue view, so a model named on one surface
    cannot be named differently on the other.
    """
    labels: dict[tuple[str, str], str] = {}
    for definition in registry.definitions():
        for model in registry.models.models_for(definition.id, include_disabled=True):
            labels[(definition.id, model["model_id"])] = model["display_name"]
    return labels


#: The lane caps a queue view explains, in the catalogue's own order. `lane_budget`
#: answers for every one of them, so a lane with no cap says "the whole pool" rather
#: than being omitted and leaving the reader to wonder.
_QUEUE_LANES = MODALITIES


@router.get("/api/queue", dependencies=[Depends(require_admin)])
def queue_view(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    """What is waiting, where it stands, and **what is bounding each lane**.

    The owner asked for this in as many words — *"when the machines get busy, i want
    it queue… i need the UI for that"* — and the queue had no surface at all: the
    console's four views are models, providers, create and packs, and `worker.budgets`
    was written *"so the console can say what is bounding a lane"* and read by
    nothing outside tests. The two halves belong together, because a position with no
    ceiling beside it is a number without a reason: "position 3" cannot be told from
    "position 3 and this lane may run one at a time".

    Every job here is in state `accepted` — waiting, deferred or not — in the order
    the queue will dispatch them (`store.waiting_jobs`). Each carries its own
    `queue_position`/`queue_size` from the store's single rule, its `defer_reason`,
    its age, and its **retry policy evidence** (`attempts_used`/`attempts_allowed`/
    `attempts[]`, the same fields the job envelope publishes) so the owner's decision
    E — *"the same policy stated on the Gateway's Jobs view so an operator can see
    attempt n of 3"* — is readable where the work is waiting rather than only after
    it has failed.

    `in_flight` and `budgets` are the live worker's own books, read from the
    singleton in `runtime` and never reconstructed: `budgets` holds the last budget
    resolved per provider, with the source and the sentence explaining it, and
    `in_flight` is how many jobs that provider is running right now. `lanes` states
    each modality's cap, so the two halves meet: a provider row bounded at 1 and a
    lane row bounded at the pool describe different ceilings and both are shown.
    """
    from . import concurrency
    from .api import _publish_attempt_evidence

    now = time.time()
    labels = _model_labels()
    waiting = store.waiting_jobs(limit=limit)
    eligible: dict[tuple[str, str], int | None] = {}

    def eligible_macs(provider_id: str, model_id: str, modality: str) -> int | None:
        """Macs in the fleet that could take this job now (reachable, not resting after a memory refusal)."""
        if not fleet.is_location_provider(provider_id):
            return None
        if (model_id, modality) not in eligible:
            try:
                eligible[(model_id, modality)] = sum(
                    0 if c.get("spent") else c["slots"] for c in fleet.routing_candidates(model_id, modality))
            except Exception:  # noqa: BLE001 - no fleet read is "not stated", not an empty queue view
                eligible[(model_id, modality)] = None
        return eligible[(model_id, modality)]

    jobs: list[dict[str, Any]] = []
    for job in waiting:
        provider_id = str(job.get("provider_id") or "")
        model_id = str(job.get("model_id") or "")
        definition = registry.definition(provider_id)
        rank = store.queue_rank(job["id"]) or {}
        created = job.get("created_at")
        row: dict[str, Any] = {
            "id": job["id"],
            "short_id": job["id"][:8],
            "state": job["state"],
            "modality": job["modality"],
            "provider_id": provider_id,
            "provider_name": definition.display_name if definition else provider_id,
            "model_id": model_id,
            "model_name": labels.get((provider_id, model_id), model_id),
            "caller": job.get("caller"),
            "job_group": job.get("job_group"),
            "priority": job.get("priority") or "normal",
            "created_at": created,
            "age_seconds": round(now - created, 1) if isinstance(created, (int, float)) else None,
            "queue_position": rank.get("position"),
            "queue_size": rank.get("size"),
            "defer_reason": job.get("defer_reason"),
            "next_action_at": job.get("next_action_at"),
            # When a *deferred* job will be tried again. A fresh job also carries a
            # `next_action_at` (the 0.8 s dispatch delay), and rendering that as
            # "retry in 1s" would describe a first attempt as a retry.
            "retry_in_s": (
                max(0, int(round(float(job["next_action_at"]) - now)))
                if job.get("defer_reason") and isinstance(job.get("next_action_at"), (int, float))
                else None
            ),
            # How many times this job has been dispatched and put back, against the
            # ceiling that eventually stops waiting on a busy fleet. Distinct from
            # `attempts_*`, which count *machines*: a deferral never reached one, so
            # the retry policy does not count it.
            "deferrals": int(job.get("attempt_count") or 0),
            "eligible_macs": eligible_macs(provider_id, model_id, str(job.get("modality") or "")),
        }
        # The same evidence the job envelope publishes, from the same function, so
        # the console and Story read one policy rather than two spellings of it.
        _publish_attempt_evidence(row, job)
        # **The policy is stated for every waiting job, not only one that has already
        # failed.** `_publish_attempt_evidence` is deliberately additive — a job on
        # its first machine carries no `attempts` key, so "never retried" stays
        # distinguishable from "we did not look" — but the operator's question here,
        # in the owner's own words, is *"attempt n of 3"* asked **while the job
        # waits**. So the two counts and the wording are filled from the same policy
        # reader when the evidence had nothing to add.
        policy = concurrency.attempts_for(job)
        row.setdefault("attempts", [])
        row.setdefault("attempts_used", 0)
        row.setdefault("attempts_allowed", int(policy["max_attempts"]))
        row.setdefault("attempt_policy", concurrency.retry_policy_wording(policy))
        jobs.append(row)

    # The live books. Copied under no lock: each is replaced key by key on the
    # worker's own thread, and a reader that sees a count move between two keys is
    # reading two instants, not a corrupted book.
    in_flight = dict(getattr(worker, "_in_flight", {}) or {})
    lane_in_flight = dict(getattr(worker, "_lane_in_flight", {}) or {})
    #: `(provider_id, modality) -> this gateway's running jobs there`, so `used` below can count
    #: only the sites `offered` counts (0.2.299 — the two figures were in different units).
    per_lane = dict(getattr(worker, "_per_lane", {}) or {})
    budgets = dict(getattr(worker, "budgets", {}) or {})

    def provider_name(provider_id: str) -> str:
        definition = registry.definition(provider_id)
        return definition.display_name if definition else provider_id

    sites = [
        {
            "provider_id": provider_id,
            "provider_name": provider_name(provider_id),
            "in_flight": int(in_flight.get(provider_id) or 0),
            "budget": budgets.get(provider_id),
        }
        for provider_id in sorted(set(in_flight) | set(budgets))
    ]

    # **How long a model in this lane may hold a machine** (Q6, the owner's answer). He asked
    # that the video lane's deadline be visible in the queue view, and the reason is the one a
    # waiting operator actually has: *why is my chat job behind that?* A two-hour video lane is
    # the answer, and until now the page could not say it. Read from each model's own
    # `lane_contract.deadline_seconds` — the lane that enforces the number states it — and `null`
    # where a lane states none, because a guess here would be quoted as the lane's own ceiling.
    deadlines: dict[str, float] = {}
    for row in catalog.all_rows():
        contract = row.get("lane_contract") or {}
        value = contract.get("deadline_seconds")
        model_id = str(row.get("id") or "")
        if isinstance(value, (int, float)) and value > 0 and model_id:
            deadlines[model_id] = float(value)

    def _deadline_for(job: dict) -> float | None:
        for key in ("model_id", "requested_model_id"):
            value = deadlines.get(str(job.get(key) or ""))
            if value is not None:
                return value
        return None

    for job in jobs:
        value = _deadline_for(job)
        if value is not None:
            job["lane_deadline_seconds"] = value

    waiting_by_lane: dict[str, int] = {}
    lane_deadlines: dict[str, float] = {}
    for job in jobs:
        lane = str(job.get("modality") or "")
        waiting_by_lane[lane] = waiting_by_lane.get(lane, 0) + 1
        value = _deadline_for(job)
        if value is not None:
            lane_deadlines[lane] = max(lane_deadlines.get(lane, 0.0), value)
    lanes = []
    for lane in _QUEUE_LANES:
        budget = concurrency.lane_budget(lane)
        running = int(lane_in_flight.get(lane) or 0)
        # A lane is shown when something is happening in it or when somebody capped
        # it; an uncapped, empty lane would be six rows of "the whole pool".
        if not waiting_by_lane.get(lane) and not running and budget.source != concurrency.SOURCE_CURATED:
            continue
        # **The capacity figure, and the only one** (0.2.295, Production's ask). `offered` is how
        # many Macs routing could send this lane's work to right now — computed by
        # `fleet.lane_offer` from the same functions the router reads, never a second calculation —
        # `used` is what the lane is running, and `idle` is the difference nobody could see before:
        # jobs waiting while Macs sit free. `offered`/`idle` are `None` when no site reports
        # per-machine detail, because an absent reading must not render as `0`.
        offer = fleet.lane_offer(lane)
        offered = offer["offered"]
        # **Macs for Macs** (0.2.299, found live: tts offered 26, used 43). `offered` counts
        # fleet sites; a lane's cloud jobs are not at a site and can never occupy one of those
        # Macs, so counting them here subtracted work from capacity it never used. `in_flight`
        # stays the whole lane, because that is a different question ("how much is running").
        used = sum(count for (provider_id, lane_name), count in per_lane.items()
                   if lane_name == lane and fleet.is_location_provider(provider_id))
        lanes.append({
            "modality": lane,
            "waiting": waiting_by_lane.get(lane, 0),
            "in_flight": running,
            "offered": offered,
            "used": used,
            "idle": None if offered is None else max(int(offered) - used, 0),
            "offer_source": offer["source"],
            "offer_detail": offer["detail"],
            "offer_sites_counted": offer["sites_counted"],
            "offer_sites_uncounted": offer["sites_uncounted"],
            # The **longest** deadline among this lane's jobs, because that is what a wait can
            # cost: a lane holding one two-hour video can hold it for two hours.
            "deadline_seconds": lane_deadlines.get(lane),
            # The gate's own cap and where it came from. Not a capacity claim — dispatch reads this
            # same number — and the page shows the offer above it, never this, as capacity.
            **budget.as_dict(),
        })

    return {
        "generated_at": now,
        "waiting": len(jobs),
        # Who is waiting and running, by caller (`story-studio@<Mac>`) and by Story's job group,
        # counted over the whole table rather than the `limit` rows above.
        "by_caller": store.active_counts_by_caller(),
        "by_group": store.active_counts_by_caller("job_group"),
        # Normal and background (0.2.165) apart, so 300 queued songs read as background, not a jam.
        "background": store.stats()["background"],
        "truncated": len(jobs) >= limit,
        "jobs": jobs,
        "lanes": lanes,
        "sites": sites,
        "pool": {
            **concurrency.global_budget().as_dict(),
            **concurrency.fleet_share(),
            "in_flight": int(worker.active()),
        },
        # The raw books the worker keeps, published so the view can say what is
        # bounding a lane without re-deriving it — and so a reader comparing the
        # console with a test is looking at the same numbers.
        "in_flight": in_flight,
        "budgets": budgets,
        "queue_wait": concurrency.queue_wait_budget(),
        "attempt_policy": concurrency.retry_policy_wording(),
    }


@router.get("/api/content-library", dependencies=[Depends(require_admin)])
def content_library() -> dict[str, Any]:
    from . import content_packs
    return {"archives": content_packs.inventory(), "store_connected": False,
            "notice": "Archive integrity is not ownership or installation approval. Story Studio must verify receipts/signatures and compatibility."}


@router.get("/api/content-shelf", dependencies=[Depends(require_admin)])
def content_shelf() -> dict[str, Any]:
    """The shelf, plus what each Story Mac last said it did with a removal ask.

    The shelf and the Story Macs are two authorities, so the merge happens here rather than in
    either module: `content_delivery` owns the packs, `story_instances` owns the Macs.
    """
    from . import content_delivery, story_instances
    data = content_delivery.status()
    asked: dict[str, float] = {}
    for row in data.get("releases") or []:
        stamp = row.get("remove_from_installs_at")
        if row.get("remove_from_installs") and isinstance(stamp, (int, float)):
            # A Mac reports a pack by id, not by version, so it answers this pack's **latest**
            # ask: a report from before the newest request must not read as a current answer.
            asked[row["pack_id"]] = max(asked.get(row["pack_id"], 0.0), float(stamp))
    # Nothing asked about → nothing read: the Story Macs file is only opened when it can answer.
    reports = story_instances.pack_removal_report(asked) if asked else {}
    for row in data.get("releases") or []:
        # Only a pack the owner actually asked about carries a report, so every other row is
        # exactly the shape it was before this feature existed.
        report = reports.get(row.get("pack_id"))
        if report is not None:
            row["remove_report"] = report
    return data


@router.post("/api/content-shelf/setup", dependencies=[Depends(require_admin)])
async def content_shelf_setup(request: Request) -> Any:
    from . import content_delivery
    body = await _json_body(request, {"acknowledge": bool})
    if isinstance(body, Response):
        return body
    if body["acknowledge"] is not True:
        return _error(422, "Explicit acknowledgement is required.", "CONTENT_AUTHORITY_ACKNOWLEDGEMENT_REQUIRED")
    try:
        return await run_in_threadpool(content_delivery.setup)
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)


@router.post("/api/content-library/import", dependencies=[Depends(require_admin)])
async def import_content_archive(request: Request) -> Any:
    from . import content_packs
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > content_packs.MAX_ARCHIVE:
            return _error(413, "Content Packs are limited to 50 MiB.")
        data.extend(chunk)
    try:
        return content_packs.import_archive(bytes(data))
    except content_packs.PackError as exc:
        return _error(422, str(exc), "CONTENT_ARCHIVE_INVALID")


@router.post("/api/content-library/import-and-publish", dependencies=[Depends(require_admin)])
async def import_and_publish_archive(request: Request) -> Any:
    """One pack in, one product available — what a received `.sspack` needs.

    The two steps stay separate for the owner, who reviews an archive before adding
    it to the shelf; this is the same pair without the review, for an install that
    was sent a pack that was already authored and validated elsewhere.
    """
    from . import content_delivery, content_packs

    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > content_packs.MAX_ARCHIVE:
            return _error(413, "Content Packs are limited to 50 MiB.")
        data.extend(chunk)
    if not data:
        return _error(422, "A pack archive is required.", "CONTENT_ARCHIVE_INVALID")
    try:
        return await run_in_threadpool(content_delivery.import_and_publish, bytes(data))
    except content_packs.PackError as exc:
        return _error(422, str(exc), "CONTENT_ARCHIVE_INVALID")
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)


@router.post("/api/content-library/releases/{release_id}/retry-cover", dependencies=[Depends(require_admin)])
async def retry_content_cover(release_id: str) -> Any:
    from . import content_delivery
    try:
        await run_in_threadpool(content_delivery.reconcile_covers)
        return await run_in_threadpool(content_delivery.retry_cover, release_id)
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)


@router.get("/api/content-library/{digest}/archive", dependencies=[Depends(require_admin)])
def export_content_archive(digest: str) -> Any:
    from . import content_packs
    try:
        data = content_packs.read_archive(digest)
    except content_packs.PackError as exc:
        return _error(410, str(exc), "CONTENT_ARCHIVE_UNAVAILABLE")
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": f'attachment; filename="{digest}.sspack"',
        "X-Content-Type-Options": "nosniff",
    })


#: The pack identity Story's cover proxy asks with. Story validates the same shapes
#: before it calls; repeated here so no separator, dot-segment or escape can reach a
#: path built from a request.
_COVER_PACK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")
_COVER_VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,63}$")


@router.get("/api/content-library/covers/{pack_id}/{version}",
            dependencies=[Depends(require_admin)])
def content_library_cover(pack_id: str, version: str) -> Any:
    """One pack's cover art, for Story's normal Gateway key.

    Story proxies these bytes through its own origin because its renderer's CSP
    refuses a LAN Gateway URL. `require_admin` is the right door: it accepts the
    gateway key another machine holds (the credential Story sends), refuses a
    guest key, and the file comes only from the stored release record — never
    from the request.
    """
    if _COVER_PACK_ID.fullmatch(pack_id) is None or _COVER_VERSION.fullmatch(version) is None:
        return _error(400, "Invalid pack identity for a cover image.", "CONTENT_COVER_INVALID")
    from . import content_delivery
    try:
        path = content_delivery.cover_for(pack_id, version)
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)
    if path is None:
        return _error(404, "This pack has no cover image.", "CONTENT_COVER_NOT_FOUND")
    try:
        data = path.read_bytes()
    except OSError:
        return _error(404, "This pack has no cover image.", "CONTENT_COVER_NOT_FOUND")
    return Response(data, media_type="image/jpeg" if path.suffix == ".jpg" else "image/webp", headers={
        # A cover can be replaced in place without a new pack version, so this is
        # long but not immutable; the response is key-gated, so it stays private.
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/api/content-shelf/retire", dependencies=[Depends(require_admin)])
async def content_shelf_retire(request: Request) -> Any:
    from . import content_delivery
    from .content_packs import _json, PackError

    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return _error(415, "This request requires Content-Type: application/json.")
    try:
        body = _json(await request.body())
    except PackError:
        return _error(422, "Send one unambiguous JSON object.")
    if not isinstance(body, dict):
        return _error(422, "Request body must be a JSON object.")

    pack_id = body.get("pack_id")
    version = body.get("version")
    confirm_latest = bool(body.get("confirm_latest", False))
    release_id = body.get("release_id")
    # A durable ask on the customer's Macs is never coerced from a string: `"false"` is not false.
    remove_from_installs = body.get("remove_from_installs", False)
    if type(remove_from_installs) is not bool:
        return _error(422, "remove_from_installs must be true or false.", "CONTENT_REQUEST_INVALID")

    if not pack_id and not release_id:
        return _error(422, "pack_id or release_id is required.")

    try:
        if release_id and not pack_id:
            status = content_delivery.status()
            target = next((r for r in status.get("releases", []) if r["release_id"] == release_id), None)
            if not target:
                return _error(404, f"No release found with release_id '{release_id}'.", "CONTENT_RELEASE_NOT_FOUND")
            pack_id = target["pack_id"]
            version = target["version"]

        return await run_in_threadpool(
            content_delivery.retire_pack,
            str(pack_id),
            str(version) if version else None,
            confirm_latest=confirm_latest,
            remove_from_installs=remove_from_installs,
        )
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)


@router.post("/api/content-shelf/remove-from-installs", dependencies=[Depends(require_admin)])
async def content_shelf_remove_from_installs(request: Request) -> Any:
    """Ask every Story app to remove a retired pack, or withdraw that ask.

    The same decision `retire` can make in one call, for a pack already retired. Only a retired
    pack may carry it: a live pack is one customers can still install.
    """
    from . import content_delivery
    from .content_packs import _json, PackError

    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return _error(415, "This request requires Content-Type: application/json.")
    try:
        body = _json(await request.body())
    except PackError:
        return _error(422, "Send one unambiguous JSON object.")
    if not isinstance(body, dict):
        return _error(422, "Request body must be a JSON object.")

    enabled = body.get("enabled")
    if type(enabled) is not bool:
        return _error(422, "enabled must be true or false.", "CONTENT_REQUEST_INVALID")
    pack_id = body.get("pack_id")
    version = body.get("version")
    release_id = body.get("release_id")

    if not pack_id and not release_id:
        return _error(422, "pack_id or release_id is required.")

    try:
        if release_id and not pack_id:
            status = content_delivery.status()
            target = next((r for r in status.get("releases", []) if r["release_id"] == release_id), None)
            if not target:
                return _error(404, f"No release found with release_id '{release_id}'.", "CONTENT_RELEASE_NOT_FOUND")
            pack_id = target["pack_id"]
            version = target["version"]

        return await run_in_threadpool(
            content_delivery.set_remove_from_installs,
            str(pack_id),
            str(version) if version else None,
            enabled=enabled,
        )
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)


@router.post("/api/content-shelf/unretire", dependencies=[Depends(require_admin)])
async def content_shelf_unretire(request: Request) -> Any:
    from . import content_delivery
    from .content_packs import _json, PackError

    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return _error(415, "This request requires Content-Type: application/json.")
    try:
        body = _json(await request.body())
    except PackError:
        return _error(422, "Send one unambiguous JSON object.")
    if not isinstance(body, dict):
        return _error(422, "Request body must be a JSON object.")

    pack_id = body.get("pack_id")
    version = body.get("version")
    release_id = body.get("release_id")

    if not pack_id and not release_id:
        return _error(422, "pack_id or release_id is required.")

    try:
        if release_id and not pack_id:
            status = content_delivery.status()
            target = next((r for r in status.get("releases", []) if r["release_id"] == release_id), None)
            if not target:
                return _error(404, f"No release found with release_id '{release_id}'.", "CONTENT_RELEASE_NOT_FOUND")
            pack_id = target["pack_id"]
            version = target["version"]

        return await run_in_threadpool(
            content_delivery.unretire_pack,
            str(pack_id),
            str(version) if version else None,
        )
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)


@router.post("/api/content-shelf/remove", dependencies=[Depends(require_admin)])
async def content_shelf_remove(request: Request) -> Any:
    from . import content_delivery
    from .content_packs import _json, PackError

    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return _error(415, "This request requires Content-Type: application/json.")
    try:
        body = _json(await request.body())
    except PackError:
        return _error(422, "Send one unambiguous JSON object.")
    if not isinstance(body, dict):
        return _error(422, "Request body must be a JSON object.")

    pack_id = body.get("pack_id")
    version = body.get("version")
    confirm = body.get("confirm", False)
    force = body.get("force", False)
    # A destructive decision is never coerced from a string: `"false"` is not false.
    if type(confirm) is not bool:
        return _error(422, "confirm must be true or false.", "CONTENT_REQUEST_INVALID")
    if type(force) is not bool:
        return _error(422, "force must be true or false.", "CONTENT_REQUEST_INVALID")
    release_id = body.get("release_id")

    if not pack_id and not release_id:
        return _error(422, "pack_id or release_id is required.")

    try:
        if release_id and not pack_id:
            status = content_delivery.status()
            target = next((r for r in status.get("releases", []) if r["release_id"] == release_id), None)
            if not target:
                return _error(404, f"No release found with release_id '{release_id}'.", "CONTENT_RELEASE_NOT_FOUND")
            pack_id = target["pack_id"]
            version = target["version"]

        return await run_in_threadpool(
            content_delivery.remove_pack,
            str(pack_id),
            str(version) if version else None,
            confirm=confirm,
            force=force,
        )
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)


@router.post("/api/content-library/retire-version", dependencies=[Depends(require_admin)])
async def content_library_retire_version(request: Request) -> Any:
    """Retire and remove exactly one published version, keeping its ownership record.

    Exact identity only: `pack_id` and `version`, or one `release_id`. A version with no
    strictly newer live release of the same pack needs `force: true`; it is never inferred.
    This never asks a Story app to uninstall anything.
    """
    from . import content_delivery
    from .content_packs import _json, PackError

    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return _error(415, "This request requires Content-Type: application/json.")
    try:
        body = _json(await request.body())
    except PackError:
        return _error(422, "Send one unambiguous JSON object.")
    if not isinstance(body, dict):
        return _error(422, "Request body must be a JSON object.")

    confirm = body.get("confirm", False)
    force = body.get("force", False)
    if type(confirm) is not bool:
        return _error(422, "confirm must be true or false.", "CONTENT_REQUEST_INVALID")
    if type(force) is not bool:
        return _error(422, "force must be true or false.", "CONTENT_REQUEST_INVALID")

    pack_id = body.get("pack_id")
    version = body.get("version")
    release_id = body.get("release_id")
    if not pack_id and not release_id:
        return _error(422, "pack_id and version, or release_id, are required.", "PACK_VERSION_REQUIRED")

    try:
        return await run_in_threadpool(
            content_delivery.remove_release,
            str(pack_id) if pack_id else None,
            str(version) if version else None,
            release_id=str(release_id) if release_id else None,
            confirm=confirm,
            force=force,
        )
    except content_delivery.DeliveryError as exc:
        return _error(exc.status, str(exc), exc.code)


# --------------------------------------------------------------------------
# Content shelf request bodies


async def _json_body(request: Request, fields: dict[str, type]) -> Any:
    from .content_packs import _json, PackError
    # Loopback admin trust must not let a third-party site's simple POST mutate the shelf.
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return _error(415, "This request requires Content-Type: application/json.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4 * 1024**2:
            return _error(413, "Request bodies are limited to 4 MiB.")
        data.extend(chunk)
    try:
        body = _json(bytes(data))
    except PackError:
        return _error(422, "Send one unambiguous JSON object.")
    if (not isinstance(body, dict) or set(body) != set(fields)
            or any(type(body[key]) is not kind for key, kind in fields.items())):
        return _error(422, "Required fields: " + ", ".join(fields) + ". Extra fields are not accepted.")
    return body


# --------------------------------------------------------------------------
# Fleet — the location controllers this gateway aggregates for Story Studio


def _enrich_location(row: dict[str, Any]) -> dict[str, Any]:
    """A location row plus the gateway-side model counts for its provider.

    Keyed on the row's existing `provider_id` — the provider whose models this
    location offers, which is not the same string as the location id and must
    never be derived by prefixing in the client.
    """
    enriched = dict(row)
    provider_id = str(row.get("provider_id") or "")
    definition = registry.definition(provider_id) if provider_id else None
    if definition is None:
        # A location that answers no provider definition has no gateway-side
        # counts; `None` says "unknown", which is not zero.
        enriched.update({
            "models_discovered": None,
            "models_enabled": None,
            "models_publishable": None,
        })
        return enriched
    models = registry.models.models_for(provider_id, include_disabled=True)
    enriched.update({
        "models_discovered": len(models),
        "models_enabled": sum(1 for model in models if model.get("enabled")),
        "models_publishable": sum(
            1 for model in models if registry.models.can_publish(definition, model)
        ),
    })
    return enriched


def _with_last_known_machines(live: list[dict[str, Any]], carried: list[dict[str, Any]],
                              locations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The measured machine rows, plus each carried row beside its own site.

    A carried row belongs to a location that timed out this read, so that site has no live rows
    to sit among; placing it where that site would be keeps the page's default order grouped by
    site. A row naming a location no longer in the roster is dropped, the same way `with_roster`
    drops a removed one. Stable within a site: live rows first, then carried.
    """
    order = {str(row.get("id")): index for index, row in enumerate(locations)}
    kept = [row for row in carried if str(row.get("location_id")) in order]
    if not kept:
        return live
    return sorted(live + kept, key=lambda row: order.get(str(row.get("location_id")), len(order)))


@router.get(
    "/api/settings/operator-keys",
    dependencies=[Depends(require_admin), Depends(require_owner_console_for("Operator key management"))],
)
def operator_keys_list() -> Any:
    """The operator keys this Mac holds — name, scopes, issued, last used, revoked.

    Owner's app window only (`require_owner_console`), like the key it replaces: listing what
    credentials exist is itself owner information. The hashes are never returned.
    """
    return {"keys": operator_key.list_keys(), "scopes": list(operator_key.SCOPES),
            "path": str(operator_key.path())}


@router.post(
    "/api/settings/operator-keys",
    dependencies=[Depends(require_admin), Depends(require_owner_console_for("Operator key management"))],
)
def operator_keys_issue(payload: dict[str, Any]) -> Any:
    """Issue one operator key. Body `{"name", "scopes": [...]}`.

    **The token is in this answer and nowhere else** — only its SHA-256 is stored, so a key that is
    not copied now has to be revoked and reissued.
    """
    try:
        token, record = operator_key.mint(payload.get("name"), payload.get("scopes") or [],
                                          issued_by="gateway-settings")
    except ValueError as error:
        return _error(400, str(error), "BAD_OPERATOR_KEY")
    return {"ok": True, "key": token, "record": record,
            "warning": "This is the only time this key is shown. Copy it now."}


@router.delete(
    "/api/settings/operator-keys/{key_id}",
    dependencies=[Depends(require_admin), Depends(require_owner_console_for("Operator key management"))],
)
def operator_keys_revoke(key_id: str) -> Any:
    """Revoke one key. The record stays — that a credential existed is evidence, not clutter."""
    if not operator_key.revoke(key_id):
        return _error(404, "No such key, or it was already revoked.", "NO_SUCH_OPERATOR_KEY")
    return {"ok": True, "revoked": key_id, "keys": operator_key.list_keys()}


@router.get("/api/fleet", dependencies=[Depends(require_admin_or_scope("read"))])
def fleet_snapshot(force: bool = False) -> dict[str, Any]:
    """Every location, its machines and its in-flight work.

    Read-only and safe to poll: it fans out to each controller with a per-request
    timeout and reports an unreachable one as unreachable rather than failing the
    whole read. One dead location must not hide the others.

    **`force` is what the page's Refresh button sends**, and it is the only thing
    that waits for a fan-out. Without it this is a cache read however old the
    cache is -- the poller owns freshness -- because a read that blocks on every
    controller is a read that times out on a busy fleet. Measured before the
    split: 22.7 s here against the app's 15 s timeout, so the Fleet page loaded
    only when nothing was running.
    """
    data = fleet.snapshot(force=force)
    # `fleet.snapshot()` returns the **cached** dict the catalogue and the
    # background refresher also read. Enriching it in place would persist these
    # gateway-side counts into the cache, so the top-level dict and every location
    # row touched are copied instead.
    out = dict(data)
    out["locations"] = [_enrich_location(row) for row in data.get("locations") or []]
    # **The summary is copied before anything writes to it**, because the cached dict routing
    # reads must not gain the Fleet page's own count of carried rows below.
    out["summary"] = dict(data.get("summary") or {})
    # **The machine rows are copied too, because the reachability history is annotated onto them.**
    # `fleet.snapshot()` returns the cached dict that routing and admission read; writing a
    # settings-dependent verdict into it would make this page's threshold leak into the router and
    # survive until the next fan-out.
    out["machines"] = [dict(row) for row in data.get("machines") or [] if isinstance(row, dict)]
    # Uptime history and the evidence-cited likely cause, read live (a changed flapping threshold
    # shows on this read, not on the next 15 s fan-out). `fleet_history` is the one place both
    # surfaces get them, so the web page and the app cannot say different things.
    fleet_history.annotate(out)
    # **Hub batches still running for work that already finished.** Detection, not polling: it
    # reads the in-flight lists this same fan-out already fetched and matches their ids against the
    # jobs store. Owner-only like every other `/admin/api` read, and it writes onto the copies above
    # for the same reason the history does — the cached snapshot must not carry a settings-dependent
    # answer into routing.
    orphans.annotate(out, store=store)
    # **A slow site's Macs, added last and only to this read's copy.** They are deliberately not in
    # `data["machines"]` (routing, admission, capacity and the history read that list), and they are
    # added after `annotate` so no history verdict or cause is invented for a row nobody observed
    # this time. Each row says when it was last reported and is never counted as online.
    carried = [dict(row) for row in data.get("last_known_machines") or [] if isinstance(row, dict)]
    out["machines"] = _with_last_known_machines(out["machines"], carried, out["locations"])
    out["summary"]["machines_last_known"] = sum(
        1 for row in out["machines"] if row.get("last_known") is True)
    out["summary"]["locations_last_known"] = len({
        str(row.get("location_id")) for row in out["machines"] if row.get("last_known") is True})
    # Read live, never from the cache: hiding a warning kind must show on the next read.
    out["fleet_warnings"] = fleet.warnings_setting()
    # LAN model sharing (2026-10-05): each row's network, and every "Install on every Mac" in progress, live.
    model_share.stamp_networks(out)
    out["model_installs"] = model_share.status()
    # This Gateway's own queue, background (0.2.165) apart: "312 background music waiting" is not a jam.
    jobs = store.stats()
    out["gateway_queue"] = {"waiting": int(jobs["by_state"].get("accepted", 0)),
                            "running": int(jobs["by_state"].get("running", 0)),
                            "background": jobs["background"]}
    return out


@router.post("/api/fleet/controllers/{controller_id}/refresh", dependencies=[Depends(require_admin)])
def fleet_refresh_location(controller_id: str) -> Any:
    """Ask one location now, inside its own bound, and return what was measured.

    The page's Refresh button fans out to every controller; this asks exactly one Mac's site —
    "is this row still amber?" — and answers with that location's fresh machine rows. Each row
    carries its cause, when it was measured and whether it is `current` or `last_known`; a site
    that misses its bound comes back with the plain reason and its Macs carried from the last
    read, marked `last_known` ("Not checked in since HH:MM"), never drawn as a live fault.
    """
    result = fleet.refresh_location(controller_id)
    if result is None:
        return _error(404, "No such location.", "NO_SUCH_LOCATION")
    return result


@router.post("/api/fleet/counters/reset", dependencies=[Depends(require_admin)])
def reset_fleet_counters() -> dict[str, Any]:
    """Every Mac's done/failed/median count from now on (Fleet -> Machines, "Reset counters").

    A baseline, not a deletion: each Hub keeps its whole job history and is asked to count from
    this moment (`activity_since`). A Hub too old to honour it keeps counting everything, and the
    page says so per Mac instead of showing a reset that did not happen.
    """
    return {"counters_since": fleet.reset_counters()}


@router.get("/api/fleet/disk", dependencies=[Depends(require_admin)])
def fleet_disk() -> dict[str, Any]:
    """Every Mac's disk, least free space first, plus this gateway Mac's own.

    Compact, and a cache read like the fleet snapshot: the banner polls it.
    """
    return fleet.disk_summary(fleet.snapshot(allow_stale=True).get("machines") or [])


@router.get("/api/fleet/mac-health", dependencies=[Depends(require_admin_or_scope("read"))])
def fleet_mac_health() -> dict[str, Any]:
    """Unified Mac Health: Hub machines joined with browser-extension worker machines."""
    return fleet.mac_health()


@router.get("/api/fleet/claim-pool", dependencies=[Depends(require_admin)])
def get_fleet_claim_pool() -> dict[str, Any]:
    """Current Direct Pull (claim pool) settings and active lease count."""
    st = claim_pool.pool().status()
    return {
        "ok": True,
        "enabled": st["enabled"],
        "lease_seconds": st["lease_seconds"],
        "resident_starvation_seconds": st["resident_starvation_seconds"],
        "active_leases": len(st["leases"]),
    }


@router.put("/api/fleet/claim-pool", dependencies=[Depends(require_admin)])
def set_fleet_claim_pool(payload: dict[str, Any]) -> Any:
    """Update `fleet-claims.local.json` (`enabled`, `lease_seconds`, `resident_starvation_seconds`)."""
    try:
        claim_pool.write_settings(payload)
    except ValueError as exc:
        return _error(422, str(exc), "CLAIM_POOL_SETTING_INVALID")
    st = claim_pool.pool().status()
    return {
        "ok": True,
        "enabled": st["enabled"],
        "lease_seconds": st["lease_seconds"],
        "resident_starvation_seconds": st["resident_starvation_seconds"],
        "active_leases": len(st["leases"]),
    }


@router.get("/api/fleet/controller-join", dependencies=[Depends(require_admin)])
def fleet_controller_join_status() -> dict[str, Any]:
    """Metadata for the active Hub Controller Join Code (`gwc_...`), never the secret."""
    return pairing.controller_join_status()


@router.post("/api/fleet/controller-join", dependencies=[Depends(require_admin)])
def fleet_controller_join_mint(payload: Any = Body(default=None)) -> Any:
    """Mint a reusable 24h `gwc_...` Hub Controller Join Code."""
    if payload is None:
        body: dict[str, Any] = {}
    elif isinstance(payload, dict):
        body = payload
    else:
        return _error(400, "Request body must be a JSON object.")
    ttl_hours = body.get("ttl_hours", pairing.DEFAULT_CONTROLLER_JOIN_TTL_HOURS)
    url_override = body.get("url")
    if url_override is not None and not isinstance(url_override, str):
        return _error(400, "'url' must be text.")
    try:
        return pairing.mint_controller_join(ttl_hours=ttl_hours, url=url_override)
    except ValueError as exc:
        return _error(400, str(exc))


@router.delete("/api/fleet/controller-join", dependencies=[Depends(require_admin)])
def fleet_controller_join_revoke() -> dict[str, Any]:
    """Revoke any active Hub Controller Join Code immediately."""
    return {"ok": True, "revoked": pairing.revoke_controller_join()}


@router.get("/api/fleet/controllers", dependencies=[Depends(require_admin)])
def fleet_controllers() -> dict[str, Any]:
    return {"controllers": fleet.controllers()}


def _discover_and_seed_controller(
    controller_id: str,
    *,
    seed_installed: bool,
) -> tuple[int | None, str | None, dict[str, Any] | None]:
    discovered: int | None = None
    discovery_error: str | None = None
    provider_id = fleet.provider_id_for(controller_id)
    try:
        result = registry.refresh(provider_id)
        discovered, discovery_error = len(result.models), result.error
    except Exception as exc:  # noqa: BLE001 - the location is added either way
        discovery_error = f"{type(exc).__name__}: {exc}"
    enable_seed: dict[str, Any] | None = None
    if seed_installed and discovery_error is None:
        try:
            enable_seed = fleet.seed_enabled_installed(provider_id)
        except Exception as exc:  # noqa: BLE001 - and never silence about it
            enable_seed = {
                "provider_id": provider_id,
                "error": f"{type(exc).__name__}: {exc}",
            }
    return discovered, discovery_error, enable_seed


@router.post("/api/fleet/controllers", dependencies=[Depends(require_admin)])
def fleet_add_controller(payload: dict[str, Any]) -> Any:
    # Strings only. `str(7)` is "7", which is a valid-looking hostname, so a number
    # sent by mistake used to become a real location at `http://7` — complete with a
    # credential, a place in every probe, and a row to delete by hand.
    for field in ("label", "url", "token", "bundle"):
        value = payload.get(field)
        if value is not None and not isinstance(value, str):
            return _error(400, f"'{field}' must be text.")
    bundle_site_id: str | None = None
    if payload.get("bundle") is not None and str(payload.get("bundle") or "").strip():
        try:
            parsed = fleet.parse_connect_bundle(str(payload.get("bundle") or ""))
        except ValueError as exc:
            return _error(400, str(exc))
        label = str(payload.get("label") or "").strip() or parsed["label"]
        url = parsed["url"]
        token = str(payload.get("token") or "").strip() or parsed["token"]
        bundle_site_id = parsed.get("site_id") or None
    else:
        label = str(payload.get("label") or "")
        url = str(payload.get("url") or "")
        token = str(payload.get("token") or "")
    try:
        row = fleet.add_controller(label, url, token, site_id=bundle_site_id)
    except ValueError as exc:
        return _error(400, str(exc))
    # Discover the new location's models as part of adding it. Nothing refreshes
    # models on a timer, so without this an added controller simply shows none, and
    # "no models" reads as "the location has nothing" rather than "nobody has asked
    # it yet". Discovery is not availability: these arrive disabled, as everything
    # from a remote provider must.
    discovered, discovery_error, enable_seed = _discover_and_seed_controller(
        str(row.get("id") or ""),
        seed_installed=bool(row.get("created")),
    )
    # Check the credential as part of adding, not later: both of a controller's
    # credentials reach every route this gateway calls, so an over-privileged one
    # behaves perfectly and is never noticed. Reported now, while the token is
    # still in the person's hand.
    return {
        "controller": row,
        # **The row the page inserts at once**, in the shape a fleet read carries, marked pending: the
        # first fan-out that includes it takes as long as the slowest controller, and until then the
        # page must show the location it was just told exists ("Just added — reading its Macs…").
        "location": fleet.pending_location(row),
        "credential": fleet.credential_scope_for(str(row.get("id") or "")),
        "discovered": discovered,
        "discovery_error": discovery_error,
        "enable_seed": enable_seed,
        "controllers": fleet.controllers(),
    }


@router.post("/api/fleet/controllers/enroll")
def fleet_enroll_controller(
    payload: dict[str, Any],
    request: Request,
    authorization: str | None = Header(default=None),
) -> Any:
    """Remote-accessible Hub self-enrollment authenticated by a `gwc_...` Controller Join Code."""
    if guest_identity(request) is not None:
        return _error(403, "A guest account may only use the Create page.", "GUEST_NOT_ALLOWED")
    if not pairing.verify_controller_join(authorization):
        return _error(401, "The controller join code is missing, invalid, expired, or revoked.",
                      "CONTROLLER_JOIN_REFUSED")
    if not isinstance(payload, dict):
        return _error(400, "Request body must be a JSON object.")
    for field in ("label", "url", "token", "site_id"):
        value = payload.get(field)
        if value is not None and not isinstance(value, str):
            return _error(400, f"'{field}' must be text.")
    label = str(payload.get("label") or "").strip()
    url = str(payload.get("url") or "").strip()
    token = str(payload.get("token") or "").strip()
    site_id = str(payload.get("site_id") or "").strip()
    if not token:
        return _error(400, "A Hub fleet token is required.")
    try:
        clean_url = fleet._validate_address(url)
    except ValueError as exc:
        return _error(400, str(exc))

    if not pairing.record_controller_join_use(authorization):
        return _error(401, "The controller join code is missing, invalid, expired, or revoked.",
                      "CONTROLLER_JOIN_REFUSED")

    existing = fleet.find_controller_by_site_id(site_id) if site_id else None
    try:
        if existing is not None:
            row = fleet.replace_address(
                str(existing["id"]),
                clean_url,
                token,
                site_id=site_id,
                label=label or None,
            )
            if row is None:
                row = fleet.add_controller(label, clean_url, token, site_id=site_id or None)
        else:
            row = fleet.add_controller(label, clean_url, token, site_id=site_id or None)
    except ValueError as exc:
        return _error(400, str(exc))

    controller_id = str(row.get("id") or "")
    discovered, discovery_error, enable_seed = _discover_and_seed_controller(
        controller_id,
        seed_installed=True,
    )
    claim_pool_settings = claim_pool.auto_enable_on_enroll()
    return {
        "ok": True,
        "controller_id": controller_id,
        "controller": row,
        "discovered": discovered,
        "discovery_error": discovery_error,
        "enable_seed": enable_seed,
        "claim_pool": claim_pool_settings,
    }


def _rebind_refresh_background(provider_id: str) -> None:
    try:
        registry.refresh(provider_id)
    except Exception:  # noqa: BLE001 - background refresh must never crash
        pass


@router.post("/api/fleet/controllers/{controller_id}/rebind")
def fleet_rebind_controller(
    controller_id: str,
    payload: dict[str, Any],
    request: Request,
    authorization: str | None = Header(default=None),
) -> Any:
    """Remote-accessible ephemeral port / IP rebind authenticated by the controller's own fleet token."""
    if guest_identity(request) is not None:
        return _error(403, "A guest account may only use the Create page.", "GUEST_NOT_ALLOWED")
    bearer = (authorization or "").strip()
    presented = bearer[7:].strip() if bearer.lower().startswith("bearer ") else ""
    expected = fleet.fleet_token_for(controller_id)
    if not presented or not expected or not secrets.compare_digest(presented, expected):
        return _error(401, "Invalid or missing controller fleet token.", "CONTROLLER_REBIND_REFUSED")
    if not isinstance(payload, dict):
        return _error(400, "Request body must be a JSON object.")
    for field in ("url", "site_id"):
        value = payload.get(field)
        if value is not None and not isinstance(value, str):
            return _error(400, f"'{field}' must be text.")
    url = str(payload.get("url") or "").strip()
    site_id = payload.get("site_id")
    try:
        result = fleet.rebind_controller(controller_id, url, site_id=site_id)
    except ValueError as exc:
        return _error(400, str(exc))
    if result is None:
        return _error(404, "No such controller.")
    if result.get("changed"):
        thread = threading.Thread(
            target=_rebind_refresh_background,
            args=(fleet.provider_id_for(controller_id),),
            name=f"fleet-rebind-refresh-{controller_id}",
            daemon=True,
        )
        thread.start()
    return {
        "ok": True,
        "controller_id": controller_id,
        "url": result["url"],
        "changed": bool(result.get("changed")),
        "controller": result,
    }


@router.post("/api/fleet/controllers/{controller_id}/resume", dependencies=[Depends(require_admin)])
def fleet_resume(controller_id: str) -> Any:
    """Un-pause a location, deliberately, without touching its identity or its decisions.

    Q7's other half: the owner chose *"pause after 7 days, never auto-remove"*, and a pause with
    no resume is a removal with extra steps. This clears the clock and the pause — the row, its
    credential and every per-model enable decision were never touched, so the site comes back
    exactly as it was.
    """
    row = fleet.resume_location(controller_id)
    if row is None:
        return _error(404, "No such controller.")
    return {"controller": row, "controllers": fleet.controllers()}


def pause_actor(request: Request) -> str:
    """Who is making this hand-pause, as the Fleet page will name them.

    `"owner"` is reserved for the app's own signed-in session — the door a person uses. Every other
    admitted caller is named by the evidence this Gateway actually holds, never by a generic phrase:
    a declared `X-Actor` names an agent or operator, else `an API key` for the bearer door, else
    `a local API client (no credential)` for loopback without one. A caller cannot claim to be the
    owner: `owner`, `you` and `me` are refused as declarations, because the reason is stored once and
    read back on the owner's own page.
    """
    declared = " ".join(str(request.headers.get("x-actor") or "").split())[:60]
    cookies = getattr(request, "cookies", None) or {}
    identity = admin_session.session(cookies.get(admin_session.COOKIE))
    if declared and declared.lower() not in {"owner", "you", "me"}:
        return declared
    if identity is not None and identity.get("role") == "owner":
        return "owner"
    if str(request.headers.get("authorization") or "").lower().startswith("bearer "):
        return "an API key"
    return "a local API client (no credential)"


@router.post("/api/fleet/controllers/{controller_id}/pause", dependencies=[Depends(require_admin)])
def fleet_pause(controller_id: str, request: Request) -> Any:
    """**Pause a location by hand** (`local` is this Mac). It gets no new work: routing, late binding and
    retry-elsewhere skip it, while jobs already running there finish. Kept across restarts; the automatic
    outage resume never lifts it — only `/resume` does. Nothing is removed, so it comes back as it was.

    The row records **who** paused it (`pause_actor`), so an agent's pause never reads "Paused by you".
    """
    row = fleet.set_owner_pause(controller_id, True, actor=pause_actor(request))
    if row is None:
        return _error(404, "No such controller.")
    return {"controller": row, "controllers": fleet.controllers()}


@router.put("/api/fleet/controllers/{controller_id}/address", dependencies=[Depends(require_admin)])
def fleet_replace_address(controller_id: str, payload: dict[str, Any]) -> Any:
    """**Re-point a location at a new address, keeping its identity and its decisions.**

    A3 step 4, and the difference from remove-then-add is the whole reason it exists: when a
    controller is replaced by promoting one of its nodes, the new head has a different address and
    a different controller id, so adding it makes a *second* location and orphans the first one's
    credential and every per-model enable decision. A rehearsal measured it — after a handover the
    replacement row published `model_id: null` and `locations_enabled: null`, because it had
    inherited nothing.

    The row id, and therefore the provider id Story's presets and the operator's ticks are keyed on,
    is preserved. The **site id is cleared**: it named the identity of the Mac that used to answer
    here, and carrying it to a different Mac is the shared-identity defect `_stable_identity`
    exists to prevent. The next probe fills in the new one.
    """
    try:
        row = fleet.replace_address(controller_id, str(payload.get("url") or ""),
                                    str(payload.get("token") or ""))
    except ValueError as exc:
        return _error(400, str(exc))
    if row is None:
        return _error(404, "No such controller.")
    # The models must be re-read: a different Mac may offer a different set, and the per-model
    # enable decisions this action exists to preserve only mean something against what it offers.
    discovered: int | None = None
    discovery_error: str | None = None
    try:
        discovered = len(registry.refresh(fleet.provider_id_for(controller_id)).models)
    except Exception as exc:  # noqa: BLE001 - re-pointing is the job here
        discovery_error = str(exc)[:300]
    return {
        "controller": row,
        "discovered": discovered,
        "discovery_error": discovery_error,
        "controllers": fleet.controllers(),
    }


@router.put("/api/fleet/controllers/{controller_id}/credential", dependencies=[Depends(require_admin)])
def fleet_set_credential(controller_id: str, payload: dict[str, Any]) -> Any:
    """Replace a location's credential without touching anything else."""
    try:
        row = fleet.set_token(controller_id, str(payload.get("token") or ""))
    except ValueError as exc:
        return _error(400, str(exc))
    if row is None:
        return _error(404, "No such controller.")
    # A different credential can legitimately see different models — a fleet token
    # scoped to fewer routes, or one minted after the controller gained a model.
    discovered: int | None = None
    try:
        discovered = len(registry.refresh(fleet.provider_id_for(controller_id)).models)
    except Exception:  # noqa: BLE001 - replacing the credential is the job here
        pass
    return {
        "controller": row,
        "credential": fleet.credential_scope_for(controller_id),
        "discovered": discovered,
        "controllers": fleet.controllers(),
    }


@router.delete("/api/fleet/controllers/{controller_id}", dependencies=[Depends(require_admin)])
def fleet_remove_controller(controller_id: str) -> Any:
    if not fleet.remove_controller(controller_id, store=store):
        return _error(404, "No such controller.")
    return {"ok": True, "removed": controller_id, "controllers": fleet.controllers()}


@router.delete(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}",
    dependencies=[Depends(require_admin)],
)
def fleet_remove_machine(controller_id: str, machine_id: str, force: bool = False) -> Any:
    """Remove one node entirely from the Gateway (and unregister/revoke on its controller Hub)."""
    if machine_id == fleet.LOCAL_ID:
        return _error(400, "Cannot remove a controller's own Mac individually; remove the location instead.",
                      "CANNOT_REMOVE_CONTROLLER_LOCAL")
    if controller_id != fleet.LOCAL_ID and not any(c.get("id") == controller_id for c in fleet._read()):  # noqa: SLF001
        return _error(404, "No such controller.")
    hub_result: dict[str, Any] | None = None
    try:
        hub_result = startup_control.unregister_node(controller_id, machine_id)
    except startup_control.StartupError as error:
        code = str(error.body.get("code") or "")
        if code == "NODE_NOT_FOUND":
            hub_result = {"ok": True, "removed": False, "already_gone": True, "machine": machine_id}
        elif force and code in {"CONTROLLER_UNREACHABLE", "HUB_TOO_OLD", "NODE_UNREACHABLE"}:
            hub_result = {"ok": False, "forced_local": True, "code": code, "detail": error.body.get("detail")}
        else:
            body = dict(error.body)
            if code in {"CONTROLLER_UNREACHABLE", "HUB_TOO_OLD", "NODE_UNREACHABLE"}:
                body["can_force"] = True
            return JSONResponse(status_code=error.status, content=body)
    purged = fleet.remove_node(controller_id, machine_id, store=store)
    # **The tombstone is what makes "removed" true on the next read.** Force removal purges this
    # Gateway's records, but a controller that could not unregister the node still reports it, so
    # the row was rebuilt seconds later and the success response was true only here. Marked for
    # every controller-side removal; a machine that reports again after this clears it (a sold Mac
    # never does), and Undo clears it here.
    if controller_id != fleet.LOCAL_ID:
        fleet.retired_nodes.mark(controller_id, machine_id)
        fleet.invalidate()
    sentence = fleet.removal_sentence(machine_id, hub_result)
    return {
        "ok": True,
        "controller_id": controller_id,
        "machine_id": machine_id,
        "hub": hub_result,
        "purged": purged,
        "removed_here_only": bool(hub_result and hub_result.get("forced_local")),
        "sentence": sentence,
    }


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/undo-remove",
    dependencies=[Depends(require_admin)],
)
def fleet_undo_remove_machine(controller_id: str, machine_id: str) -> Any:
    """Put a machine removed here back on the next read. The site side is untouched."""
    cleared = fleet.retired_nodes.clear(controller_id, machine_id)
    fleet.invalidate()
    return {
        "ok": True,
        "cleared": cleared,
        "sentence": (f"{machine_id} will appear again on the next Fleet read."
                     if cleared else f"{machine_id} was not marked as removed here."),
    }


@router.post(
    "/api/fleet/controllers/{controller_id}/nodes/connect",
    dependencies=[Depends(require_admin)],
)
def fleet_connect_node(controller_id: str, payload: dict[str, Any] | None = None) -> Any:
    """Ask a controller Hub for a fresh join token (or direct reconnect) for a Mac."""
    if controller_id != fleet.LOCAL_ID and not any(c.get("id") == controller_id for c in fleet._read()):  # noqa: SLF001
        return _error(404, "No such controller.")
    data = payload or {}
    try:
        return startup_control.connect_node(
            controller_id,
            name=str(data.get("name") or "") or None,
            address=str(data.get("address") or "") or None,
        )
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.patch("/api/fleet/controllers/{controller_id}", dependencies=[Depends(require_admin)])
def fleet_rename_controller(controller_id: str, payload: dict[str, Any]) -> Any:
    """Rename a location -- any location, at any time.

    Only the label changes. The controller id, its address, its token and whether
    it is enabled are all untouched, so renaming can never require re-entering a
    credential. `local` is accepted here too: this Mac sits in the same list and
    is renamed the same way.
    """
    try:
        row = fleet.rename_controller(controller_id, str(payload.get("label") or ""))
    except ValueError as exc:
        return _error(400, str(exc))
    if row is None:
        return _error(404, "No such controller.")
    return {"controller": row, "controllers": fleet.controllers()}


@router.post("/api/fleet/controllers/{controller_id}/test", dependencies=[Depends(require_admin)])
def fleet_test_controller(controller_id: str, payload: dict[str, Any] | None = None) -> Any:
    """Connection test: identity, role and release, straight from the controller.

    **An optional `url` (and `token`) tests a *candidate* address instead, storing nothing** — the
    "test first" step of a handover (`PUT .../address`): probe where the replacement head is going
    to be before the roster is re-pointed at it. A blank `token` keeps the stored credential, the
    same rule the re-point itself uses. The address is validated exactly as a re-point validates it.
    """
    row = next((c for c in fleet._read() if c.get("id") == controller_id), None)  # noqa: SLF001
    if row is None:
        return _error(404, "No such controller.")
    payload = payload or {}
    url = str(row["url"])
    token = fleet._token_for(controller_id)  # noqa: SLF001
    if str(payload.get("url") or "").strip():
        try:
            url = fleet._validate_address(str(payload["url"]))  # noqa: SLF001
        except ValueError as exc:
            return _error(400, str(exc))
        token = str(payload.get("token") or "").strip() or token
    # The credential comes from the store, not the roster: the roster deliberately
    # holds no secrets, so reading a token off the row probed with an empty one and
    # reported every correctly configured controller as unreachable.
    probed = fleet._probe(url, token)  # noqa: SLF001
    return {
        "id": controller_id,
        "url": url,
        "reachable": probed["reachable"],
        "error": probed["error"],
        "role": probed["role"],
        "version": probed["version"],
        "machines": len(probed["machines"]),
        "nodes": len(probed["nodes"]),
        "latency_ms": probed["latency_ms"],
        # Only when it answered: an unreachable controller has no scope to report,
        # and a second doomed request would just add the same timeout to the wait.
        "credential": (
            fleet.credential_scope(url, token)
            if probed["reachable"]
            else {"scope": "unknown", "detail": "Not reachable, so the credential was not checked."}
        ),
    }


def _fleet_job_action(
    controller_id: str, modality: str, batch_id: str, item_index: int = 0,
    *, location: dict[str, Any] | None = None,
) -> Any:
    """Resolve a location into the adapter and request that acts on one batch.

    Shared by cancel and retry so the two can never disagree about which
    controller, which credential and which route a batch belongs to — the mistake
    that matters, because a job action aimed at the wrong Hub is either a no-op or
    someone else's work. Returns `(definition, location, request)` on success, or a
    JSON error response to return as-is.

    `location` is passed by the orphan auto-stop, which already holds the row from the fan-out it
    is reading. A caller that omits it gets the usual snapshot lookup; the lookup is skipped there
    because that caller runs **inside** `fleet._refresh`, and asking the snapshot for a fleet while
    the fleet is being built is at best a second fan-out and at worst a wait on ourselves.
    """
    if modality not in MODALITIES:
        return _error(422, f"modality must be one of {', '.join(MODALITIES)}")
    if location is None:
        # `allow_stale`: this is a click, and a live probe of every controller to find
        # one url would make the action wait on the whole fleet. The page has just read
        # the snapshot, so it is warm.
        location = next(
            (
                row
                for row in (fleet.snapshot(allow_stale=True).get("locations") or [])
                if str(row.get("id")) == controller_id
            ),
            None,
        )
    if location is None:
        return _error(404, "No such location.")
    provider_id = str(location.get("provider_id") or "")
    definition = registry.definition(provider_id)
    if definition is None:
        return _error(404, f"no provider '{provider_id}'")
    request = BackendRequest(
        provider_id=provider_id,
        model_id="",
        modality=modality,
        params={},
        values=registry.credentials.resolved(provider_id),
        # The address the Fleet page already carries, so the credential and the
        # route are aimed at the same controller. Never this Mac's Hub by default.
        base_url=str(location.get("url") or ""),
        display_name=definition.display_name,
        upstream_job_id=batch_id,
        upstream_item_index=item_index,
    )
    return definition, location, request


def cancel_fleet_batch(location: dict[str, Any], batch_id: str,
                       modality: str) -> dict[str, Any]:
    """Ask one controller's Hub to stop one batch. Raises `AdminError` on refusal.

    The one implementation behind the Fleet Stop button and the orphan auto-stop, so the two can
    never aim at different controllers or read the Hub's answer differently.
    """
    resolved = _fleet_job_action(str(location.get("id") or ""), modality, batch_id,
                                 location=location)
    if not isinstance(resolved, tuple):
        # Keep the helper's own refusal sentence rather than a generic one: it names the exact
        # reason (no such location, no provider, a modality nothing serves).
        try:
            detail = json.loads(bytes(resolved.body)).get("detail")
        except (TypeError, ValueError, AttributeError):
            detail = None
        raise AdminError(getattr(resolved, "status_code", 400) or 400,
                         str(detail or "The location or modality is not valid."))
    definition, _location, request = resolved
    # `getattr`, not a protocol check: "this lane cannot cancel upstream" is an
    # answer to report, and most adapters issue a one-shot request with no remote
    # state to stop.
    cancel = getattr(adapter_for(definition), "cancel", None)
    if cancel is None:
        raise AdminError(400, f"{definition.display_name} cannot cancel work upstream.")
    try:
        return cancel(request)
    except BackendError as exc:
        raise AdminError(exc.status, exc.detail, exc.code) from exc


@router.post(
    "/api/fleet/controllers/{controller_id}/jobs/{batch_id}/cancel",
    dependencies=[Depends(require_admin)],
)
def fleet_cancel_job(controller_id: str, batch_id: str, payload: dict[str, Any]) -> Any:
    """Ask a location's Hub to stop a batch this gateway can see running.

    **The Hub owns the work, so this is a request, not a result.** Its answer says
    what it actually did — `queued_cancelled`, `running_signalled`,
    `running_pending` — and those are passed through rather than flattened into a
    boolean, because a worker that has already accepted an item cannot be promised
    to stop. Cancelling only locally is how a batch keeps running at the location
    while the caller is told it was stopped, which is why this goes through the
    same adapter the worker uses instead of marking a row here.

    `modality` picks the route: transcription batches live at
    `/api/hub/transcription/jobs` and are invisible to the shared jobs route, so a
    cancel aimed at the wrong one answers 404 at the Hub.

    **`orphan_stop: true` is the orphaned-batch Stop, and it carries a guard.** The Gateway offers
    that button only for a batch no current Gateway job owns, and only when the job's own record
    proves its work was kept (`orphans._stop_guard`). The guard is checked here as well as in the
    page, because "the button was not drawn" is not a refusal: a stale tab or a replayed request
    must not stop a batch whose result exists only on that Hub. An ordinary cancel (from Jobs) keeps
    its previous meaning and does not pass this flag. An orphan Stop is written to the startup audit
    (`switch: "manual"`), so it appears in the Fleet page's "Recent automatic stops" list beside the
    ones a switch made — a stop nobody can see afterwards is worse than none.
    """
    modality = str(payload.get("modality") or "").strip()
    if modality not in MODALITIES:
        return _error(422, f"modality must be one of {', '.join(MODALITIES)}")
    # The row the page just read, with the address and credential already resolved for it.
    location = next(
        (row for row in (fleet.snapshot(allow_stale=True).get("locations") or [])
         if str(row.get("id")) == controller_id),
        None,
    )
    if location is None:
        return _error(404, "No such location.")
    verdict = None
    if payload.get("orphan_stop") is True:
        verdict = _orphan_stop_verdict(location, batch_id)
        if verdict is None:
            return _error(409, "This batch is not one of the Gateway's running batches any more.")
        if verdict.get("classification") != "orphan_superseded":
            return _error(409, "This batch is not an orphan — its work is still the Gateway's.")
        if not verdict["stop"]["allowed"]:
            return _error(409, verdict["stop"]["reason"])
    try:
        result = cancel_fleet_batch(location, batch_id, modality)
    except AdminError as exc:
        return _error(exc.status, exc.detail, exc.code)
    if verdict is not None:
        # **A Stop the owner pressed belongs in the same list as the automatic ones**, marked
        # manual: a stop nobody can see afterwards is worse than none, whether a person pressed
        # the button or a switch did. `orphans.recent_stops` lists `orphan_stop` rows for exactly
        # that reason, and the `switch` field is what tells the two apart.
        startup_control.audit(
            "orphan_stop", controller=str(location.get("id") or ""), batch=batch_id,
            modality=modality, job=(verdict.get("job") or {}).get("id"),
            reason=verdict["stop"]["reason"], requested_by="admin", switch="manual",
            result=result,
        )
    return {"batch_id": batch_id, "location": location.get("label"), "result": result}


def _orphan_stop_verdict(location: dict[str, Any], batch_id: str) -> dict[str, Any] | None:
    """The orphan entry for one batch at one site, or `None` when no checked read shows it."""
    result = orphans.analyse([location], store=store)
    state = result["by_location"].get(str(location.get("id"))) or {}
    if not state.get("checked"):
        return None
    return next((entry for entry in state["orphans"] if entry["batch_id"] == batch_id), None)


@router.post(
    "/api/fleet/controllers/{controller_id}/jobs/{batch_id}/items/{item_index}/retry",
    dependencies=[Depends(require_admin)],
)
def fleet_retry_job_item(
    controller_id: str, batch_id: str, item_index: int, payload: dict[str, Any]
) -> Any:
    """Ask a location's Hub to re-queue one failed item of a batch.

    **The Hub refuses most of what a page could ask for, and that is the useful
    part.** Only an item in state `error` is retried: a queued/running/done or
    cancelled item, a cancelled batch, and an `uncertain` item all answer 400 with
    their own message — an uncertain one must be discarded first, and discard
    exists only on the jobs path. The Hub's refusal is returned as its own
    sentence, never translated into a generic failure.
    """
    resolved = _fleet_job_action(
        controller_id, str(payload.get("modality") or "").strip(), batch_id, item_index
    )
    if not isinstance(resolved, tuple):
        return resolved
    definition, location, request = resolved
    retry = getattr(adapter_for(definition), "retry", None)
    if retry is None:
        return _error(400, f"{definition.display_name} cannot retry work upstream.")
    try:
        result = retry(request)
    except BackendError as exc:
        return _error(exc.status, exc.detail, exc.code)
    return {
        "batch_id": batch_id,
        "item_index": item_index,
        "location": location.get("label"),
        "result": result,
    }


# ---------------------------------------------------------------------------
# Startup control — what each Mac starts when it starts, seen and changed from here
#
# `/api/fleet` carries a `startup` object on every machine row. These routes change it:
# "Start services on startup", "Start at login", and starting or restarting a Mac's services.
# Each goes to the Mac's *controller* with the Fleet token this gateway already holds (the same
# credential as every other fleet action), is relayed to the node, and is refused by the node
# while work is running unless `force` is true. Every request is appended to the audit log.
# ---------------------------------------------------------------------------

@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/startup",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_startup(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Change one Mac's startup setting, or start/restart its services.

    Body: `{"action": "set_start_services_on_launch" | "set_open_at_login" | "start_services" |
    "restart_services", "value": true|false (the two setters), "force": true|false}`. The answer is
    the Hub's own: `state` is `applied`, `queued` (the app collects it on its next check),
    `handed_to_app` (a restart), `already_running`, or `failed` with the app's reason. A refusal keeps
    the Hub's status and code - `WORK_IN_PROGRESS` (409, with the running/queued counts) is the one a
    restart meets on a busy Mac - and a Mac with no Hub running is `NODE_UNREACHABLE` with
    `reason: no_hub`, which no remote action can fix.
    """
    try:
        return startup_control.request(
            controller_id, machine_id, payload.get("action"), payload.get("value"),
            payload.get("force", False),
        )
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/name",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_rename(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Rename one Mac. Body `{"name": "…"}` (1-120 characters).

    Relayed through the Mac's controller, which renames it on the Mac itself and then in its roster
    (`startup_control.rename`). Answers `{"ok": true, "node", "name"}`, or the controller's refusal:
    `NODE_UNREACHABLE` / `NODE_REFUSED` (the Mac keeps its name), `HUB_TOO_OLD`, `BAD_NAME`.
    """
    try:
        return startup_control.rename(controller_id, machine_id, payload.get("name"))
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/pause",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_pause(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Pause or resume one Mac by hand. Body `{"paused": true|false}`.

    Relayed through the Mac's controller, which keeps the flag in its roster and sends that Mac no new
    work (`startup_control.set_node_pause`); jobs already running there finish. Answers the controller's
    `{"ok": true, "node", "paused"}`, or its refusal: `HUB_TOO_OLD` (needs Studio Hub 0.6.135),
    `NODE_UNKNOWN`, `CONTROLLER_REFUSED`.
    """
    try:
        return startup_control.set_node_pause(controller_id, machine_id, payload.get("paused"))
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post("/api/fleet/work-policy", dependencies=[Depends(require_admin)])
def fleet_set_work_policy(payload: dict[str, Any]) -> Any:
    """Apply one order to the listed {controller_id, machine_id} pairs, independently."""
    machines, order = payload.get("machines"), payload.get("priority_order")
    valid_order = (isinstance(order, list)
                   and all(isinstance(item, str) and item in startup_control.WORK_PRIORITY_FUNCTIONS for item in order)
                   and len(order) == len(set(order)))
    valid_machines = (isinstance(machines, list) and bool(machines)
                      and all(isinstance(row, dict) and set(row) == {"controller_id", "machine_id"}
                              and all(isinstance(row[key], str) and row[key].strip() for key in row)
                              for row in machines))
    if set(payload) != {"machines", "priority_order"} or not valid_order or not valid_machines:
        return _error(400, "Provide priority_order and a non-empty machines list of controller_id and machine_id pairs.",
                      "BAD_WORK_POLICY_REQUEST")
    if len({(row["controller_id"], row["machine_id"]) for row in machines}) != len(machines):
        return _error(400, "Each Mac may appear only once.", "BAD_WORK_POLICY_REQUEST")
    from concurrent.futures import ThreadPoolExecutor

    def apply_one(row: dict[str, str]) -> dict[str, Any]:
        result = {**row}
        try:
            answer = startup_control.set_node_work_policy(row["controller_id"], row["machine_id"], order)
            if answer.get("ok") is False:
                result.update(status="refused", code=answer.get("code"),
                              detail=answer.get("detail") or "The Mac refused the order.")
            elif answer.get("queued") is True:
                result.update(status="queued", detail=answer.get("detail") or "Queued for the next check-in.")
            elif answer.get("priority_order") == order:
                result.update(status="applied", detail="Applied and confirmed by the Mac.")
            else:
                result.update(status="refused", detail=answer.get("detail") or "The Mac did not confirm this order.")
        except startup_control.StartupError as error:
            result.update(status="refused", code=error.body.get("code"),
                          detail=error.body.get("detail") or "The Mac refused the order.")
        except Exception as error:
            result.update(status="refused", detail=f"Could not complete the request ({type(error).__name__}).")
        return result

    # In parallel: one slow or silent Mac must not hold the answer for the whole fleet.
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {"results": list(pool.map(apply_one, machines))}


@router.get(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/work-policy",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_work_policy(controller_id: str, machine_id: str) -> Any:
    """Read one Mac's rankable local functions and saved work order."""
    try:
        return startup_control.get_node_work_policy(controller_id, machine_id)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.get(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/memory/admission",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_memory_admission(controller_id: str, machine_id: str, model: str, mode: str | None = None) -> Any:
    """Read one model's effective RAM admission on one Mac, with its revision."""
    try:
        return startup_control.get_node_memory_admission(controller_id, machine_id, model, mode)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.put(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/memory/admission",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_set_memory_admission(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Change or reset one model's RAM limits on one Mac; the Hub validates and checks the revision."""
    try:
        answered = startup_control.set_node_memory_admission(controller_id, machine_id, payload)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)
    return JSONResponse(status_code=202 if answered.get("outcome") == "pending" else 200, content=answered)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/work-policy",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_set_work_policy(
    controller_id: str, machine_id: str, payload: dict[str, Any]
) -> Any:
    """Replace one Mac's ranked work order or switch one of its functions on or off."""
    if set(payload) == {"preferred_work"}:
        try:
            return startup_control.set_node_preferred_work(controller_id, machine_id, payload["preferred_work"])
        except startup_control.StartupError as error:
            return JSONResponse(status_code=error.status, content=error.body)
    if set(payload) == {"function_enabled"}:
        try:
            return startup_control.set_node_function_enabled(
                controller_id, machine_id, payload.get("function_enabled")
            )
        except startup_control.StartupError as error:
            return JSONResponse(status_code=error.status, content=error.body)
    if set(payload) != {"priority_order"}:
        return _error(400, "provide only priority_order, function_enabled or preferred_work", "BAD_PRIORITY_ORDER")
    try:
        return startup_control.set_node_work_policy(
            controller_id, machine_id, payload.get("priority_order")
        )
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/workstation",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_workstation(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Change one Mac's Lite Mode (internally "workstation"). Body: any subset of `startup_control.WORKSTATION_SETTINGS`.

    Relayed through the Mac's controller (`startup_control.set_node_workstation`); `machine_id` may be
    `local` or the controller's own Mac. Answers the controller's `{"ok": true, "node", "workstation"}`, or
    its refusal (`BAD_SETTING`, `NODE_UNKNOWN`, `NODE_UNREACHABLE`, `NODE_REFUSED`), or `HUB_TOO_OLD`.
    """
    try:
        return startup_control.set_node_workstation(controller_id, machine_id, payload)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/render-while-paused",
    # Owner's switch, like the render opt-in above: the app on its Mac or the owner's signed-in
    # browser, never the key Story Studio also holds.
    dependencies=[Depends(require_owner)],
)
def fleet_machine_render_while_paused(
    controller_id: str, machine_id: str, payload: dict[str, Any]
) -> Any:
    """Let (or stop letting) ONE Mac's own pause exempt final rendering. Body `{"enabled": true|false}`.

    Owner, 2026-10-28. Off by default, and off is the behaviour every Mac had before it existed: a
    paused Mac renders nothing. On, a paused Mac still assembles the final videos it is already
    allowed to render, while every other function stays refused. It does not touch the pause, the
    render opt-in, Lite Mode, drain, maintenance or quarantine — it only answers whether the pause
    itself stops final render. Relayed through the Mac's controller
    (`startup_control.set_node_render_while_paused`); the answer says whether it was taken.
    """
    if set(payload) != {"enabled"}:
        return _error(400, "provide only enabled", "BAD_RENDER_WHILE_PAUSED")
    if not isinstance(payload.get("enabled"), bool):
        return _error(400, "enabled must be true or false", "BAD_RENDER_WHILE_PAUSED")
    try:
        return startup_control.set_node_render_while_paused(
            controller_id, machine_id, payload["enabled"])
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.get("/api/fleet/remote-rendering", dependencies=[Depends(require_admin)])
def fleet_remote_rendering() -> Any:
    """The Remote final rendering page: every Mac publishing `video.final_render`, same network first.

    Each row: machine, chip, memory, `idle_state` (`idle`/`busy`/`offline`/`not_ready`), `network`
    (`same_network`/`other_lan`/`tailscale`/`unknown`, from the address the fleet already published),
    the owner's switch (`opted_in`, default off) and the Hub's own word (`hub_accepting`). Also the newest
    routed renders with `unqualified: true` on those sent to an owner-accepted Mac.
    """
    return render_optin.listing(store)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/render-optin",
    # Owner's switch: the app on its Mac or the owner's signed-in browser, never the key Story also holds.
    dependencies=[Depends(require_owner)],
)
def fleet_machine_render_optin(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Allow (or stop allowing) remote final rendering, untested, on one Mac. Body `{"enabled": true|false}`.

    Switching on is relayed through the Mac's controller first and only kept if the Hub took it; switching
    off takes effect here at once and is then relayed. Answers `{"ok", "opted_in", "relayed", ...}`, or the
    controller's refusal (`HUB_TOO_OLD`, `RENDER_AUTHORITY_UNSUPPORTED`, `NODE_UNREACHABLE`, `NOT_A_RENDER_MAC`).
    """
    if set(payload) != {"enabled"}:
        return _error(400, "provide only enabled", "BAD_RENDER_OPTIN")
    try:
        return render_optin.set_optin(controller_id, machine_id, payload.get("enabled"))
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/model-packages/{package_id}/download",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_install_model(controller_id: str, machine_id: str, package_id: str) -> Any:
    """Install a model on one Mac (owner decision 2026-10-04). Relayed through the Mac's controller.

    Answers `{"ok": true, "node", "run": {"id", "state", "total_bytes", ...}}`, or the Mac's refusal in its
    own words (unknown package, shelved, not enough disk, not enough memory), `NODE_UNREACHABLE`,
    `NODE_REFUSED` (that Mac's Hub is too old) or `HUB_TOO_OLD` (the controller needs Studio Hub 0.6.143).
    """
    try:
        return startup_control.install_model(controller_id, machine_id, package_id)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.get(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/model-presets",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_model_presets(controller_id: str, machine_id: str) -> Any:
    """One Mac's install screen, as its own Hub computed it (owner decision 2026-10-28).

    The answer is relayed unchanged: `memoryGb`, the free space on the models' own volume, the four
    presets with each one's installed count and cost, and every model grouped by job. The Gateway
    does not compute a second projection - a preset's "9 of 10" is the Hub's count of its own
    verified receipts, and a model's floor is its manifest's. An offline Mac answers
    `NODE_UNREACHABLE` in its own words, so one sleeping Mac never blanks the page.
    """
    try:
        return startup_control.model_presets(controller_id, machine_id)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/model-preset",
    # Owner-only: a preset decides what a Mac installs and what its one-time cleanup moves.
    dependencies=[Depends(require_owner)],
)
def fleet_machine_set_model_preset(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Set one Mac's preset. Body `{"preset_id": str, "requested_by": str}`.

    `requested_by` is required and recorded on that Mac, like the unqualified-render grant. An
    unknown preset id is refused by name; nothing is ever swapped for another.
    """
    extra = set(payload) - {"preset_id", "requested_by"}
    if extra:
        return _error(400, f"provide only preset_id and requested_by, not {sorted(extra)}", "BAD_REQUEST")
    try:
        return startup_control.set_model_preset(
            controller_id, machine_id, str(payload.get("preset_id") or ""),
            requested_by=str(payload.get("requested_by") or ""))
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.delete(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/model-packages/{package_id}",
    dependencies=[Depends(require_owner)],
)
def fleet_machine_remove_model(controller_id: str, machine_id: str, package_id: str) -> Any:
    """Remove one model from one Mac (owner decision 2026-10-28).

    The Hub **moves** the package into that library's trash - never a delete - and refuses while a
    job, a paused model or a dependent package is using it, in its own words. Owner-only: removing a
    model changes what a Mac can run.
    """
    try:
        return startup_control.remove_model(controller_id, machine_id, package_id)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.get(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/model-downloads/{run_id}",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_model_download(controller_id: str, machine_id: str, run_id: str) -> Any:
    """How a model install started above is going: `run.state`, `run.bytes_done` / `run.total_bytes`."""
    try:
        return startup_control.model_install_status(controller_id, machine_id, run_id)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/transcribe",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_transcribe(
    controller_id: str,
    machine_id: str,
    file: UploadFile = File(...),
    model: str = Form(...),
    language: str = Form(default=""),
    word_timestamps: bool = Form(default=True),
) -> Any:
    """Run one test transcription on one chosen Mac and answer its word timings (model qualification).

    Relayed through the Mac's controller (Studio Hub 0.6.147, `startup_control.transcribe_on_machine`);
    `machine_id` may be `local` or the controller's own Mac. Synchronous (up to ~16 min), no job record,
    no catalog change. Answers the Mac's full Subtitle payload, or its refusal (`HUB_TOO_OLD`,
    `NODE_UNKNOWN`/`UNKNOWN_NODE`, `NODE_UNREACHABLE`, `NODE_REFUSED`, the worker's 409/422 sentence).
    """
    content = file.file.read()
    if not content:
        return _error(422, "the uploaded file is empty")
    try:
        return startup_control.transcribe_on_machine(
            controller_id, machine_id, content, Path(file.filename or "").name or "audio.wav",
            model=model.strip(), language=language.strip(), word_timestamps=word_timestamps)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.get(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/trash",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_trash(controller_id: str, machine_id: str) -> Any:
    """One Mac's Trash Folder (owner decision 4g): items, totals by kind and age, disk free, `measured_at`
    and `status` (`fresh` / `stale` / `unreachable` / `unknown`). Only a fresh reading may be counted in a
    fleet total. A Mac on a Studio Hub older than 0.6.182 answers
    `{"supported": false, "needs_hub": "0.6.182"}`; an unreachable one answers `status: unreachable`
    instead of an error, so a partial fleet answer still lists it (`startup_control.trash_list`)."""
    try:
        return startup_control.trash_list(controller_id, machine_id)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/trash/move-to-macos-trash",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_trash_move(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Move Trash Folder items to that Mac's macOS Trash. Body `{"items": "all" | [ids]}`. Recoverable there."""
    try:
        return startup_control.trash_move(controller_id, machine_id, payload.get("items"))
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/trash/delete",
    dependencies=[Depends(require_admin), Depends(require_owner_console)],
)
def fleet_machine_trash_delete(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """Permanently delete Trash Folder items. Body `{"items", "confirm": true, "expected_count", "expected_bytes"}`.

    Owner's app window only (`require_owner_console`): an API key, a browser session or a local process cannot.
    The Mac re-measures; a different count or bytes is 409 `TRASH_CHANGED` and nothing is deleted.
    """
    try:
        return startup_control.trash_delete(controller_id, machine_id, payload.get("items"), payload.get("confirm"),
                                            payload.get("expected_count"), payload.get("expected_bytes"))
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post("/api/fleet/trash/empty", dependencies=[Depends(require_admin)])
def fleet_trash_empty(request: Request, payload: dict[str, Any]) -> Any:
    """Empty trash on one Mac, or on every Mac of every linked site (owner, 2026-11-16).

    **The owner's one exception to "only the owner deletes".** He asked for one button across all
    linked sites, nodes and controllers, and for agents to be able to make it happen: this route
    therefore accepts the gateway key, because it removes only what is already retired — the Studio
    Hub Trash Folder and the macOS Trash on that Mac — never anything in the live store. Every other
    delete stays behind the app-window secret.

    Body `{}` (or `{"scope": "all"}`) empties the whole fleet; `{"location_id", "machine"}` empties
    one Mac. Each Mac ends `emptied`, `skipped` (its own switch is off, its Hub is older than 0.6.243,
    or it is offline) or `failed`, with its reason, and one audit line names the caller and the totals.
    """
    scope = str(payload.get("scope") or ("machine" if payload.get("location_id") else "all"))
    caller = ("owner" if admin_session.owner_console(request.headers.get(admin_session.OWNER_HEADER))
              else "agent")
    try:
        if scope == "all":
            return startup_control.empty_trash_everywhere(caller=caller)
        if scope != "machine":
            raise startup_control.StartupError(400, {"ok": False, "code": "BAD_SCOPE",
                                                     "detail": 'scope must be "all" or a location_id and machine'})
        location_id = str(payload.get("location_id") or "")
        machine_id = str(payload.get("machine") or "")
        if not location_id or not machine_id:
            raise startup_control.StartupError(400, {"ok": False, "code": "MACHINE_REQUIRED",
                                                     "detail": "a single-Mac empty needs location_id and machine"})
        return startup_control.empty_trash_one(location_id, machine_id, caller=caller)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post(
    "/api/fleet/controllers/{controller_id}/machines/{machine_id}/macos-trash-auto-empty/enable",
    dependencies=[Depends(require_admin)],
)
def fleet_machine_enable_macos_trash(controller_id: str, machine_id: str) -> Any:
    """Turn on one Mac's Finder "Remove items from the Trash after 30 days".

    Finder > Settings > Advanced, the preference `com.apple.finder FXRemoveOldTrashItems`. Every
    retirement a Studio Hub makes ends in macOS Trash, so a Mac without this fills its disk until
    someone empties the Trash by hand. **One way only**: there is no route here or on the Hub that
    turns it off. No body. Relayed through the Mac's controller on the fleet credential; the answer
    carries the value the Mac **read back**, not the write's exit code, so a write that did not stick
    is a refusal (`NOT_APPLIED`). A Mac on a Hub older than 0.6.187 answers `HUB_TOO_OLD`; one that is
    not answering answers `NODE_UNREACHABLE`, which no remote action can fix.
    """
    try:
        return startup_control.enable_macos_trash_auto_empty(controller_id, machine_id)
    except startup_control.StartupError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.post("/api/fleet/trash/enable-macos-auto-empty", dependencies=[Depends(require_admin)])
def fleet_enable_macos_trash_everywhere(payload: dict[str, Any]) -> Any:
    """Turn it on for every Mac whose Hub reported it off.

    `{"dry_run": true}` lists what it would do and touches nothing. Macs that said nothing (an older
    Hub) are never touched, and a Mac that is not answering is listed with why and skipped - it never
    blocks the Macs that are. Nothing is turned off.
    """
    dry_run = payload.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return _error(400, "dry_run must be true or false", "BAD_REQUEST")
    return startup_control.enable_macos_trash_auto_empty_where_off(dry_run=dry_run)


def _share_call(fn) -> Any:
    try:
        return fn()
    except model_share.ShareError as error:
        return JSONResponse(status_code=error.status, content=error.body)


@router.put("/api/fleet/controllers/{controller_id}/network", dependencies=[Depends(require_admin)])
def fleet_location_network(controller_id: str, payload: dict[str, Any]) -> Any:
    """Name the network a location's Macs are on (`{"network": "A"}`; empty clears it). LAN model sharing pairs
    only Macs on the same named network."""
    return _share_call(lambda: {"networks": model_share.set_network(controller_id, payload.get("network"))})


@router.put("/api/fleet/controllers/{controller_id}/machines/{machine_id}/network",
            dependencies=[Depends(require_admin)])
def fleet_machine_network(controller_id: str, machine_id: str, payload: dict[str, Any]) -> Any:
    """One Mac's own network, over its location's (`{"network": "C"}`; empty goes back to the location's)."""
    return _share_call(lambda: {"networks": model_share.set_network(controller_id, payload.get("network"),
                                                                    machine_id)})


@router.post("/api/fleet/model-installs", dependencies=[Depends(require_admin)])
def fleet_install_everywhere(payload: dict[str, Any]) -> Any:
    """Install a model on every eligible Mac, or only explicit `targets`: one internet download per network, then
    Mac-to-Mac copies on the LAN (`model_share`). Answers `{"plan"}`; progress rides on `GET /api/fleet`."""
    scope = {"targets": payload["targets"]} if "targets" in payload else {}
    return _share_call(lambda: {"plan": model_share.start(str(payload.get("package_id") or ""), **scope)})


@router.get("/api/fleet/model-installs", dependencies=[Depends(require_admin)])
def fleet_install_everywhere_status() -> dict[str, Any]:
    return {"plans": model_share.status()}


@router.post("/api/fleet/model-installs/{plan_id}/stop", dependencies=[Depends(require_admin)])
def fleet_install_everywhere_stop(plan_id: str) -> Any:
    """Start nothing new; copies and downloads already running finish on their Macs."""
    return _share_call(lambda: {"plan": model_share.stop(plan_id)})


@router.post("/api/fleet/startup/enable-autostart", dependencies=[Depends(require_admin)])
def fleet_enable_autostart(payload: dict[str, Any]) -> Any:
    """Turn "Start services on startup" on for every Mac that reported it off.

    `{"dry_run": true}` lists what it would do and touches nothing. Macs that said nothing (an older
    Hub) are not touched, and a Mac that is not answering is listed with why, not tried.
    """
    dry_run = payload.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return _error(400, "dry_run must be true or false", "BAD_REQUEST")
    return startup_control.enable_autostart_where_off(dry_run=dry_run)


@router.get("/api/fleet/startup/audit", dependencies=[Depends(require_admin)])
def fleet_startup_audit(limit: int = 50) -> dict[str, Any]:
    """The last startup requests this gateway sent, newest first."""
    return {"audit": startup_control.recent_audit(limit)}


@router.get("/api/fleet/startup/auto-stops", dependencies=[Depends(require_admin)])
def fleet_startup_auto_stops(days: float = 7, limit: int = 200) -> dict[str, Any]:
    """Every Hub batch this Gateway stopped without a person — and every orphan Stop a person
    pressed, marked manual — newest first, for the Fleet page's "Recent automatic stops".

    Read from the existing startup audit rather than a second log, bounded to the last `days` days
    and `limit` rows. **An unreadable log answers `available: false` with `stops: null`, never an
    empty list**: "nothing was stopped" and "I could not read the log" are different answers.
    """
    return startup_control.recent_stops(days=days, limit=limit)

# ---------------------------------------------------------------------------
# Sound Library Admin
#
# **A sound source is not a model provider** — it contributes no catalogue rows,
# so it has no entry in `providers/definitions.py` (adding one broke `test_e2e`'s
# "every provider has a working adapter"). It is, however, a credential scope the
# owner manages like one, so it gets its own small set of routes reading the one
# place the sources are declared (`sound_sources.SOUND_SOURCE_DEFINITIONS`).
#
# These routes answer exactly what the provider routes answer for a provider, and
# are protected the same way: `require_admin` — loopback, or the gateway key, or a
# signed-in browser session whose write must also name this origin (`same_origin`).
# ---------------------------------------------------------------------------
@router.post("/api/sounds/library/import", dependencies=[Depends(require_admin)])
def sounds_import_generated(payload: dict[str, Any]) -> Any:
    """Add one clip a model generated: `audio_b64` plus title, description, tags, format, model and note."""
    import base64
    import binascii

    from .sound_library import import_generated_clip

    encoded = payload.get("audio_b64")
    if not isinstance(encoded, str):
        return _error(400, "'audio_b64' is required.")
    if len(encoded) > 80_000_000:
        return _error(413, "A generated clip is limited to about 60 MB.")
    try:
        audio = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return _error(400, "'audio_b64' is not valid base64.")
    try:
        return import_generated_clip(audio, payload)
    except ValueError as exc:
        return _error(422, str(exc))


@router.get("/api/sounds/quota", dependencies=[Depends(require_admin)])
def sound_quota_status() -> dict[str, Any]:
    """Return live quota status and configuration guide for sound sources."""
    from .sound_library import quota_status
    from .providers.registry import registry
    return {
        "quota": quota_status(registry.credentials),
        "guide": (
            "Openverse answers on the anonymous quota with no key at all. A key raises that "
            "limit: register an app, then save the access token it issues on the SFX tab, on "
            "this Providers page. Nothing has to be edited by hand."
        ),
    }


@router.get("/api/sounds/sources", dependencies=[Depends(require_admin)])
def sound_sources_list() -> dict[str, Any]:
    """Every sound source, as the SFX tab draws it: key state, quota and links.

    The same card data a provider gets, from the sources' own declaration. Keys are
    masked here and never returned in the clear, so this response can be read over a
    phone without ever carrying a secret.
    """
    from .sound_sources import describe_all
    from .providers.registry import registry
    return {"sources": describe_all(registry.credentials)}


@router.post("/api/sounds/sources/{source_id}/credentials",
             dependencies=[Depends(require_admin)])
def sound_source_set_credentials(source_id: str, payload: dict[str, Any]) -> Any:
    """Save a sound source's credentials. A secret is never echoed back.

    Stored in the same `CredentialStore` as every provider key, under the source's
    own id, and refused the same way: an unknown source is 404, a body that is not
    `{'values': {...}}` is 422, and a field the source does not declare is 422 —
    refused rather than dropped, because "saved" and "saved nothing" must not be
    the same answer.
    """
    from .sound_sources import definition as source_definition, describe, source_for
    from .providers.registry import registry

    declared = source_definition(source_id)
    if declared is None:
        return _error(404, f"unknown sound source '{source_id}'")
    values = payload.get("values")
    if not isinstance(values, dict):
        return _error(422, "expected {'values': {field: value}}")
    # Every value must be a string: `str(None)` would store the word "None" as a
    # token and the next search would send `Bearer None`.
    for key, value in values.items():
        if not isinstance(value, str):
            return _error(422, f"'{key}' must be a string")
    allowed = {f.key for f in declared.credential_fields}
    try:
        registry.credentials.set_values_for(declared.store_id, values, allowed)
    except ValueError as exc:
        # The message names the fields, never a value.
        return _error(422, str(exc))
    return {"source": describe(source_for(source_id, registry.credentials))}


@router.delete("/api/sounds/sources/{source_id}/credentials",
               dependencies=[Depends(require_admin)])
def sound_source_clear_credentials(source_id: str) -> Any:
    """Clear a sound source's stored credentials; anonymous access is unaffected."""
    from .sound_sources import definition as source_definition, describe, source_for
    from .providers.registry import registry

    declared = source_definition(source_id)
    if declared is None:
        return _error(404, f"unknown sound source '{source_id}'")
    registry.credentials.clear(declared.store_id)
    return {"source": describe(source_for(source_id, registry.credentials))}


from .developer_admin import router as developer_router

router.include_router(developer_router)

from .gate_admin import router as gate_router

router.include_router(gate_router)

from .image_limits_admin import router as image_limits_router

router.include_router(image_limits_router)
