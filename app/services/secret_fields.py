"""Tracker logins and API keys as they are stored in Mongo.

The app always works with plain values. This release reads both forms, plain text and encrypted, but still
writes plain text, so a later release that encrypts can be rolled back to this one.
Kept outside app.services.db: app.services.mongo imports it while that package is still loading.
"""
from functools import lru_cache

from bson.binary import Binary
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pymongo.synchronous.database import Database

from app.lib.log import get_logger
from config import Config

logger = get_logger("http")

# Text is a plain value; binary with this (user-defined) subtype is an encrypted one.
SEALED_SUBTYPE = 129

_TRACKER_TOKENS = {
    "anilist_token": "anilist",
    "mal_access_token": "mal",
    "mal_refresh_token": "mal",
    "simkl_access_token": "simkl",
    "simkl_refresh_token": "simkl",
}
_API_KEYS = (
    "rpdb_api_key", "top_poster_key", "gemini_api_key", "deepseek_api_key", "fanart_personal_key", "mdblist_api_key",
)
# Stored field -> the name its encryption is tied to, so a value can't be swapped into another field.
_USER = {field: field for field in (*_TRACKER_TOKENS, *_API_KEYS)}
_KITSU = {"access_token": "kitsu_access_token", "refresh_token": "kitsu_refresh_token"}
# Exact places only: a Nuvio claim keeps its own encrypted `fields.refresh_token`, which isn't ours to open.
_PLACES = {
    "users": {(): _USER},
    "kitsu_user_grants": {(): _KITSU},
    "tracker_account_claims": {("fields",): _USER, ("fields", "fields"): _KITSU},
    "tracker_account_transfers": {
        (): {"replaced_simkl_refresh": "simkl_refresh_token"},
        ("loser_fields",): _USER,
        ("moves", "*"): _USER,
        ("fields",): _USER,
        ("fields", "fields"): _KITSU,
    },
}


class UnreadableLoginError(ValueError):
    """A login that can't be opened was about to be used."""


class UnreadableSecret(str):
    """Stands in for a value that can't be opened.

    A tracker login keeps a placeholder text, so it still counts as linked; an API key is empty.
    Filters and writes use `stored`, so the row can still be saved, reconnected or deleted.
    """

    stored: Binary

    def __format__(self, spec):
        # Every tracker request puts the token in an f-string, so this stops the placeholder from being sent.
        if self:
            raise UnreadableLoginError("This login can't be read")
        return super().__format__(spec)


class _ShownExpired(int):
    """An expired flag added while reading because the login can't be opened. Never saved."""


def has_unreadable(value) -> bool:
    if isinstance(value, dict):
        return any(has_unreadable(item) for item in value.values())
    if isinstance(value, list):
        return any(has_unreadable(item) for item in value)
    return isinstance(value, UnreadableSecret)


@lru_cache(maxsize=2)
def _cipher(secret: str) -> AESSIV:
    key = HKDF(algorithm=SHA256(), length=64, salt=None, info=b"anisync tracker logins v1").derive(secret.encode())
    return AESSIV(key)


def seal_secret(value: str, name: str) -> Binary:
    """The same value always gives the same result, so equality filters keep working."""
    sealed = _cipher(Config.SECRET_KEY).encrypt(value.encode(), [name.encode()])
    return Binary(sealed, SEALED_SUBTYPE)


@lru_cache(maxsize=256)
def _report_unreadable(name: str, stored: bytes) -> None:
    logger.error("A stored %s can't be read; check that SECRET_KEY hasn't changed", name)


def _is_sealed(value) -> bool:
    return isinstance(value, Binary) and value.subtype == SEALED_SUBTYPE


def open_secret(stored: Binary, name: str) -> str:
    try:
        return _cipher(Config.SECRET_KEY).decrypt(bytes(stored), [name.encode()]).decode()
    except (InvalidTag, ValueError):
        _report_unreadable(name, bytes(stored))
        unreadable = UnreadableSecret("" if name in _API_KEYS else "unreadable")
        unreadable.stored = stored
        return unreadable


def _open_document(document, places: dict):
    """Open the encrypted values a query returned, in place."""
    if not isinstance(document, dict):
        return document
    for path, fields in places.items():
        targets = [document]
        for step in path:
            targets = [
                child for target in targets
                for child in (target.values() if step == "*" else (target.get(step),)) if isinstance(child, dict)
            ]
        for target in targets:
            for field, name in fields.items():
                if not _is_sealed(target.get(field)):
                    continue
                target[field] = value = open_secret(target[field], name)
                if isinstance(value, UnreadableSecret):
                    # Shown as "Session expired" and never used or counted as a rejection.
                    provider = _TRACKER_TOKENS.get(name)
                    flag = "token_expired" if fields is _KITSU else provider and f"{provider}_token_expired"
                    if flag and not target.get(flag):
                        target[flag] = _ShownExpired(1)
    return document


