import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.security import OAuth2PasswordRequestForm

from app import crud
from app.api.deps import CurrentUser, SessionDep, get_current_active_superuser
from app.api.routes.users import _validate_invite_code
from app.core import security
from app.core.config import settings
from app.models import (
    FingerprintLoginRequest,
    LoginRequest,
    Message,
    NewPassword,
    SendOtpRequest,
    Token,
    User,
    UserCreate,
    UserPublic,
    UserUpdate,
)
from app.utils import (
    generate_password_reset_token,
    generate_reset_password_email,
    send_email,
    verify_password_reset_token,
)

router = APIRouter(tags=["login"])
logger = logging.getLogger(__name__)


def _build_access_token(user: User) -> Token:
    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    return Token(
        access_token=security.create_access_token(
            user.id, expires_delta=access_token_expires
        )
    )


def _create_email_user(
    session: SessionDep, email: str, password: str, full_name: str | None = None
) -> User:
    return crud.create_user(
        session=session,
        user_create=UserCreate(email=email, password=password, full_name=full_name),
    )


def _create_phone_user(
    session: SessionDep, phone: str, full_name: str | None = None
) -> User:
    return crud.create_user(
        session=session,
        user_create=UserCreate(phone=phone, full_name=full_name),
    )


def _create_fingerprint_user(
    session: SessionDep, fingerprint_id: str
) -> User:
    return crud.create_user(
        session=session,
        user_create=UserCreate(fingerprint_id=fingerprint_id),
    )


def _create_sms_client() -> Any:
    if not settings.sms_enabled:
        raise RuntimeError("SMS service is not configured")

    from alibabacloud_credentials.client import Client as CredentialClient
    from alibabacloud_credentials.models import Config as CredentialConfig
    from alibabacloud_dysmsapi20170525.client import Client as DysmsapiClient
    from alibabacloud_tea_openapi import models as open_api_models

    credentials_config = CredentialConfig(
        type="access_key",
        access_key_id=settings.ALIBABA_CLOUD_ACCESS_KEY_ID,
        access_key_secret=settings.ALIBABA_CLOUD_ACCESS_KEY_SECRET,
    )
    credential = CredentialClient(credentials_config)
    config = open_api_models.Config(credential=credential)
    config.endpoint = "dysmsapi.aliyuncs.com"
    return DysmsapiClient(config)


def _mask_phone(phone: str) -> str:
    if len(phone) <= 7:
        return phone
    return f"{phone[:3]}****{phone[-4:]}"
    

@router.post("/login/fingerprint", response_model=Token)
def login_by_fingerprint(session: SessionDep, body: FingerprintLoginRequest) -> Token:
    """
    Login or auto-register by device fingerprint.
    If a user with the given fingerprint_id exists, return a token directly.
    Otherwise, create a new user and return a token.
    """
    user = crud.get_user_by_fingerprint(session=session, fingerprint_id=body.fingerprint_id)
    if not user:
        user = _create_fingerprint_user(session=session, fingerprint_id=body.fingerprint_id)
    if not user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    return _build_access_token(user)


@router.post("/login/auth", response_model=Token)
def login_or_register(session: SessionDep, body: LoginRequest) -> Token:
    """
    Login or register with either email/password or phone/otp_code.
    """
    if body.email and body.password:
        existing_user = crud.get_user_by_email(session=session, email=body.email)
        if existing_user:
            user = crud.authenticate(
                session=session, email=body.email, password=body.password
            )
            if not user:
                raise HTTPException(
                    status_code=400, detail="Incorrect email or password"
                )
        else:
            invite_code_record = _validate_invite_code(session, body.invite_code)
            user = _create_email_user(
                session=session,
                email=body.email,
                password=body.password,
                full_name=body.full_name,
            )
            if invite_code_record:
                crud.use_invite_code(
                    session=session, invite_code=invite_code_record, user_id=user.id
                )
        if not user.is_active:
            raise HTTPException(status_code=400, detail="Inactive user")
        return _build_access_token(user)

    if not body.phone or not body.otp_code:
        raise HTTPException(
            status_code=400,
            detail="Provide either email and password, or phone and otp_code",
        )

    otp = crud.get_valid_phone_otp(
        session=session,
        phone=body.phone,
        code=body.otp_code,
    )
    if not otp:
        raise HTTPException(status_code=400, detail="Invalid or expired OTP code")

    crud.mark_phone_otp_used(session=session, otp=otp)
    user = crud.get_user_by_phone(session=session, phone=body.phone)
    if not user:
        invite_code_record = _validate_invite_code(session, body.invite_code)
        user = _create_phone_user(
            session=session, phone=body.phone, full_name=body.full_name
        )
        if invite_code_record:
            crud.use_invite_code(
                session=session, invite_code=invite_code_record, user_id=user.id
            )
    if not user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    return _build_access_token(user)


