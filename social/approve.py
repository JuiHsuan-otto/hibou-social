"""Approve queue drafts, taking the approval time from the clock.

    python3 social/approve.py --by claude ID [ID ...]            # print what would change
    python3 social/approve.py --by claude ID [ID ...] --write    # save queue.json

approved_at is always the moment this runs; there is no option to type a time,
so the record shows when the approval really happened (B-20261201-06). Only
`draft` entries can be approved here. The whole queue must still pass
validate.py, or nothing is written. check_approvals.py fails a pull request
whose approved_at is later than the commit that wrote it.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate as V  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
TAIPEI = timezone(timedelta(hours=8))


def approve(queue, ids, by, now):
    """Mark the drafts approved in place. Returns problems; nothing changes if there are any."""
    entries = {e.get('id'): e for e in queue if isinstance(e, dict)}
    problems = []
    if not by.strip():
        problems.append('--by cannot be empty')
    for entry_id in ids:
        entry = entries.get(entry_id)
        if entry is None:
            problems.append(f'{entry_id}: not in queue.json')
        elif entry.get('status') != 'draft':
            problems.append(f"{entry_id}: status is {entry.get('status')!r}; only drafts can be approved here")
    if problems:
        return problems
    stamp = now.astimezone(TAIPEI).isoformat(timespec='seconds')
    for entry_id in ids:
        entries[entry_id].update(status='approved', approved_by=by.strip(), approved_at=stamp)
    return []


def main(argv=None):
    parser = argparse.ArgumentParser(description='Approve queue drafts with the approval time taken from the clock.')
    parser.add_argument('ids', nargs='+', help='queue entry ids to approve')
    parser.add_argument('--by', required=True, help='who approves, for example claude or otto')
    parser.add_argument('--root', type=Path, default=REPO_ROOT, help='hibou-social repo root')
    parser.add_argument('--write', action='store_true', help='save queue.json (default: print only)')
    args = parser.parse_args(argv)

    queue_path = args.root / 'social' / 'queue.json'
    queue = json.loads(queue_path.read_text(encoding='utf-8'))
    problems = approve(queue, args.ids, args.by, datetime.now(TAIPEI))
    if not problems:
        problems = [f'{entry_id}: {problem}' for entry_id, problem in V.validate_queue(queue, args.root)]
    if problems:
        for line in problems:
            print(f'::error::{line}', file=sys.stderr)
        print('queue.json not written', file=sys.stderr)
        return 1
    for entry in queue:
        if isinstance(entry, dict) and entry.get('id') in args.ids:
            print(f"{entry['id']}: approved by {entry['approved_by']} at {entry['approved_at']}")
    if not args.write:
        print('print only; add --write to save', file=sys.stderr)
        return 0
    queue_path.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'{len(args.ids)} entries approved in {queue_path.relative_to(args.root)}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