def _stored_values(value):
    """What to write: a value that couldn't be opened goes back exactly as it was. Never changes the input."""
    if isinstance(value, UnreadableSecret):
        return value.stored
    if type(value) is dict:
        return {key: _stored_values(item) for key, item in value.items() if not isinstance(item, _ShownExpired)}
    if type(value) is list:
        return [_stored_values(item) for item in value]
    return value


def _forms(value, name: str) -> list:
    if isinstance(value, UnreadableSecret):
        return [value.stored]
    return [value, seal_secret(value, name)] if isinstance(value, str) and value else [value]


def _secret_condition(condition, name: str):
    """Match a secret in either stored form."""
    if not isinstance(condition, dict):
        condition = {"$eq": condition}
    result = {}
    for operator, value in condition.items():
        if operator == "$exists":
            new = operator, value
        elif operator in ("$eq", "$ne"):
            forms = _forms(value, name)
            new = (operator, forms[0]) if len(forms) == 1 else ({"$eq": "$in", "$ne": "$nin"}[operator], forms)
        elif operator in ("$in", "$nin"):
            new = operator, [form for item in value for form in _forms(item, name)]
        else:
            raise ValueError(f"{operator} can't be used on {name}")
        if new[0] in result:
            raise ValueError(f"Conflicting conditions on {name}")
        result[new[0]] = new[1]
    return result


class SecretCursor:
    def __init__(self, cursor, places):
        self._cursor, self._places = cursor, places

    def sort(self, *args, **kwargs):
        self._cursor.sort(*args, **kwargs)
        return self

    def limit(self, *args, **kwargs):
        self._cursor.limit(*args, **kwargs)
        return self

    def close(self):
        self._cursor.close()

    def __iter__(self):
        return self

    def __next__(self):
        return _open_document(next(self._cursor), self._places)


class SecretCollection:
    """The operations AniSync uses on a collection that holds logins or keys. Anything else must be added here."""

    def __init__(self, collection):
        self._raw = collection
        self.name = collection.name
        self._places = _PLACES[self.name]
        self._names = {name for fields in self._places.values() for name in fields}
        # Only these two are searched by a secret.
        self._searchable = self._places[()] if self.name in ("users", "kitsu_user_grants") else {}
        for method in ("create_index", "drop_index", "index_information", "list_indexes"):
            setattr(self, method, getattr(collection, method))

    def _filter(self, query):
        if not query:
            return query
        result = {}
        for key, condition in query.items():
            if key in ("$or", "$and", "$nor"):
                result[key] = [self._filter(part) for part in condition]
            elif key in self._searchable:
                result[key] = _secret_condition(condition, self._searchable[key])
            elif key.startswith("$") or key.rpartition(".")[2] in self._names:
                raise ValueError(f"{key} can't be used in a filter on {self.name}")
            else:
                result[key] = condition
        return result

    def find_one(self, filter=None, *args, **kwargs):
        return _open_document(self._raw.find_one(self._filter(filter), *args, **kwargs), self._places)

    def find(self, filter=None, *args, **kwargs):
        return SecretCursor(self._raw.find(self._filter(filter), *args, **kwargs), self._places)

    def find_one_and_update(self, filter, update, *args, **kwargs):
        found = self._raw.find_one_and_update(self._filter(filter), _stored_values(update), *args, **kwargs)
        return _open_document(found, self._places)

    def find_one_and_delete(self, filter, *args, **kwargs):
        return _open_document(self._raw.find_one_and_delete(self._filter(filter), *args, **kwargs), self._places)

    def insert_one(self, document, *args, **kwargs):
        stored = _stored_values(document)
        result = self._raw.insert_one(stored, *args, **kwargs)
        document.setdefault("_id", stored["_id"])
        return result

    def replace_one(self, filter, replacement, *args, **kwargs):
        return self._raw.replace_one(self._filter(filter), _stored_values(replacement), *args, **kwargs)

    def update_one(self, filter, update, *args, **kwargs):
        return self._raw.update_one(self._filter(filter), _stored_values(update), *args, **kwargs)

    def delete_one(self, filter, *args, **kwargs):
        return self._raw.delete_one(self._filter(filter), *args, **kwargs)

    def delete_many(self, filter, *args, **kwargs):
        return self._raw.delete_many(self._filter(filter), *args, **kwargs)

    def count_documents(self, filter, *args, **kwargs):
        return self._raw.count_documents(self._filter(filter), *args, **kwargs)

    def aggregate(self, pipeline, *args, **kwargs):
        text = repr(pipeline)
        if any(name in text for name in self._names):
            raise ValueError(f"An aggregation on {self.name} can't read a secret")
        return self._raw.aggregate(pipeline, *args, **kwargs)


class SecretDatabase:
    """The app's database. Everything passes through except the collections that hold logins or keys."""

    def __init__(self, database: Database):
        self._raw = database

    def get_collection(self, name, *args, **kwargs):
        collection = self._raw.get_collection(name, *args, **kwargs)
        return SecretCollection(collection) if name in _PLACES else collection

    def __getitem__(self, name):
        return self.get_collection(name)

    def __getattr__(self, name):
        return self.get_collection(name) if name in _PLACES else getattr(self._raw, name)
