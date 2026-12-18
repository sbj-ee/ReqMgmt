"""Per-user API tokens for the ReqMgmt JSON API (v1.3.0).

ReqMgmt has user accounts with roles (administrator / user), so every token
belongs to one user and acts with exactly that user's permissions. A token is
``rm_`` + ``secrets.token_urlsafe(32)``. Only its SHA-256 hash is stored; the
raw token is shown once, right after it is created. Scope is ``read`` (safe
methods only: GET, HEAD, OPTIONS) or ``full`` (read and write).
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

TOKEN_PREFIX = "rm_"
TOKEN_PREFIX_DISPLAY_LEN = len(TOKEN_PREFIX) + 8
SCOPES = ("read", "full")
MAX_NAME = 100
# Only rewrite last_used_at when it is older than this, to limit writes.
LAST_USED_THROTTLE = timedelta(seconds=60)


def utc_now_naive():
    """Naive UTC timestamp, matching the DateTime columns used elsewhere."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def hash_token(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_token():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def make_model(db):
    """Define the ApiToken model on the app's SQLAlchemy instance."""

    class ApiToken(db.Model):
        __tablename__ = "api_tokens"
        __table_args__ = (
            db.UniqueConstraint("token_hash", name="uq_api_tokens_token_hash"),
            db.Index("ix_api_tokens_user_id", "user_id"),
        )

        id = db.Column(db.Integer, primary_key=True)
        user_id = db.Column(
            db.Integer,
            db.ForeignKey("users.id", name="fk_api_tokens_user_id", ondelete="CASCADE"),
            nullable=False,
        )
        name = db.Column(db.String(MAX_NAME), nullable=False)
        token_hash = db.Column(db.String(64), nullable=False)
        token_prefix = db.Column(db.String(16), nullable=False)
        scope = db.Column(db.String(8), nullable=False, default="read")
        created_at = db.Column(db.DateTime, nullable=False, default=utc_now_naive)
        last_used_at = db.Column(db.DateTime, nullable=True)
        revoked_at = db.Column(db.DateTime, nullable=True)

        user = db.relationship(
            "User",
            foreign_keys=[user_id],
            backref=db.backref("api_tokens", lazy="dynamic", cascade="all, delete-orphan"),
        )

        @property
        def is_active(self):
            return self.revoked_at is None

        def to_dict(self):
            def iso(v):
                return v.isoformat() + "Z" if v else None

            return {
                "id": self.id,
                "name": self.name,
                "token_prefix": self.token_prefix,
                "scope": self.scope,
                "created_at": iso(self.created_at),
                "last_used_at": iso(self.last_used_at),
                "revoked_at": iso(self.revoked_at),
                "active": self.is_active,
            }

    return ApiToken


def create_token(db, ApiToken, user_id, name, scope):
    """Create a token for user_id. Returns (raw_token, row). Caller validates name/scope."""
    raw = generate_token()
    row = ApiToken(
        user_id=user_id,
        name=name,
        token_hash=hash_token(raw),
        token_prefix=raw[:TOKEN_PREFIX_DISPLAY_LEN],
        scope=scope,
    )
    db.session.add(row)
    db.session.commit()
    return raw, row


def bearer_from_request(request):
    """Return (present, credential).

    present is True when an Authorization header was sent at all; credential is
    the bearer value, or None when the header is not a usable Bearer header.
    """
    header = request.headers.get("Authorization")
    if header is None:
        return False, None
    parts = header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return True, None
    return True, parts[1].strip() or None


def lookup_token(ApiToken, raw):
    """Return the active token row matching raw, or None."""
    if not raw or not raw.startswith(TOKEN_PREFIX) or len(raw) > 200:
        return None
    digest = hash_token(raw)
    # populate_existing: never trust a cached row, so a revocation is seen immediately.
    row = ApiToken.query.filter_by(token_hash=digest).populate_existing().first()
    if row is None or not hmac.compare_digest(row.token_hash, digest):
        return None
    if row.revoked_at is not None:
        return None
    return row


def touch_last_used(db, row):
    """Record token use, at most once per LAST_USED_THROTTLE.

    Uses its own small UPDATE + commit; a failure here never fails the API request.
    """
    now = utc_now_naive()
    if row.last_used_at is not None and now - row.last_used_at < LAST_USED_THROTTLE:
        return
    try:
        db.session.execute(
            db.update(type(row))
            .where(type(row).id == row.id)
            .values(last_used_at=now)
            .execution_options(synchronize_session=False)
        )
        db.session.commit()
    except Exception:  # pragma: no cover - e.g. transient lock timeout
        db.session.rollback()
