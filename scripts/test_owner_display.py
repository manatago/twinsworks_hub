import unittest

from app.dashboard import _owner_label


class OwnerDisplayTest(unittest.TestCase):
    def test_account_aliases(self):
        for name in ("manatago", "manatago（田子森）", "田子森"):
            self.assertEqual(_owner_label(name), "田子森")
        self.assertEqual(_owner_label("新谷"), "新谷")
