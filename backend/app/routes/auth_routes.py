# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
# Project: FactCheckAI � https://github.com/BharatChandra-sys/fake-news-extension
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from pydantic import BaseModel, EmailStr, field_validator
from datetime import datetime, timedelta
import hmac
import logging

from database import get_db
from app.models import User, PasswordResetOTP
from app.auth import hash_password, verify_password, create_token, verify_google_token, verify_google_access_token, get_current_user
from app.email_utils import generate_otp, send_otp_email

router = APIRouter(prefix="/auth", tags=["auth"])

# Password reset: codes an email may request per hour, and wrong guesses one code allows.
CODES_PER_HOUR = 5
MAX_CODE_GUESSES = 5
logger = logging.getLogger(__name__)


class SignupRequest(BaseModel):
    email: EmailStr
    password: str
    name: str = ""

    @field_validator("password")
    @classmethod
    def password_strength(cls, v):
        if len(v) < 6:
            raise ValueError("Password must be at least 6 characters")
        if len(v) > 128:
            raise ValueError("Password too long")
        return v

    @field_validator("name")
    @classmethod
    def sanitize_name(cls, v):
        return v.strip()[:80]

    @field_validator("email")
    @classmethod
    def email_length(cls, v):
        if len(str(v)) > 254:
            raise ValueError("Email too long")
        return v


class LoginRequest(BaseModel):
    email: EmailStr
    password: str

class GoogleRequest(BaseModel):
    id_token: str = ""
    access_token: str = ""

class AuthResponse(BaseModel):
    token: str
    user: dict

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class VerifyOTPRequest(BaseModel):
    email: EmailStr
    otp: str
    new_password: str


@router.post("/signup", response_model=AuthResponse)
def signup(req: SignupRequest, db: Session = Depends(get_db)):
    if db.query(User).filter(User.email == req.email).first():
        raise HTTPException(status_code=400, detail="An account with this email already exists. Try signing in instead.")
    user = User(
        email=req.email,
        name=req.name or req.email.split("@")[0],
        hashed_pw=hash_password(req.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"token": create_token(user.id), "user": _user_dict(user)}


@router.post("/login", response_model=AuthResponse)
def login(req: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == req.email).first()
    if not user or not user.hashed_pw or not verify_password(req.password, user.hashed_pw):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return {"token": create_token(user.id), "user": _user_dict(user)}


@router.post("/google", response_model=AuthResponse)
def google_auth(req: GoogleRequest, db: Session = Depends(get_db)):
    # Support both id_token (web) and access_token (Chrome extension)
    if req.access_token:
        info = verify_google_access_token(req.access_token)
    elif req.id_token:
        info = verify_google_token(req.id_token)
    else:
        raise HTTPException(status_code=400, detail="Provide id_token or access_token")

    google_id = info["google_id"]
    email     = info.get("email", "")
    name      = info.get("name", "")
    picture   = info.get("picture", "")

    user = db.query(User).filter(User.google_id == google_id).first()
    if not user:
        # Check if email already exists (link accounts)
        user = db.query(User).filter(User.email == email).first()
        if user:
            user.google_id = google_id
            user.picture   = picture
        else:
            user = User(email=email, name=name, picture=picture, google_id=google_id)
            db.add(user)
    db.commit()
    db.refresh(user)
    return {"token": create_token(user.id), "user": _user_dict(user)}


@router.get("/me")
def me(user: User = Depends(get_current_user)):
    return _user_dict(user)


@router.post("/forgot-password")
def forgot_password(req: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """Send OTP to email. Works for both email/password AND Google-only users."""
    user = db.query(User).filter(User.email == req.email).first()
    if not user:
        # Don't reveal if email exists
        return {"message": "If that email exists, a code was sent."}

    # At most CODES_PER_HOUR codes per email per hour. Every code counts, used
    # or not: each new request marks the earlier ones used, so counting only
    # unused codes (as this once did) never reached the limit, and an attacker
    # could keep asking for fresh codes to guess against.
    window_start = datetime.utcnow() - timedelta(hours=1)
    recent_count = db.query(PasswordResetOTP).filter(
        PasswordResetOTP.email == req.email,
        PasswordResetOTP.created_at >= window_start,
    ).count()
    if recent_count >= CODES_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many requests. Please wait a few minutes before trying again.")

    # Invalidate old unused OTPs for this email
    db.query(PasswordResetOTP).filter(
        PasswordResetOTP.email == req.email,
        PasswordResetOTP.used == False
    ).update({"used": True})

    # Cleanup expired OTPs older than 1 hour
    db.query(PasswordResetOTP).filter(
        PasswordResetOTP.expires_at < datetime.utcnow() - timedelta(hours=1)
    ).delete()

    db.commit()

    otp = generate_otp()
    record = PasswordResetOTP(
        email=req.email,
        otp=otp,
        expires_at=datetime.utcnow() + timedelta(minutes=10),
    )
    db.add(record)
    db.commit()

    try:
        send_otp_email(req.email, otp)
        logger.info("OTP email sent to %s", req.email)
    except Exception as e:
        logger.error("OTP email failed for %s: %s", req.email, e)
        db.delete(record)
        db.commit()
        raise HTTPException(status_code=500, detail="Failed to send email. Please try again.")

    return {"message": "If that email exists, a code was sent."}


@router.post("/reset-password")
def reset_password(req: VerifyOTPRequest, db: Session = Depends(get_db)):
    """Verify OTP and set new password. Works for Google users too (sets a password)."""
    if len(req.new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")

    # Guesses are limited per code, not per IP (an IP is easy to change): after
    # MAX_CODE_GUESSES wrong answers the code is dead and a new one is needed.
    # With CODES_PER_HOUR codes an hour that is at most 25 guesses an hour
    # against a million possible codes.
    record = db.query(PasswordResetOTP).filter(
        PasswordResetOTP.email == req.email,
        PasswordResetOTP.used == False,
        PasswordResetOTP.expires_at > datetime.utcnow(),
    ).order_by(PasswordResetOTP.created_at.desc()).first()

    if not record:
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    if (record.failed_attempts or 0) >= MAX_CODE_GUESSES:
        raise HTTPException(status_code=429, detail="Too many wrong codes. Please request a new code.")
    if not hmac.compare_digest(str(record.otp), str(req.otp or "")):
        record.failed_attempts = (record.failed_attempts or 0) + 1
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid or expired code")

    user = db.query(User).filter(User.email == req.email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.hashed_pw = hash_password(req.new_password)
    record.used = True
    db.commit()

    return {"message": "Password updated successfully"}


def _user_dict(user: User) -> dict:
    return {"id": user.id, "email": user.email, "name": user.name, "picture": user.picture}
