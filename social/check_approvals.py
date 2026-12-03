"""Pull-request check: an approval time cannot be later than the commit that wrote it.

    python3 social/check_approvals.py --base origin/main --head HEAD

Approvals are written into social/queue.json by editing the file, or with
approve.py, which takes the time from the clock. PR #34 (B-20261201-06)
committed three approvals at 10:54 Taipei that said approved_at 11:40: the
time had been filled in ahead, so the record could not show when the posts
were really approved.

For every commit in base..head that touches queue.json, each entry whose
approved_at was added or changed in that commit must have an approved_at no
later than the commit's own time (SKEW allows for clock drift) and no later
than now. Entries whose approved_at did not change are not checked, so older
records never fail a new pull request.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate as V  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
QUEUE = 'social/queue.json'
TAIPEI = timezone(timedelta(hours=8))
SKEW = timedelta(minutes=5)


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, check=True).stdout


def queue_at(root, commit):
    """Entries by id at that commit; {} when the file is missing or not valid JSON."""
    try:
        data = json.loads(git(root, 'show', f'{commit}:{QUEUE}'))
    except (subprocess.CalledProcessError, ValueError):
        return {}
    if not isinstance(data, list):
        return {}
    return {e.get('id'): e for e in data if isinstance(e, dict)}


def taipei(moment):
    return moment.astimezone(TAIPEI).isoformat(timespec='seconds')


def check(root, base, head, now):
    """Return a list of problems, one line each."""
    problems = []
    commits = git(root, 'rev-list', '--reverse', '--topo-order', f'{base}..{head}', '--', QUEUE).split()
    for commit in commits:
        stamp, *parents = git(root, 'log', '-1', '--format=%ct %P', commit).split()
        committed = datetime.fromtimestamp(int(stamp), timezone.utc)
        before = queue_at(root, parents[0]) if parents else {}
        after = queue_at(root, commit)
        for entry_id, entry in after.items():
            value = entry.get('approved_at')
            if not value or (before.get(entry_id) or {}).get('approved_at') == value:
                continue
            where = f'{commit[:8]} {entry_id}'
            when = V.parse_publish_at(value)
            if when is None:
                problems.append(f'{where}: approved_at {value!r} must be a time like 2026-12-04T10:30:00+08:00')
            elif when > committed + SKEW:
                problems.append(f'{where}: approved_at {value} is later than the commit that wrote it '
                                f'({taipei(committed)}). Write the time the approval really happened: '
                                f'python3 social/approve.py does it from the clock.')
            elif when > now + SKEW:
                problems.append(f'{where}: approved_at {value} is in the future (now {taipei(now)}).')
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description='Check that queue approvals were not time-stamped ahead.')
    parser.add_argument('--base', default='origin/main', help='commits already accepted (default: origin/main)')
    parser.add_argument('--head', default='HEAD', help='last commit to check (default: HEAD)')
    parser.add_argument('--root', type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)

    problems = check(args.root, args.base, args.head, datetime.now(timezone.utc))
    for line in problems:
        print(f'::error::{line}')
    print(f'approval times: {len(problems)} problems in {args.base}..{args.head}')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
