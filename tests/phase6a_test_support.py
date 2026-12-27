from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch


class MemoryUsers:
    def __init__(self, document):
        self.document = deepcopy(document)
        self.writes = []
        self.before_write = None

    def find_one(self, selector, projection=None):
        if self.document is None:
            return None
        for key, value in selector.items():
            if isinstance(value, dict) and ("$exists" in value or "$eq" in value):
                if "$exists" in value and (key in self.document) != value["$exists"]:
                    return None
                if "$eq" in value and self.document.get(key) != value["$eq"]:
                    return None
            elif self.document.get(key) != value:
                return None
        return deepcopy(self.document)

    def update_one(self, selector, change):
        self.writes.append(deepcopy((selector, change)))
        if self.before_write:
            mutate = self.before_write
            self.before_write = None
            mutate(self)
        if self.find_one(selector) is None:
            return SimpleNamespace(acknowledged=True, matched_count=0)
        self.document.update(deepcopy(change.get("$set", {})))
        for key in change.get("$unset", {}):
            self.document.pop(key, None)
        return SimpleNamespace(acknowledged=True, matched_count=1)


@contextmanager
def isolated_configure_save(user):
    collection = MemoryUsers(user)
    with (
        patch("app.routes.ui.config_form.users_collection", collection),
        patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
        patch("app.services.stremio_catalog_push.request_push"),
        patch("app.services.recommendations.trigger_recommendation_update_background"),
    ):
        yield collection
