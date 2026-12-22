from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from fastapi.security import OAuth2PasswordRequestForm

from app.api.deps import CurrentUser, DbSession
from app.api.responses import error
from app.core.rate_limit import RateLimiter, account_key, client_ip, get_rate_limiter
from app.models import User
from app.schemas.auth import (
    CandidateRegister,
    CompanyRegister,
    RefreshRequest,
    Token,
    UserRead,
)
from app.schemas.error import ErrorResponse
from app.services.auth_service import AuthService

router = APIRouter(prefix="/auth", tags=["auth"])

CONFLICT = {409: {"model": ErrorResponse, "description": "Email or company slug already used"}}
UNAUTHORIZED = {401: {"model": ErrorResponse, "description": "Not authenticated"}}
TOO_MANY = error(429, "Too many requests, see Retry-After")
Limiter = Annotated[RateLimiter, Depends(get_rate_limiter)]


@router.post(
    "/register/candidate",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    responses={**CONFLICT, **TOO_MANY},
)
def register_candidate(
    data: CandidateRegister, db: DbSession, request: Request, limiter: Limiter
) -> User:
    limiter.hit("register_ip", client_ip(request))
    return AuthService(db).register_candidate(data)


@router.post(
    "/register/company",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    responses={**CONFLICT, **TOO_MANY},
)
def register_company(
    data: CompanyRegister, db: DbSession, request: Request, limiter: Limiter
) -> User:
    limiter.hit("register_ip", client_ip(request))
    return AuthService(db).register_company(data)


@router.post("/token", response_model=Token, responses={**UNAUTHORIZED, **TOO_MANY})
def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: DbSession,
    request: Request,
    limiter: Limiter,
) -> Token:
    account = account_key(form.username)
    limiter.hit("login_ip", client_ip(request))
    # Every attempt takes one of the account's 5 slots *before* the password
    # is checked, and a success gives them all back. Checking "fewer than 5
    # failures?" first and counting the failure afterwards would be a race:
    # 20 guesses sent at once all pass the check while Argon2 runs (the Day 19
    # load test got 13 guesses through that way). A locked account also costs
    # no Argon2 time, and unknown emails lock the same way, so a 429 never
    # reveals which emails are registered.
    limiter.hit("login_attempts", account)
    tokens = AuthService(db).login(form.username, form.password)
    limiter.reset("login_attempts", account)
    return tokens


@router.post("/refresh", response_model=Token, responses=UNAUTHORIZED)
def refresh(data: RefreshRequest, db: DbSession) -> Token:
    return AuthService(db).refresh(data.refresh_token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(data: RefreshRequest, db: DbSession) -> None:
    AuthService(db).logout(data.refresh_token)


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT, responses=UNAUTHORIZED)
def logout_all(user: CurrentUser, db: DbSession) -> None:
    AuthService(db).logout_all(user)


@router.get("/me", response_model=UserRead, responses=UNAUTHORIZED)
def me(user: CurrentUser) -> User:
    return user
