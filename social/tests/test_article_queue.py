"""The article-queue day cap must follow the publisher's daily cap."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import article_queue as A  # noqa: E402
import publish as P  # noqa: E402


class DayCapTests(unittest.TestCase):
    def test_day_cap_matches_publisher_cap(self):
        self.assertEqual(A.THREADS_DAY_CAP, P.DAILY_POST_CAP)
        self.assertEqual(A.THREADS_DAY_CAP, 15)


if __name__ == '__main__':
    unittest.main()
