"""Checks for lender_revenue, with real figures in $ millions.   python3 -m unittest discover tools"""
import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_company_data import LENDER, lender_revenue

Y1, Y2 = ("2024-01-01", "2024-12-31"), ("2025-01-01", "2025-12-31")
def run(rev, **x): return lender_revenue(rev, {k: x.get(k, {}) for k in LENDER})

class LenderRevenue(unittest.TestCase):
    def test_fees_only_becomes_total(self):          # American Express
        self.assertEqual(run({Y2: 41304}, net={Y2: 72229}, fees={Y2: 41304})[Y2], 72229)
    def test_bank_without_a_net_line(self):          # M&T Bank
        self.assertEqual(run({Y2: 1657}, nii={Y2: 6948}, nonInt={Y2: 2742})[Y2], 9690)
    def test_interest_expense_is_deducted(self):     # Stifel
        self.assertEqual(run({Y2: 6348}, total={Y2: 6348}, net={Y2: 5530}, intExp={Y2: 818})[Y2], 5530)
    def test_net_line_with_other_costs_is_ignored(self):   # StoneX, Atlanticus
        self.assertEqual(run({Y2: 162443}, total={Y2: 162443}, net={Y2: 2928})[Y2], 162443)
        self.assertEqual(run({Y2: 1968}, total={Y2: 1968}, net={Y2: 557}, intExp={Y2: 302})[Y2], 1968)
    def test_ifrs_bank(self):                        # HSBC; Santander Brasil files its total in the wrong scale
        self.assertEqual(run({}, netIfrs={Y2: 68274}, nii={Y2: 34794})[Y2], 68274)
        self.assertNotIn(Y2, run({}, netIfrs={Y2: 806}, nii={Y2: 57630}))
    def test_definitions_are_not_mixed(self):
        self.assertNotIn(Y1, run({Y1: 38825, Y2: 41304}, net={Y2: 72229}))
    def test_ordinary_company_is_untouched(self):    # Tigo: its fee figure, not its total, has the scaling slip
        rev = {Y1: 54, Y2: 103}
        self.assertEqual(run(rev, total=rev, fees={Y2: 103536}, nii={Y2: -2}), rev)

if __name__ == "__main__": unittest.main()
