import uuid
from datetime import UTC, datetime
from hashlib import sha256

from quart.sessions import SessionInterface, SessionMixin
from quart.wrappers import Websocket

# Mongo stores session IDs as "sha256:<hash>". A cookie holding that text must never sign anyone in.
_HASHED_PREFIX = "sha256:"


def hashed_sid(sid: str) -> str:
    return _HASHED_PREFIX + sha256(sid.encode()).hexdigest()


def _find_session(collection, sid: str) -> dict | None:
    stored = hashed_sid(sid)
    doc = collection.find_one({"sid": stored})
    if doc:
        return doc
    # Match and update in one guarded write. Another worker may already have done it.
    collection.update_one({"sid": sid}, {"$set": {"sid": stored}})
    return collection.find_one({"sid": stored})


def _delete_session(collection, sid):
    if sid:
        collection.delete_many({"sid": {"$in": [sid, hashed_sid(sid)]}})


class MongoSession(dict, SessionMixin):
    def __init__(self, initial=None, sid=None):
        super().__init__(initial or {})
        self.sid = sid
        # The ID this session was read from the database with; None for a new one.
        self.stored_sid = None
        self.accessed = False
        self.modified = False

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.accessed = True
        self.modified = True

    def __delitem__(self, key):
        super().__delitem__(key)
        self.accessed = True
        self.modified = True

    def clear(self):
        super().clear()
        self.accessed = True
        self.modified = True

    def pop(self, key, *args):
        self.accessed = True
        self.modified = True
        return super().pop(key, *args)

    def popitem(self):
        self.accessed = True
        self.modified = True
        return super().popitem()

    def update(self, *args, **kwargs):
        self.accessed = True
        self.modified = True
        super().update(*args, **kwargs)

    def setdefault(self, key, default=None):
        self.accessed = True
        self.modified = True
        return super().setdefault(key, default)

    def rotate(self):
        """Regenerate session ID to prevent session fixation attacks on login/elevation."""
        old_sid = self.sid
        self.sid = str(uuid.uuid4())
        self.accessed = True
        self.modified = True
        if old_sid:
            try:
                from app.services.db import db

                _delete_session(db.get_collection("sessions"), old_sid)
            except Exception:
                pass
        return self.sid


class MongoSessionInterface(SessionInterface):
    def __init__(self, collection_name="sessions"):
        self.collection_name = collection_name

    def open_session(self, app, request):
        if isinstance(request, Websocket):
            # AniSync has no websockets; without a session, bots that try one get a plain refusal.
            return self.null_session_class()
        if request.path in ("/privacy", "/privacy.json"):
            return MongoSession()

        from app.services.db import db

        cookie_name = app.config.get("SESSION_COOKIE_NAME", "session")
        sid = request.cookies.get(cookie_name)
        if not sid or sid.startswith(_HASHED_PREFIX):
            return MongoSession(sid=str(uuid.uuid4()))

        try:
            doc = _find_session(db.get_collection(self.collection_name), sid)
            if doc:
                # Check expiration
                if doc.get("expiry") and datetime.now(UTC).replace(tzinfo=None) > doc["expiry"]:
                    _delete_session(db.get_collection(self.collection_name), sid)
                    return MongoSession(sid=str(uuid.uuid4()))
                session = MongoSession(doc.get("data", {}), sid=sid)
                session.stored_sid = sid
                return session
            # Never reuse the ID of a session that is gone: a slow request could still save its old sign-in there.
            return MongoSession(sid=str(uuid.uuid4()))
        except Exception:
            pass

        return MongoSession(sid=sid)

    def save_session(self, app, session, response):
        from app.services.db import db

        domain = self.get_cookie_domain(app)
        path = self.get_cookie_path(app)
        cookie_name = app.config.get("SESSION_COOKIE_NAME", "session")

        if not session:
            if session.modified:
                response.delete_cookie(cookie_name, domain=domain, path=path)
                try:
                    _delete_session(db.get_collection(self.collection_name), session.sid)
                except Exception:
                    pass
            return

        # If not modified and not accessed, no need to save
        if not session.accessed and not session.modified:
            return

        expiry = datetime.now(UTC).replace(tzinfo=None) + app.permanent_session_lifetime

        stored = session.stored_sid == session.sid
        try:
            result = db.get_collection(self.collection_name).update_one(
                {"sid": hashed_sid(session.sid)}, {"$set": {"data": dict(session), "expiry": expiry}}, upsert=not stored
            )
            if stored and not result.matched_count:
                # Signed out or replaced while this request was running: don't bring the old session back,
                # and leave the browser's newer cookie alone.
                return
        except Exception:
            pass

        cookie_secure = self.get_cookie_secure(app)
        try:
            from quart import has_request_context, request
            if has_request_context():
                is_https = request.scheme == "https" or request.headers.get("X-Forwarded-Proto") == "https"
                cookie_secure = cookie_secure and is_https
        except Exception:
            pass

        response.set_cookie(
            cookie_name,
            session.sid,
            expires=expiry,
            httponly=self.get_cookie_httponly(app),
            domain=domain,
            path=path,
            secure=cookie_secure,
            samesite=self.get_cookie_samesite(app),
        )