@router.post("/login/access-token")
def login_access_token(
    session: SessionDep, form_data: Annotated[OAuth2PasswordRequestForm, Depends()]
) -> Token:
    """
    OAuth2 compatible token login, get an access token for future requests
    """
    existing_user = crud.get_user_by_email(session=session, email=form_data.username)
    if existing_user:
        user = crud.authenticate(
            session=session, email=form_data.username, password=form_data.password
        )
        if not user:
            raise HTTPException(status_code=400, detail="Incorrect email or password")
    else:
        # OAuth2 form doesn't support invite_code field;
        # auto-registration via this endpoint is blocked when invite codes are enabled
        if settings.INVITE_CODE_ENABLED:
            raise HTTPException(
                status_code=400,
                detail="Registration via this endpoint is not available when invite codes are required. "
                "Please use /login/auth or /users/signup instead.",
            )
        user = _create_email_user(
            session=session,
            email=form_data.username,
            password=form_data.password,
        )
    if not user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    return _build_access_token(user)


@router.post("/login/test-token", response_model=UserPublic)
def test_token(current_user: CurrentUser) -> Any:
    """
    Test access token
    """
    return current_user


@router.post("/password-recovery/{email}")
def recover_password(email: str, session: SessionDep) -> Message:
    """
    Password Recovery
    """
    user = crud.get_user_by_email(session=session, email=email)

    # Always return the same response to prevent email enumeration attacks
    # Only send email if user actually exists
    if user:
        password_reset_token = generate_password_reset_token(email=email)
        email_data = generate_reset_password_email(
            email_to=user.email, email=email, token=password_reset_token
        )
        send_email(
            email_to=user.email,
            subject=email_data.subject,
            html_content=email_data.html_content,
        )
    return Message(
        message="If that email is registered, we sent a password recovery link"
    )


@router.post("/reset-password/")
def reset_password(session: SessionDep, body: NewPassword) -> Message:
    """
    Reset password
    """
    email = verify_password_reset_token(token=body.token)
    if not email:
        raise HTTPException(status_code=400, detail="Invalid token")
    user = crud.get_user_by_email(session=session, email=email)
    if not user:
        # Don't reveal that the user doesn't exist - use same error as invalid token
        raise HTTPException(status_code=400, detail="Invalid token")
    elif not user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    user_in_update = UserUpdate(password=body.new_password)
    crud.update_user(
        session=session,
        db_user=user,
        user_in=user_in_update,
    )
    return Message(message="Password updated successfully")


@router.post(
    "/password-recovery-html-content/{email}",
    dependencies=[Depends(get_current_active_superuser)],
    response_class=HTMLResponse,
)
def recover_password_html_content(email: str, session: SessionDep) -> Any:
    """
    HTML Content for Password Recovery
    """
    user = crud.get_user_by_email(session=session, email=email)

    if not user:
        raise HTTPException(
            status_code=404,
            detail="The user with this username does not exist in the system.",
        )
    password_reset_token = generate_password_reset_token(email=email)
    email_data = generate_reset_password_email(
        email_to=user.email, email=email, token=password_reset_token
    )

    return HTMLResponse(
        content=email_data.html_content, headers={"subject:": email_data.subject}
    )
