import json
import tempfile
import unittest
from pathlib import Path
from tools import pnl_split as ps


class Attribution(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rid = "20270103_01_01"
        self.log = self.root / (self.rid + ".json")
        self.data = dict(race_id=self.rid, mode="enabled", base=[0],
                         extra=[dict(idx120=1, race_id=self.rid, kumi="124")])
        self.bets = [("124", 200), ("123", 300)]
        self.wins = {"124": (1500, 4), "123": (700, 3)}

    def run_split(self, pay=5100):
        self.log.write_text(json.dumps(self.data))
        return ps.split(self.root, self.rid, self.bets, 500, pay, 2, settlement=(self.wins, set()))

    def test_tie(self):
        result = self.run_split()
        self.assertEqual(result["base"]["p"], 2100)
        self.assertEqual(result["s5"]["p"], 3000)

    def test_refund(self):
        self.run_split()
        result = ps.split(self.root, self.rid, self.bets, 300, 2100, 1,
                          settlement=(self.wins, {"4"}))
        self.assertEqual(result["s5"]["s"], 0)
        self.assertEqual(result["base"]["p"], 2100)

    def test_provisional(self):
        self.run_split()
        (self.root / "venue_01_race_01_raceresult.json").write_text(json.dumps(
            dict(maindata=dict(infolist3t=[dict(winno="1-2-4", dividend="&yen;1,500")], returnlist=["3"]))))
        result = ps.split(self.root, self.rid, self.bets, 500, 3300, 1, self.root)
        self.assertEqual(result["base"]["p"], 300)
        self.assertEqual(result["s5"]["p"], 3000)

    def test_shadow(self):
        self.data["mode"] = "shadow"
        self.assertIsNone(self.run_split())
        result = ps.split(self.root, self.rid, [("123",300)], 300, 0, 0)
        self.assertEqual(list(result), ["base"])

    def test_invalid(self):
        self.assertIsNone(ps.split(self.root, self.rid, self.bets, 500, 0, 0))
        self.assertIsNone(self.run_split(1))
        self.data["base"].append(1)
        self.assertIsNone(self.run_split())
