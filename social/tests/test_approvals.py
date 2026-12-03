"""Tests for approve.py and check_approvals.py (B-20261201-06).

    python3 -m unittest discover -s social/tests -v

check_approvals runs against a throwaway git repo in a temp folder; nothing
here touches the network or this repo's history.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import approve as A  # noqa: E402
import check_approvals as C  # noqa: E402

TAIPEI = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 4, 9, 0, tzinfo=TAIPEI)


def entry(entry_id, **fields):
    base = {'id': entry_id, 'status': 'draft', 'approved_by': None, 'approved_at': None}
    base.update(fields)
    return base


class ApproveTest(unittest.TestCase):
    def test_stamps_the_clock_time(self):
        queue = [entry('a'), entry('b')]
        self.assertEqual(A.approve(queue, ['a'], 'claude', NOW), [])
        self.assertEqual(queue[0]['status'], 'approved')
        self.assertEqual(queue[0]['approved_by'], 'claude')
        self.assertEqual(queue[0]['approved_at'], '2026-12-04T09:00:00+08:00')
        self.assertEqual(queue[1]['status'], 'draft')

    def test_converts_other_zones_to_taipei(self):
        queue = [entry('a')]
        A.approve(queue, ['a'], 'claude', datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc))
        self.assertEqual(queue[0]['approved_at'], '2026-12-04T09:00:00+08:00')

    def test_refuses_non_drafts_and_unknown_ids_without_changing_anything(self):
        queue = [entry('a'), entry('b', status='published', approved_by='otto', approved_at='2026-12-01T10:00:00+08:00')]
        problems = A.approve(queue, ['a', 'b', 'missing'], 'claude', NOW)
        self.assertEqual(len(problems), 2)
        self.assertTrue(any('b:' in p and 'published' in p for p in problems))
        self.assertTrue(any('missing' in p for p in problems))
        self.assertEqual(queue[0]['status'], 'draft')
        self.assertEqual(queue[1]['approved_at'], '2026-12-01T10:00:00+08:00')

    def test_needs_an_approver(self):
        self.assertTrue(A.approve([entry('a')], ['a'], '  ', NOW))


class CheckApprovalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'social').mkdir()
        self.git('init', '-q', '-b', 'main')

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, env=None):
        return subprocess.run(['git', '-c', 'commit.gpgsign=false', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                               '-C', str(self.root), *args], check=True, capture_output=True, text=True,
                              env={**os.environ, **(env or {})}).stdout.strip()

    def commit(self, queue, at):
        (self.root / 'social' / 'queue.json').write_text(json.dumps(queue, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        self.git('add', 'social/queue.json')
        self.git('commit', '-q', '-m', 'queue', env={'GIT_COMMITTER_DATE': at, 'GIT_AUTHOR_DATE': at})
        return self.git('rev-parse', 'HEAD')

    def problems(self, base, head='HEAD', now=NOW):
        return C.check(self.root, base, head, now)

    def test_pr34_prefilled_time_fails(self):
        # PR #34: the approval commit was 10:54:24 Taipei, approved_at said 11:40.
        base = self.commit([entry('old')], '2026-12-01T10:47:52+08:00')
        self.commit([entry('old'), entry('winter', status='approved', approved_by='grok-bot',
                                      approved_at='2026-12-01T11:40:00+08:00')], '2026-12-01T10:54:24+08:00')
        problems = self.problems(base)
        self.assertEqual(len(problems), 1)
        self.assertIn('winter', problems[0])
        self.assertIn('later than the commit', problems[0])

    def test_real_time_passes(self):
        base = self.commit([entry('a')], '2026-12-01T10:47:52+08:00')
        self.commit([entry('a', status='approved', approved_by='claude', approved_at='2026-12-01T10:54:00+08:00')],
                    '2026-12-01T10:54:24+08:00')
        self.assertEqual(self.problems(base), [])

    def test_small_clock_drift_is_allowed(self):
        base = self.commit([entry('a')], '2026-12-01T10:47:52+08:00')
        self.commit([entry('a', status='approved', approved_by='otto', approved_at='2026-12-01T10:57:00+08:00')],
                    '2026-12-01T10:54:24+08:00')
        self.assertEqual(self.problems(base), [])

    def test_each_commit_is_judged_on_its_own_time(self):
        # A later commit in the same pull request does not excuse an earlier pre-filled one.
        base = self.commit([entry('a')], '2026-12-01T10:00:00+08:00')
        self.commit([entry('a', status='approved', approved_by='x', approved_at='2026-12-01T11:40:00+08:00')],
                    '2026-12-01T10:54:00+08:00')
        self.commit([entry('a', status='approved', approved_by='x', approved_at='2026-12-01T11:40:00+08:00', note='later')],
                    '2026-12-01T12:00:00+08:00')
        self.assertEqual(len(self.problems(base)), 1)

    def test_unchanged_older_records_are_not_checked(self):
        # The base already holds a pre-filled time; touching that entry without
        # changing approved_at (for example adding approval_note) stays green.
        base = self.commit([entry('w', status='approved', approved_by='grok-bot', approved_at='2026-12-01T11:40:00+08:00')],
                           '2026-12-01T10:54:24+08:00')
        self.commit([entry('w', status='approved', approved_by='grok-bot', approved_at='2026-12-01T11:40:00+08:00',
                           approval_note='approved_at was filled in ahead')], '2026-12-04T07:00:00+08:00')
        self.assertEqual(self.problems(base), [])

    def test_future_time_fails_even_when_the_commit_date_is_moved(self):
        base = self.commit([entry('a')], '2026-12-01T10:00:00+08:00')
        self.commit([entry('a', status='approved', approved_by='x', approved_at='2026-12-31T10:00:00+08:00')],
                    '2026-12-31T10:00:00+08:00')
        problems = self.problems(base)
        self.assertEqual(len(problems), 1)
        self.assertIn('in the future', problems[0])

    def test_time_without_taipei_offset_fails(self):
        base = self.commit([entry('a')], '2026-12-01T10:00:00+08:00')
        self.commit([entry('a', status='approved', approved_by='x', approved_at='2026-12-01 10:30')],
                    '2026-12-01T11:00:00+08:00')
        self.assertIn('must be a time like', self.problems(base)[0])

    def test_nothing_to_check_on_the_base_itself(self):
        base = self.commit([entry('a', status='approved', approved_by='x', approved_at='2026-12-31T10:00:00+08:00')],
                           '2026-12-01T10:00:00+08:00')
        self.assertEqual(self.problems(base, head=base), [])

    def test_command_exit_code(self):
        base = self.commit([entry('a')], '2026-12-01T10:00:00+08:00')
        self.commit([entry('a', status='approved', approved_by='x', approved_at='2026-12-01T11:40:00+08:00')],
                    '2026-12-01T10:54:00+08:00')
        out = subprocess.run([sys.executable, str(Path(C.__file__)), '--root', str(self.root), '--base', base],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 1)
        self.assertIn('::error::', out.stdout)


if __name__ == '__main__':
    unittest.main()
