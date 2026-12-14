"""PO ledgers (variations and actuals) accept reductions: a minus on the weight
or the rate makes the line subtract, and a minus on both still subtracts."""
import unittest

from helpers.project_finance import compute_ledger_amounts, resolve_contract
from database import DatabaseManager


class LedgerSignTests(unittest.TestCase):
    def test_positive_line_unchanged(self):
        self.assertEqual(compute_ledger_amounts(2, 50000, 18), (100000.0, 18000.0, 118000.0))

    def test_negative_weight_reduces(self):
        self.assertEqual(compute_ledger_amounts(-2, 50000, 18), (-100000.0, -18000.0, -118000.0))

    def test_negative_rate_reduces(self):
        # A lump-sum discount: 1 x -25,000
        self.assertEqual(compute_ledger_amounts(1, -25000, 18), (-25000.0, -4500.0, -29500.0))

    def test_both_negative_still_reduces(self):
        self.assertEqual(compute_ledger_amounts(-2, -500, 0), (-1000.0, 0.0, -1000.0))

    def test_reduction_mirrors_addition(self):
        add = compute_ledger_amounts(3.333, 1234.56, 18)
        sub = compute_ledger_amounts(3.333, -1234.56, 18)
        self.assertEqual(tuple(-x for x in add), sub)


class CoerceTests(unittest.TestCase):
    def setUp(self):
        self.db = DatabaseManager.__new__(DatabaseManager)  # no connection needed

    def _coerce(self, kind, **f):
        f.setdefault('description', 'Discount')
        return self.db._coerce_ledger_row(kind, f)

    def test_both_ledgers_accept_negatives(self):
        for kind in ('variation', 'actual'):
            for q, r in ((-2, 100), (2, -100), (-2, -100)):
                vals, err = self._coerce(kind, quantity=q, rate=r, gst_rate=18)
                self.assertIsNone(err, (kind, q, r))
                self.assertEqual(vals['total_amount'], -236.0, (kind, q, r))

    def test_non_numbers_rejected(self):
        _, err = self._coerce('actual', quantity='abc', rate=1)
        self.assertTrue(err)
        _, err = self._coerce('actual', quantity='nan', rate=1)
        self.assertTrue(err)


class ContractTests(unittest.TestCase):
    def test_discount_in_actuals_reduces_final(self):
        a = compute_ledger_amounts(10, 50000, 18)
        d = compute_ledger_amounts(1, -20000, 18)
        actuals = {'taxable': a[0] + d[0], 'tax': a[1] + d[1], 'total': a[2] + d[2]}
        out = resolve_contract({'total': 700000}, {}, actuals, has_actuals=True)
        self.assertEqual(out['final']['total'], 590000 - 23600)


if __name__ == '__main__':
    unittest.main()
