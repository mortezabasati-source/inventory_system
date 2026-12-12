import unittest

import pandas as pd

from modules.deviation_report import deviation_report


class DeviationReportTests(unittest.TestCase):
    def test_same_day_checks_keep_their_own_values_and_round_before_summing(self):
        checks = pd.DataFrame({
            'Datum': ['2026-12-12'] * 3,
            'SI_Code': [1, 1, 1],
            'Deviation': [-1, 2, -1],
        })
        items = pd.DataFrame({'Sl': ['1'], 'Pris (Kr)': [1], 'Vikt/Pcs': [3]})
        rows, shortage, surplus = deviation_report(checks, items)
        assert rows.Financial_Deviation.tolist() == [-0.33, 0.67, -0.33]
        assert (shortage, surplus) == (-0.66, 0.67)
