"""Encrypted per-tenant ATS logins (Workday, iCIMS, ...).

Passwords are Fernet-encrypted with CREDENTIALS_KEY from .env. Generate one with:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
Losing the key makes stored passwords unreadable; changing it requires re-entering them.
"""
import secrets
import string

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ats.base import NeedsHuman, TenantCredentials
from ..config import settings
from ..models import TenantCredential


class CredentialKeyMissing(RuntimeError):
    pass


def _fernet() -> Fernet:
    if not settings.credentials_key:
        raise CredentialKeyMissing("CREDENTIALS_KEY is not set; it is required to store ATS logins")
    try:
        return Fernet(settings.credentials_key.encode())
    except ValueError as exc:
        raise CredentialKeyMissing("CREDENTIALS_KEY is not a valid Fernet key") from exc


def generate_password(length: int = 20) -> str:
    """Random password meeting common ATS rules: upper, lower, digit and symbol."""
    symbols = "!@#$%^&*-_=+?"
    pools = [string.ascii_uppercase, string.ascii_lowercase, string.digits, symbols]
    chars = [secrets.choice(pool) for pool in pools]
    alphabet = "".join(pools)
    chars += [secrets.choice(alphabet) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def get_credential(db: Session, ats: str, tenant: str) -> TenantCredential | None:
    return db.scalar(select(TenantCredential).where(
        TenantCredential.ats == ats, TenantCredential.tenant == tenant.lower()))


def save_credential(db: Session, ats: str, tenant: str, username: str, password: str,
                    created_by_agent: bool = False) -> TenantCredential:
    token = _fernet().encrypt(password.encode()).decode()
    record = get_credential(db, ats, tenant)
    if record is None:
        record = TenantCredential(ats=ats, tenant=tenant.lower())
        db.add(record)
    record.username = username
    record.password_encrypted = token
    record.created_by_agent = created_by_agent
    db.commit()
    db.refresh(record)
    return record


class DbCredentialStore:
    """CredentialStore bound to one (ats, tenant); handed to adapter.ensure_authenticated()."""

    def __init__(self, db: Session, ats: str, tenant: str, signup_email: str | None):
        self.db, self.ats, self.tenant, self.signup_email = db, ats, tenant, signup_email

    def get(self) -> TenantCredentials | None:
        record = get_credential(self.db, self.ats, self.tenant)
        if record is None:
            return None
        try:
            password = _fernet().decrypt(record.password_encrypted.encode()).decode()
        except CredentialKeyMissing as exc:
            raise NeedsHuman(str(exc)) from exc
        except InvalidToken as exc:
            raise NeedsHuman(f"Stored {self.ats} password for '{self.tenant}' cannot be decrypted with "
                             "the current CREDENTIALS_KEY; re-enter it with PUT /credentials") from exc
        return TenantCredentials(record.username, password)

    def create(self) -> TenantCredentials:
        if not self.signup_email:
            raise NeedsHuman("Account creation needs an email; set it on the candidate profile")
        password = generate_password()
        try:
            save_credential(self.db, self.ats, self.tenant, self.signup_email, password, created_by_agent=True)
        except CredentialKeyMissing as exc:
            raise NeedsHuman(f"{exc}. Not creating a {self.ats} account for '{self.tenant}' "
                             "because its password could not be stored.") from exc
        return TenantCredentials(self.signup_email, password)
