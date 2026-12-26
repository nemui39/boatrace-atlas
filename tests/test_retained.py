import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import pnl_split as ps


class TestRetained(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.day, self.rid = '20261226', '20261226_24_01'
        self.root = Path(tmp.name) / 's5' / self.day
        self.root.mkdir(parents=True)
        self.a = 'v39d ' + json.dumps(dict(reason='retain v38r9 test', ids=[self.rid]))
        self.b = "S5 retain parent ['" + self.rid + "'] ValueError parent fallback"
        self.log = self.a + '\n' + self.b
        self.ticket = dict(idx120=0, kumi='123', race_id=self.rid)
        self.order = dict(idx120=0, amount=200, in_A=True)
        self.detail = dict(status='bought', stake=200, tickets=[self.order])
        shared = dict(race_id=self.rid, forward_eligible=True, scale=dict(live=0, A=20, I30=0),
                      tickets_A=[self.ticket], stake_real_ledger=self.detail)
        self.race = dict(shared, proposal_push_rc=0, contract='s2_candidate_a_v1', status='done')
        self.proposal = dict(shared, runner='s2_sub_runner_v1')
        self.extra = {}

    def sync(self, args, **kw):
        folder = Path(args[-1])
        (folder / 'daily.log').write_text(self.log)
        for d, v in {**self.extra, 'races': self.race, 'proposals': self.proposal}.items():
            (folder / d).mkdir()
            (folder / d / (self.rid + '.json')).write_text(json.dumps(v))
        return subprocess.CompletedProcess(args, 0)

    def load(self):
        with patch.object(ps.subprocess, 'run', side_effect=self.sync):
            ps._cache_retained(self.day, self.root, 'test', [self.rid])
        return self.split()

    def split(self, bets=None):
        return ps.split(self.root, self.rid, bets if bets is not None else [('123', 200)], 200, 0, 0)

    def test_matched(self):
        self.assertEqual(self.load(), {'base': dict(s=200, p=0, n=1, h=0)})
        self.assertIsNone(self.split([('123', 300)]))
        self.assertIsNone(self.split([('124', 200)]))
        self.assertIsNone(self.split([('123', 200), ('123', 200)]))
        with patch.object(ps.subprocess, 'run', side_effect=AssertionError):
            ps._cache_retained(self.day, self.root, 'test', [self.rid])

    def test_logs(self):
        for lines in ('', self.a, self.b, self.log + '\n' + self.a, self.log + '\n' + self.b,
                      self.log.replace('24_01', '24_02'), self.log.replace('parent fallback', 'late'),
                      self.log.replace('retain v38r9', 'unknown'), self.log.replace('20261226', '20261225'),
                      self.log.replace('v39d {', 'v39d xxx'), self.log.replace('ValueError', 'Other')):
            with self.subTest(lines=lines):
                self.log = lines
                self.assertIsNone(self.load())

    def test_conflicts(self):
        for name in ['s5', 'v38r10']:
            self.extra = {name: {}}
            self.assertIsNone(self.load())
        self.extra = {}
        for obj, k, val in [(self.proposal, 'race_id', 'x'), (self.race, 'status', 'aborted'),
                             (self.proposal, 'runner', 'other'), (self.race, 'forward_eligible', False),
                             (self.race, 'proposal_push_rc', 1), (self.proposal, 'tickets_A', []),
                             (self.proposal, 'scale', {'A': 15}), (self.detail, 'stake', 100),
                             (self.order, 'idx120', True), (self.ticket, 'idx120', 120),
                             (self.ticket, 'kumi', '124'), (self.order, 'amount', 100),
                             (self.order, 'in_A', False), (self.detail, 'status', 'not_bought')]:
            with self.subTest(k=k):
                save = obj[k]
                obj[k] = val
                self.assertIsNone(self.load())
                obj[k] = save

    def test_preserve_normal_data(self):
        self.assertTrue(self.load())
        note = self.root / (self.rid + '.json')
        note.write_text('{')
        self.assertIsNone(self.split())
        note.write_text(json.dumps(dict(race_id=self.rid, mode='enabled', base=[],
                                        extra=[dict(self.ticket)])))
        self.assertEqual(self.split(), {'s5': dict(n=1, s=200, p=0, h=0)})

    def test_settlement(self):
        self.assertTrue(self.load())
        def calc(stake, pay, h, refund):
            return ps.split(self.root, self.rid, [('123', 200)], stake, pay, h,
                            settlement=({'123': (220, 1)}, refund))
        self.assertEqual(calc(200, 440, 1, set())['base']['p'], 440)
        self.assertIsNone(calc(200, 400, 1, set()))
        self.assertEqual(calc(0, 0, 0, {'3'})['base']['s'], 0)

    def test_transport(self):
        for err in (OSError(), subprocess.TimeoutExpired('sync', 1)):
            with patch.object(ps.subprocess, 'run', side_effect=err):
                self.assertEqual(ps.sync_logs(self.day, self.root.parents[1], 'test', [self.rid]), self.root)
                self.assertIsNone(self.split())
        with patch.object(ps.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)):
            ps._cache_retained(self.day, self.root, 'test', [self.rid])
            self.assertIsNone(self.split())
        with patch.object(ps.subprocess, 'run', side_effect=AssertionError):
            ps._cache_retained(self.day, self.root, 'test', ['20261225_24_01', '../x', '--foo', 'x', None])

    def test_malformed_marker(self):
        self.assertTrue(self.load())
        f = self.root / '.retained' / (self.rid + '.json')
        for x in ['bad', 'null', '{"contract": "other"}']:
            f.write_text(x)
            self.assertIsNone(self.split())
