import tests  # noqa: F401  isort: skip

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from quart import Quart

from app.lib import mongo_session
from app.routes.auth import helpers
from app.services import db as db_package


class TestSessions(unittest.TestCase):
    def setUp(self):
        self.docs = {}
        self.collection = Mock()
        self.collection.find_one.side_effect = lambda q: self.docs.get(q["sid"])
        self.collection.delete_many.side_effect = lambda q: [self.docs.pop(sid, None) for sid in q["sid"]["$in"]]
        self.collection.update_one.side_effect = self.update
        self.enterContext(patch.object(db_package, "db", Mock(get_collection=Mock(return_value=self.collection))))
        self.app = Quart(__name__)
        self.interface = mongo_session.MongoSessionInterface()

    def update(self, query, change, upsert=False):
        found = query["sid"] in self.docs
        if found or upsert:
            self.docs[query["sid"]] = {**self.docs.get(query["sid"], {}), **query, **change["$set"]}
        return SimpleNamespace(matched_count=int(found))

    def open(self, sid=None):
        return self.interface.open_session(self.app, SimpleNamespace(path="/x", cookies={"session": sid} if sid else {}))

    def save(self, session):
        response = Mock()
        self.interface.save_session(self.app, session, response)
        return response

    def signed_in(self):
        session = self.open()
        session["user"] = {"uid": "7"}
        self.save(session).set_cookie.assert_called_once()
        return session.sid

    def test_a_late_save_does_not_undo_a_sign_out(self):
        sid = self.signed_in()
        late, leaving = self.open(sid), self.open(sid)
        leaving.clear()
        leaving.rotate()
        leaving["_flashes"] = ["Logged out."]
        self.save(leaving).set_cookie.assert_called_once()
        late["install_link_csrf"] = "x"
        response = self.save(late)
        self.assertNotIn(mongo_session.hashed_sid(sid), self.docs)
        response.set_cookie.assert_not_called()
        self.assertNotIn("user", self.open(sid))

    def test_normal_saves_still_work(self):
        sid = self.signed_in()
        session = self.open(sid)
        session["theme"] = "dark"
        self.save(session).set_cookie.assert_called_once()
        session = self.open(sid)
        self.assertEqual((session["user"], session["theme"]), ({"uid": "7"}, "dark"))
        session.rotate()
        self.save(session).set_cookie.assert_called_once()
        self.assertEqual(self.open(session.sid)["user"], {"uid": "7"})
        self.assertNotIn("user", self.open(sid))

    def test_an_old_cookie_never_reuses_its_session_id(self):
        sid = self.signed_in()
        late = self.open(sid)
        self.docs.clear()
        other = self.open(sid)
        self.assertNotEqual(other.sid, sid)
        other["x"] = 1
        self.save(other)
        late["y"] = 1
        self.save(late)
        self.assertNotIn("'uid'", str(self.docs))

    def test_message_survives_only_when_the_account_is_gone(self):
        for account, kept in ((None, True), ({"uid": "7"}, False)):
            session = self.open(self.signed_in())
            self.docs.clear()
            with patch.object(helpers, "exact_user", return_value=account):
                helpers.forget_deleted_account(session)
            session["_flashes"] = ["Could not finish."]
            self.assertEqual(self.save(session).set_cookie.called, kept)
            # Either way the old sign-in doesn't come back.
            self.assertNotIn("'uid'", str(self.docs))
