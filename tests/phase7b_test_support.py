from copy import deepcopy
from types import SimpleNamespace


def value_at(document, path):
    value = document
    for key in path.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def matches(document, selector):
    for key, condition in selector.items():
        if key == "$or":
            if not any(matches(document, clause) for clause in condition):
                return False
            continue
        value = value_at(document, key)
        if isinstance(condition, dict):
            for op, expected in condition.items():
                if op == "$eq" and value != expected:
                    return False
                if op == "$ne" and value == expected:
                    return False
                if op == "$in" and value not in expected:
                    return False
                if op == "$gt" and (value is None or value <= expected):
                    return False
                if op == "$exists" and (key in document) != expected:
                    return False
        elif isinstance(value, list):
            if condition not in value:
                return False
        elif value != condition:
            return False
    return True


class Results(list):
    def limit(self, count):
        return self[:count]


class Documents:
    def __init__(self):
        self.rows = []

    def insert_one(self, doc):
        self.rows.append(deepcopy({"_id": len(self.rows) + 1, **doc}))
        return SimpleNamespace(acknowledged=True)

    def find(self, selector):
        return Results(deepcopy(row) for row in self.rows if matches(row, selector))

    def find_one(self, selector, projection=None):
        found = self.find(selector)
        if not found:
            return None
        row = found[0]
        if projection and all(not flag for flag in projection.values()):
            return {key: value for key, value in row.items() if key not in projection}
        return row

    def distinct(self, key, selector):
        return list(dict.fromkeys(value_at(row, key) for row in self.find(selector)))

    def delete_one(self, selector):
        found = next((i for i, row in enumerate(self.rows) if matches(row, selector)), None)
        if found is not None:
            self.rows.pop(found)
        return SimpleNamespace(deleted_count=int(found is not None))

    def delete_many(self, selector):
        self.rows[:] = [row for row in self.rows if not matches(row, selector)]

    def find_one_and_delete(self, selector):
        row = self.find_one(selector)
        if row is not None:
            self.delete_one({"_id": row["_id"]})
        return row

    def update_one(self, selector, updates, *, upsert=False):
        row = next((row for row in self.rows if matches(row, selector)), None)
        if row is None:
            if upsert:
                self.insert_one({**selector, **updates.get("$setOnInsert", {})})
            return SimpleNamespace(acknowledged=True, matched_count=0)
        for key, value in updates.get("$set", {}).items():
            dest = row
            parents = key.split(".")
            for name in parents[:-1]:
                dest = dest.setdefault(name, {})
            dest[parents[-1]] = deepcopy(value)
        for key in updates.get("$unset", {}):
            row.pop(key, None)
        return SimpleNamespace(acknowledged=True, matched_count=1)


class Database:
    def __init__(self):
        self.collections = {}

    def get_collection(self, name):
        return self.collections.setdefault(name, Documents())


class Browser(dict):
    rotations = 0

    def rotate(self):
        self.rotations += 1
