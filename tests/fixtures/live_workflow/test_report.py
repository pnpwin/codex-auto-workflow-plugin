import unittest

from report import clipped_total, load_options, render


class ReportTest(unittest.TestCase):
    def test_total(self):
        self.assertEqual(clipped_total([-2, 4, 3]), 7)

    def test_render(self):
        self.assertEqual(render([("blue", 5)], load_options('{"separator":"|"}')),
                         "name|score\nblue|5")
