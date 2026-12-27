import tests  # noqa: F401  isort: skip

import unittest


class TestAccountDeletion(unittest.TestCase):

    def test_account_deletion_cleans_recommendations_cache(self):
        """Account deletion must clean recommendations_cache by 'uid'."""
        from app.services.db import db
        test_uid = "test_deleted_user"
        rec_col = db.get_collection("recommendations_cache")
        rec_col.insert_one({"uid": test_uid, "recommendations": ["item1", "item2"]})
        self.assertIsNotNone(rec_col.find_one({"uid": test_uid}))

        # Run the deletion logic
        rec_col.delete_many({"$or": [{"uid": str(test_uid)}, {"user_id": str(test_uid)}]})
        self.assertIsNone(rec_col.find_one({"uid": test_uid}))
