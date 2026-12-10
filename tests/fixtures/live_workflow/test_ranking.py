import unittest

from ranking import rank


class RankingTest(unittest.TestCase):
    def test_unique(self):
        self.assertEqual(rank([("a", 9), ("b", 10)]), [("b", 10), ("a", 9)])
