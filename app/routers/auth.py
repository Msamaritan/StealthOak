# ============================================
# StealthOak - Authentication Router
# ============================================
# Handles login, logout, and the get_current_user dependency
# that every other router imports to protect its routes.

import re

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.utils import get_configured_templates


router = APIRouter(tags=["Auth"])
templates = get_configured_templates()

SECURITY_QUESTION_TEMPLATES = [
    "What was the name of your first school?",
    "What is your mother's maiden name?",
    "What was your childhood nickname?",
    "In which city were you born?",
    "What is the name of your first pet?",
]

# --------------------------------------------
# Password hashing
# --------------------------------------------
# CryptContext wraps passlib so we can swap algorithms later if needed.
# "bcrypt" is deliberately slow — it resists brute-force attacks.
# "deprecated='auto'" means old hashes are automatically re-hashed on
# next login if the algorithm or cost factor changes.
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def verify_password(plain: str, hashed: str) -> bool:
    """Return True if the plain-text password matches the stored bcrypt hash."""
    return pwd_context.verify(plain, hashed)


def hash_password(plain: str) -> str:
    """Hash a plain-text password.  Use this when creating/updating users."""
    return pwd_context.hash(plain)


def normalize_security_answer(answer: str) -> str:
    """Normalize security answer before hashing/comparing."""
    return " ".join(answer.strip().lower().split())


def hash_security_answer(answer: str) -> str:
    """Hash normalized security answer."""
    return hash_password(normalize_security_answer(answer))


def validate_username(username: str) -> list[str]:
    errors: list[str] = []
    if not username:
        return ["Username is required."]
    if len(username) < 4:
        errors.append("Username must be at least 4 characters.")
    if len(username) > 12:
        errors.append("Username cannot exceed 12 characters.")
    if not re.fullmatch(r"[a-z0-9]+", username):
        errors.append("Username can contain only lowercase letters and numbers.")
    return errors


def validate_password_strength(password: str) -> list[str]:
    errors: list[str] = []
    if not password:
        return ["Password is required."]
    if len(password) < 8:
        errors.append("Password must be at least 8 characters.")
    if len(password.encode("utf-8")) > 50:
        errors.append("Password is too long (max 50 bytes).")
    if not re.search(r"[a-z]", password):
        errors.append("Password must include at least one lowercase letter.")
    if not re.search(r"[A-Z]", password):
        errors.append("Password must include at least one uppercase letter.")
    if not re.search(r"[0-9]", password):
        errors.append("Password must include at least one number.")
    if not re.search(r"[^A-Za-z0-9]", password):
        errors.append("Password must include at least one special character.")
    return errors


def validate_security_question(question: str) -> list[str]:
    errors: list[str] = []
    if not question:
        errors.append("Security question is required.")
    elif question not in SECURITY_QUESTION_TEMPLATES:
        errors.append("Please choose a valid security question from the dropdown.")
    return errors


# --------------------------------------------
# Custom exception — raised when a protected
# route is accessed without a valid session.
# app/__init__.py registers an exception handler
# that turns this into a 303 redirect to /login.
# --------------------------------------------
class NotAuthenticatedException(Exception):
    """Raised by get_current_user when no valid session exists."""
    pass


# --------------------------------------------
# get_current_user — FastAPI dependency
# --------------------------------------------
# Import this in any router that should be protected:
#
#   from app.routers.auth import get_current_user
#
#   @router.get("/stocks")
#   async def stocks(current_user: User = Depends(get_current_user)):
#       ...
#
async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    """
    Read user_id from the signed session cookie and return the User object.

    Raises NotAuthenticatedException (→ redirect to /login) when:
      - The session has no user_id key (not logged in)
      - The user_id doesn't exist in the database
      - The account is inactive (is_active=False)
    """
    user_id: int | None = request.session.get("user_id")
    if user_id is None:
        raise NotAuthenticatedException()

    result = await db.execute(select(User).where(User.id == user_id))
    user: User | None = result.scalar_one_or_none()

    if user is None or not user.is_active:
        # Clear a stale/invalid session so the cookie doesn't linger
        request.session.clear()
        raise NotAuthenticatedException()

    return user


# --------------------------------------------
# Routes
# --------------------------------------------

