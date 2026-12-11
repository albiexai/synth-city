"""Loopback-only GitHub OAuth fixture for the opt-in Playwright instance."""

import base64
import hashlib
import secrets
from contextlib import asynccontextmanager
from html import escape
from urllib.parse import parse_qs, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.routing import Mount

from app.config import settings
from app.services.github_offline import github_signin_http_client, is_test_github_base

PREFIX = "/_e2e_github"
CLIENT_ID = "e2e-github-client"
CLIENT_SECRET = "e2e-github-secret"
ADMIN = "e2e-admin"
MEMBER = "e2e-member"
ACCOUNTS = {ADMIN: (4101, "E2E Admin"), MEMBER: (4102, "E2E Member"),
            "e2e-new-director": (4103, "E2E New Director")}
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


def account_choices(params: dict[str, str]) -> HTMLResponse:
    links = [
        f'<li><a href="?{escape(urlencode(params | {"login": login}))}">{name}</a></li>'
        for login, (_, name) in ACCOUNTS.items()
    ]
    return HTMLResponse("<h1>Choose a test account</h1><ul>" + "".join(links) + "</ul>")


def account_profile(login: str) -> dict:
    user_id, name = ACCOUNTS[login]
    return {"id": user_id, "login": login, "name": name}


async def form_fields(request: Request) -> dict[str, str]:
    return {key: values[-1] for key, values in parse_qs((await request.body()).decode()).items()}


def create_app() -> FastAPI:
    fixture_url = settings.synth_city_public_url.rstrip("/") + PREFIX
    if (
        not is_test_github_base(fixture_url, settings)
        or settings.github_oauth_base_url != fixture_url
        or settings.github_api_base_url != fixture_url
        or settings.github_oauth_client_id != CLIENT_ID
        or settings.github_oauth_client_secret != CLIENT_SECRET
    ):
        raise RuntimeError("The fake GitHub app requires the isolated e2e sign-in settings")

    from app.main import app
    from app.services import github_signin
    from app.services.github_client import GithubClient

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def fixture_lifespan(application):
        # Only this loopback sign-in fixture resolves directory profiles locally.
        # The application's shared GitHub client keeps its usual test-instance transport.
        async with github_signin_http_client(fixture_url, settings) as http:
            original_client = github_signin.github_client
            github_signin.github_client = GithubClient(http=http, token="")
            try:
                async with original_lifespan(application) as state:
                    yield state
            finally:
                github_signin.github_client = original_client

    app.router.lifespan_context = fixture_lifespan

    provider = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    callback = settings.synth_city_public_url.rstrip("/") + "/auth/callback"
    web_codes: dict[str, tuple[str, str]] = {}
    device_codes: dict[str, str] = {}
    device_accounts: dict[str, str] = {}
    tokens = {login: "e2e-github-access-" + login for login in ACCOUNTS}

    @provider.get("/login/oauth/authorize")
    async def authorize(
        client_id: str, redirect_uri: str, code_challenge: str, code_challenge_method: str, state: str,
        login: str = "",
    ):
        if client_id != CLIENT_ID or redirect_uri != callback or code_challenge_method != "S256":
            raise HTTPException(400, "Invalid fake OAuth authorization")
        if not login:
            return account_choices({
                "client_id": client_id, "redirect_uri": redirect_uri, "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method, "state": state,
            })
        if login not in ACCOUNTS:
            raise HTTPException(400, "Unknown test account")
        code = secrets.token_urlsafe(24)
        web_codes[code] = (login, code_challenge)
        return RedirectResponse(callback + "?" + urlencode({"code": code, "state": state}), status_code=303)

    @provider.post("/login/device/code")
    async def device_start(request: Request):
        if (await form_fields(request)).get("client_id") != CLIENT_ID:
            return {"error": "incorrect_client_credentials"}
        code = secrets.token_urlsafe(24)
        user_code = secrets.token_hex(4)
        device_codes[code] = user_code
        return {
            "device_code": code, "user_code": user_code, "verification_uri": fixture_url + "/login/device",
            "interval": 1, "expires_in": 600,
        }

    @provider.get("/login/device")
    async def approve_device(user_code: str = "", login: str = ""):
        if not user_code:
            return HTMLResponse('<form><label>Test code <input name="user_code"></label><button>Continue</button></form>')
        if user_code not in device_codes.values():
            raise HTTPException(400, "Unknown test device code")
        if not login:
            return account_choices({"user_code": user_code})
        if login not in ACCOUNTS:
            raise HTTPException(400, "Unknown test account")
        device_accounts[user_code] = login
        return HTMLResponse("<p>Test device approved</p>")

    @provider.post("/login/oauth/access_token")
    async def exchange(request: Request):
        form = await form_fields(request)
        if form.get("client_id") != CLIENT_ID:
            return {"error": "incorrect_client_credentials"}
        if form.get("grant_type") == DEVICE_GRANT:
            code = form.get("device_code", "")
            user_code = device_codes.get(code)
            if user_code is None:
                return {"error": "expired_token"}
            login = device_accounts.pop(user_code, None)
            if login is None:
                return {"error": "authorization_pending"}
            del device_codes[code]
            return {"access_token": tokens[login]}
        if form.get("client_secret") != CLIENT_SECRET:
            return {"error": "incorrect_client_credentials"}
        authorization = web_codes.pop(form.get("code", ""), None)
        verifier = form.get("code_verifier", "")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        if authorization is None or authorization[1] != challenge or form.get("redirect_uri") != callback:
            return {"error": "bad_verification_code"}
        return {"access_token": tokens[authorization[0]]}

    @provider.get("/user")
    async def user(request: Request):
        authorization = request.headers.get("authorization")
        for login, access_token in tokens.items():
            if authorization == f"Bearer {access_token}":
                return account_profile(login)
        raise HTTPException(401, "Unknown test access token")

    @provider.get("/users/{login}")
    async def directory_user(login: str):
        if login not in ACCOUNTS:
            raise HTTPException(404, "Unknown test account")
        return account_profile(login)

    app.router.routes.insert(0, Mount(PREFIX, app=provider))
    return app
