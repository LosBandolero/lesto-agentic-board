"""to_utc_second accepts any ISO 8601 fraction on every supported Python (build #1 found 3.10 refusing '.9Z')."""
import unittest

from harness import ROOT  # noqa: F401  (puts the checkout on sys.path)

try:
    from lesto.storage.schema import to_utc_second
except ImportError:  # no SQLAlchemy: bin/setup not run
    to_utc_second = None


@unittest.skipIf(to_utc_second is None, "needs the .venv (run bin/setup)")
class FractionalSeconds(unittest.TestCase):
    def test_any_fraction_length_truncates_to_the_second(self):
        for text in ("2026-11-03T08:00:00Z", "2026-11-03T08:00:00.9Z", "2026-11-03T08:00:00.95Z",
                     "2026-11-03T08:00:00.123456789Z", "2026-11-03T08:00:00,5+00:00", "2026-11-03 08:00:00.9+00:00"):
            with self.subTest(text=text):
                self.assertEqual(to_utc_second(text).isoformat(), "2026-11-03T08:00:00+00:00")

    def test_offsets_are_converted_and_naive_is_refused(self):
        self.assertEqual(to_utc_second("2026-11-03T12:00:00.5+04:00").isoformat(), "2026-11-03T08:00:00+00:00")
        with self.assertRaises(ValueError):
            to_utc_second("2026-11-03T08:00:00.9")


if __name__ == "__main__":
    unittest.main()