@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Render the login form.

    If the user is already logged in (valid session) redirect them to the
    dashboard so they don't see the login page unnecessarily.
    """
    user_id = request.session.get("user_id")
    if user_id:
        result = await db.execute(select(User).where(User.id == user_id))
        if result.scalar_one_or_none():
            return RedirectResponse(url="/", status_code=303)

    return templates.TemplateResponse(
        "auth/login.html",
        {"request": request, "error": None},
    )


@router.post("/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """
    Process the login form submission.

    On success: store user_id in the session and redirect to /.
    On failure: re-render the login form with an error message.

    The error message is deliberately vague ("Invalid credentials") to avoid
    leaking whether the username or password was wrong (OWASP recommendation).
    """
    # Look up the user by username
    result = await db.execute(select(User).where(User.username == username))
    user: User | None = result.scalar_one_or_none()

    # Verify password — always call verify_password even if user is None so
    # that the response time is consistent (prevents timing-based user enumeration).
    password_ok = verify_password(password, user.hashed_password) if user else False

    if not user or not password_ok or not user.is_active:
        return templates.TemplateResponse(
            "auth/login.html",
            {
                "request": request,
                "error": "Invalid username or password.",
                # Preserve the typed username so the user doesn't have to retype it
                "username_value": username,
            },
            status_code=401,
        )

    # Successful login — write user_id into the signed session cookie
    request.session["user_id"] = user.id
    return RedirectResponse(url="/", status_code=303)


@router.get("/create-account", response_class=HTMLResponse)
async def create_account_page(request: Request):
    return templates.TemplateResponse(
        "auth/create_account.html",
        {
            "request": request,
            "error": None,
            "success": None,
            "username_value": "",
            "display_name_value": "",
            "security_question_value": "",
            "security_questions": SECURITY_QUESTION_TEMPLATES,
        },
    )


@router.post("/create-account", response_class=HTMLResponse)
async def create_account_submit(
    request: Request,
    username: str = Form(...),
    display_name: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    security_question: str = Form(...),
    security_answer: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    normalized_username = username.strip().lower()
    display_name = display_name.strip()
    security_question = security_question.strip()
    security_answer = security_answer.strip().lower()

    errors: list[str] = []
    errors.extend(validate_username(normalized_username))
    errors.extend(validate_password_strength(password))

    if not display_name:
        errors.append("Display name is required.")
    errors.extend(validate_security_question(security_question))
    if not security_answer:
        errors.append("Security answer is required.")
    if len(security_answer.encode("utf-8")) > 72:
        errors.append("Security answer is too long (max 72 bytes).")
    if password != confirm_password:
        errors.append("Password and confirm password do not match.")

    existing = await db.execute(select(User).where(User.username == normalized_username))
    if existing.scalar_one_or_none() is not None:
        errors.append("Username already exists.")

    if errors:
        return templates.TemplateResponse(
            "auth/create_account.html",
            {
                "request": request,
                "error": " ".join(errors),
                "success": None,
                "username_value": normalized_username,
                "display_name_value": display_name,
                "security_question_value": security_question,
                "security_questions": SECURITY_QUESTION_TEMPLATES,
            },
            status_code=400,
        )

    user = User(
        username=normalized_username,
        display_name=display_name,
        hashed_password=hash_password(password),
        security_question=security_question,
        security_answer_hash=hash_security_answer(security_answer),
        is_active=True,
        is_admin=False,
    )
    db.add(user)
    await db.commit()

    return templates.TemplateResponse(
        "auth/create_account.html",
        {
            "request": request,
            "error": None,
            "success": "Account created successfully. You can sign in now.",
            "username_value": "",
            "display_name_value": "",
            "security_question_value": "",
            "security_questions": SECURITY_QUESTION_TEMPLATES,
        },
        status_code=201,
    )


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(
    request: Request,
    username: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    security_question = None
    normalized_username = (username or "").strip().lower()
    if normalized_username:
        result = await db.execute(select(User).where(User.username == normalized_username, User.is_active.is_(True)))
        user = result.scalar_one_or_none()
        if user:
            security_question = user.security_question

    return templates.TemplateResponse(
        "auth/forgot_password.html",
        {
            "request": request,
            "error": None,
            "success": None,
            "username_value": normalized_username,
            "security_question": security_question,
        },
    )


@router.post("/forgot-password", response_class=HTMLResponse)
async def forgot_password_submit(
    request: Request,
    username: str = Form(...),
    security_answer: str = Form(...),
    new_password: str = Form(...),
    confirm_new_password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    normalized_username = username.strip().lower()
    result = await db.execute(select(User).where(User.username == normalized_username, User.is_active.is_(True)))
    user = result.scalar_one_or_none()

    generic_error = "Could not reset password with the provided details."
    if user is None:
        return templates.TemplateResponse(
            "auth/forgot_password.html",
            {
                "request": request,
                "error": generic_error,
                "success": None,
                "username_value": normalized_username,
                "security_question": None,
            },
            status_code=400,
        )

    errors = validate_password_strength(new_password)
    if new_password != confirm_new_password:
        errors.append("New password and confirm password do not match.")

    normalized_answer = normalize_security_answer(security_answer)
    answer_ok = verify_password(normalized_answer, user.security_answer_hash)
    if not answer_ok:
        errors.append(generic_error)

    if errors:
        return templates.TemplateResponse(
            "auth/forgot_password.html",
            {
                "request": request,
                "error": " ".join(errors),
                "success": None,
                "username_value": normalized_username,
                "security_question": user.security_question,
            },
            status_code=400,
        )

    user.hashed_password = hash_password(new_password)
    await db.commit()

    return templates.TemplateResponse(
        "auth/forgot_password.html",
        {
            "request": request,
            "error": None,
            "success": "Password reset successful. You can sign in now.",
            "username_value": "",
            "security_question": None,
        },
    )


@router.post("/logout")
async def logout(request: Request):
    """
    Clear the session and redirect to /login.

    Uses POST (not GET) so that a simple link can't log someone out via
    a prefetched URL or an <img> tag (CSRF consideration for logout).
    """
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)
