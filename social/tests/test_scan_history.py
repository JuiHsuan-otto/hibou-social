"""Tests for scan_history.py (B-20261127-06).

    python3 -m unittest discover -s social/tests -v

Fake tokens are put together at run time so this file never holds one and the
history scan of this repo stays clean. The git tests use a throwaway repo in a
temp folder.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import scan_history as S  # noqa: E402

FAKE_META = 'E' + 'AA' + 'Bfake0TestOnly1NotReal2' + 'x' * 30
FAKE_THREADS = 'T' + 'HQ' + 'fake0TestOnly1NotReal2' + 'y' * 30
FAKE_PARAM = 'access_' + 'token=' + 'abc'
SHA_EAA = 'eaa' + '28c1' + '0' * 33          # a commit id that the Meta pattern matched in PR #29
OTHER_SHA = 'd' * 40


def log(*commits):
    """Build `git log -p --format=<HEADER>%H%n%B` text from (sha, message lines, patch lines)."""
    lines = []
    for sha, message, patch in commits:
        lines.append(S.HEADER + sha)
        lines += message + ['']
        lines += patch
    return [line + '\n' for line in lines]


def hits(*commits):
    return list(S.scan_lines(log(*commits)))


class ScanLinesTest(unittest.TestCase):
    def test_clean_history(self):
        self.assertEqual(hits(('a' * 40, ['queue: add posts'], ['diff --git a/x b/x', '+hello'])), [])

    def test_commit_header_is_not_scanned(self):
        self.assertEqual(hits((SHA_EAA, ['queue: add posts'], [])), [])

    def test_token_in_subject(self):
        found = hits(('a' * 40, [f'oops {FAKE_META}'], []))
        self.assertEqual([(c, p) for c, p, _ in found], [('a' * 40, 'message')])

    def test_token_in_body(self):
        found = hits(('a' * 40, ['add posts', '', f'token was {FAKE_THREADS}'], []))
        self.assertEqual([(c, p) for c, p, _ in found], [('a' * 40, 'message')])

    def test_token_in_patch(self):
        found = hits(('a' * 40, ['add posts'], ['diff --git a/x b/x', f'+{FAKE_META}']))
        self.assertEqual([(c, p) for c, p, _ in found], [('a' * 40, 'patch')])

    def test_access_token_parameter(self):
        self.assertEqual(len(hits(('a' * 40, [f'see https://graph.example/?{FAKE_PARAM}'], []))), 1)

    def test_shas_quoted_in_messages_are_masked(self):
        # GitHub's pull-request merge commit message, and git revert's.
        self.assertEqual(hits((OTHER_SHA, [f'Merge {SHA_EAA} into {OTHER_SHA}'], []),
                              ('b' * 40, ['Revert "x"', '', f'This reverts commit {SHA_EAA}.'], [])), [])

    def test_uppercase_token_next_to_a_sha_is_still_caught(self):
        self.assertEqual(len(hits(('a' * 40, [f'{SHA_EAA} {FAKE_META}'], []))), 1)

    def test_preview_never_prints_the_token(self):
        (_, _, shown), = hits(('a' * 40, [FAKE_META], []))
        self.assertNotIn(FAKE_META, shown)
        self.assertTrue(shown.startswith(FAKE_META[:6]))


class ScanGitTest(unittest.TestCase):
    """Real git: a fake token in a file and in a commit message must both be caught."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.git('init', '-q', '-b', 'main')
        self.commit('README.md', 'hello\n', 'start')

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(['git', '-c', 'commit.gpgsign=false', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                               '-C', str(self.root), *args], check=True, capture_output=True, text=True,
                              env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1'}).stdout.strip()

    def commit(self, name, content, message):
        (self.root / name).write_text(content, encoding='utf-8')
        self.git('add', name)
        self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def parts(self):
        return sorted((commit, part) for commit, part, _ in S.scan('HEAD', self.root))

    def test_clean(self):
        self.assertEqual(self.parts(), [])

    def test_token_in_a_file(self):
        sha = self.commit('config.txt', f'token: {FAKE_META}\n', 'add config')
        self.assertEqual(self.parts(), [(sha, 'patch')])

    def test_token_in_a_commit_message(self):
        sha = self.commit('notes.txt', 'nothing secret\n', f'add notes\n\nused {FAKE_META} to test')
        self.assertEqual(self.parts(), [(sha, 'message')])

    def test_both_places_and_older_commits(self):
        in_file = self.commit('config.txt', f'token: {FAKE_META}\n', 'add config')
        # Deleting the token later does not hide it: the removal patch shows it too.
        removed = self.commit('config.txt', 'token: (removed)\n', 'remove token')
        in_message = self.commit('notes.txt', 'x\n', f'oops {FAKE_THREADS}')
        self.commit('later.txt', 'y\n', 'later work')
        self.assertEqual(self.parts(), sorted([(in_file, 'patch'), (removed, 'patch'), (in_message, 'message')]))

    def test_command_fails_and_hides_the_value(self):
        self.commit('notes.txt', 'x\n', f'oops {FAKE_META}')
        out = subprocess.run([sys.executable, str(Path(S.__file__).resolve())], cwd=self.root,
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 1)
        self.assertIn('message', out.stdout)
        self.assertNotIn(FAKE_META, out.stdout + out.stderr)


if __name__ == '__main__':
    unittest.main()
