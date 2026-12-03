"""CI check: nothing that looks like a Meta or Threads token anywhere in git history.

    python3 social/scan_history.py            # HEAD and everything before it
    python3 social/scan_history.py REV

Every patch and every commit message (subject and body) reachable from REV is
read. The one line skipped is each commit's own "<sha>" header: a pull-request
merge commit whose SHA began with eaa matched the Meta pattern (PR #29), and
PR #29's fix dropped the messages along with the headers (B-20261127-06).

Full 40-character lowercase hex SHAs inside messages, such as GitHub's
"Merge <sha> into <sha>" or "This reverts commit <sha>", are masked before
matching: a run of lowercase hex is a commit id, not a token.

A hit is printed with the commit and a short masked preview, never the whole
value, because this repo's Actions logs are public.
"""
from __future__ import annotations

import re
import subprocess
import sys

# The [..] brackets keep this file from matching its own patterns.
TOKEN_RE = re.compile(r'E[A]A[A-Za-z0-9]{20,}|T[H]Q[A-Za-z0-9]{20,}|access_token[=]', re.IGNORECASE)
SHA_RE = re.compile(r'(?<![0-9A-Fa-f])[0-9a-f]{40}(?![0-9A-Fa-f])')
HEADER = '\x1e'
HEADER_RE = re.compile(HEADER + r'([0-9a-f]{40})')
LOG_FORMAT = f'--format={HEADER}%H%n%B'


def preview(text):
    return f'{text[:6]}… ({len(text)} characters)'


def scan_lines(lines):
    """Yield (commit, 'message' or 'patch', preview) for every token-like match.

    `lines` is `git log -p --format=<HEADER>%H%n%B` output: a header line with
    the SHA, the commit message, then the patch.
    """
    commit, part = '(unknown)', 'patch'
    for line in lines:
        line = line.rstrip('\n')
        header = HEADER_RE.fullmatch(line)
        if header:
            commit, part = header.group(1), 'message'
            continue
        if part == 'message' and line.startswith('diff --git '):
            part = 'patch'
        for match in TOKEN_RE.finditer(SHA_RE.sub('<sha>', line)):
            yield commit, part, preview(match.group(0))


def scan(rev='HEAD', root='.'):
    proc = subprocess.Popen(['git', '-C', str(root), 'log', '-p', LOG_FORMAT, rev], stdout=subprocess.PIPE,
                            text=True, encoding='utf-8', errors='replace')
    hits = list(scan_lines(proc.stdout))
    if proc.wait() != 0:
        raise RuntimeError(f'git log {rev} failed')
    return hits


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    rev = argv[0] if argv else 'HEAD'
    hits = scan(rev)
    for commit, part, shown in hits:
        print(f'::error::commit {commit[:12]} {part}: {shown}')
    if hits:
        print('::error::something that looks like a token is in the git history')
        return 1
    print(f'no tokens in the history of {rev} (patches and commit messages)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
