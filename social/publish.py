"""Publish approved HiBOU Threads posts through the official Threads API.

Facebook Page link posts and Instagram photos in the same queue use the Meta
Graph API. They stay a dry-run unless FB_PUBLISH_ENABLED or IG_PUBLISH_ENABLED
is true and the run is on main. A missing page token or Instagram id skips
that platform and does not change Threads.

    python3 social/publish.py check                          # read-only health check
    python3 social/publish.py publish                        # send what is due
    python3 social/publish.py publish --dry-run              # show what would be sent
    python3 social/publish.py publish --entry-id 2026-10-30-bedtime

Tokens come only from environment variables. They are never printed, written
to a file or put in an error message.

Every mode checks the Threads account, the token age, and the 24-hour
publishing quota, then social/queue.json via validate.py. A wrong account,
an invalid token, or a used-up quota stops Threads only. A transient failure
of the quota lookup (HTTP 5xx, network error, timeout, or OAuthException
code 1 or 2) is retried twice with a short pause; if it is still down, the
run logs a warning and continues, and the queue's own daily cap still applies.
Facebook and Instagram are not blocked by a Threads preflight or publish
failure, and a failure on one of those platforms does not block the others.
The process exits non-zero if any platform genuinely failed. An invalid
queue.json still sends nothing.

An entry can never go out twice:
  1. only `approved` entries inside their time window are considered
     (article promos may run up to 3 hours late, never after 22:30 Taipei,
     and not within 3 hours of another same-platform post);
  2. if one of the account's recent posts already starts with the same first
     line, the entry is recorded as published instead of being sent;
  3. the entry is set to `publishing` and that change is pushed to GitHub
     before any API call that posts; if the push fails, that post is not sent;
  4. an entry left in `publishing` by an earlier run is reported, never retried.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import meta_publish as M  # noqa: E402
import validate as V  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
TAIPEI = timezone(timedelta(hours=8))
API = 'https://graph.threads.net/v1.0'

TOKEN_DAYS = 60
TOKEN_WARN_DAYS, TOKEN_ALARM_DAYS = 10, 3
QUOTA_STOP = 240           # Threads allows 250 API posts per rolling 24 hours
# Meta sometimes returns HTTP 500 / OAuthException code 1 on the quota lookup
# while the token is fine (threads-engage keeps working). Retry twice, then
# keep going and let DAILY_POST_CAP decide. A real quota or auth failure does not.
LIMIT_ATTEMPTS = 3
LIMIT_BACKOFF_SECONDS = (2, 5)
TRANSIENT_OAUTH_CODES = (1, 2)
DAILY_POST_CAP = 15        # top-level Threads posts per Taipei day, queue + Claude trend/bedtime tasks; Otto raised 4 to 15 on 2026-12-02; test posts excluded
RECENT_LIMIT = 25          # recent posts read for the duplicate check and the daily cap
POLL_EVERY, POLL_MAX, POLL_FALLBACK = 5, 60, 30
# Video containers stay IN_PROGRESS longer than images. Threads troubleshooting
# says to poll about once a minute, for no more than 5 minutes.
VIDEO_POLL_EVERY, VIDEO_POLL_MAX = 10, 300
WINDOWS = {
    'morning': timedelta(minutes=90),
    'noon': timedelta(minutes=90),
    'evening': timedelta(minutes=90),
    'bedtime': timedelta(hours=2),
    'test': timedelta(hours=24),
}
BEDTIME_CUTOFF = (23, 30)
# Article promos (source "article:...") may leave up to 3 hours late so a dropped
# evening cron can be caught by a later one. Nothing goes out after 22:30 Taipei.
# The extra time never shortens the slot window above. A promo already past its
# slot window waits if another same-platform post is within POST_GAP.
ARTICLE_LATE = timedelta(hours=3)
ARTICLE_HARD_STOP = (22, 30)
POST_GAP = timedelta(hours=3)
BOT_NAME, BOT_EMAIL = 'hibou-social bot', 'noreply@ihibou.com'
ENTRY_ID_RE = re.compile(r'^[A-Za-z0-9._-]+$')


class Abort(Exception):
    """Stop the run: nothing more is sent and the workflow fails."""


class PostError(Exception):
    """A single post could not be created or published."""


class ApiError(Exception):
    def __init__(self, method, path, status, body):
        self.status, self.body = status, body
        # Only the path is shown: the token travels in the query or the form body.
        super().__init__(f'{method} {path} -> {status}: {body[:300]}')

    def _oauth(self):
        try:
            return json.loads(self.body).get('error') or {}
        except (ValueError, AttributeError):
            return {}

    @property
    def auth(self):
        err = self._oauth()
        message = str(err.get('message', self.body)).lower()
        return err.get('code') in (102, 190) or 'expired' in message

    @property
    def transient(self):
        """True for a blip that should not, by itself, stop publishing.

        HTTP 5xx, a network error or timeout (status 0), or OAuthException
        code 1 or 2. An expired or invalid token (code 190) is never transient.
        """
        if self.auth:
            return False
        if self.status == 0 or self.status >= 500:
            return True
        return self._oauth().get('code') in TRANSIENT_OAUTH_CODES


def http_api(method, path, params, token):
    params = dict(params)
    params['access_token'] = token
    url, data = API + path, None
    if method == 'GET':
        url += '?' + urllib.parse.urlencode(params)
    else:
        data = urllib.parse.urlencode(params).encode()
    request = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as e:
        raise ApiError(method, path, e.code, e.read().decode('utf-8', 'replace')) from None
    except urllib.error.URLError as e:
        raise ApiError(method, path, 0, str(e.reason)) from None
    except TimeoutError as e:
        raise ApiError(method, path, 0, str(e)) from None


def http_head(url):
    """Return (status, content type, size) for a public image URL."""
    request = urllib.request.Request(url, method='HEAD')
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.headers.get('Content-Type'), response.headers.get('Content-Length')
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get('Content-Type'), None
    except urllib.error.URLError as e:
        return 0, str(e.reason), None


def first_line(text):
    for line in (text or '').splitlines():
        if line.strip():
            return ' '.join(line.split())
    return ''


def parse_threads_time(value):
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%S%z').astimezone(TAIPEI)
    except (TypeError, ValueError):
        return None


def article_promo(entry):
    """True for queue rows produced from a live article (any platform)."""
    source = entry.get('source') if isinstance(entry, dict) else None
    return isinstance(source, str) and source.startswith('article:')


def slot_deadline(entry):
    """The original slot window, before the article-promo late extension."""
    start = V.parse_publish_at(entry['publish_at'])
    end = start + WINDOWS[entry['slot']]
    if entry['slot'] == 'bedtime':
        end = min(end, start.replace(hour=BEDTIME_CUTOFF[0], minute=BEDTIME_CUTOFF[1], second=0, microsecond=0))
    return start, end


def window(entry):
    start, end = slot_deadline(entry)
    if article_promo(entry):
        hard = start.replace(hour=ARTICLE_HARD_STOP[0], minute=ARTICLE_HARD_STOP[1], second=0, microsecond=0)
        late = start + ARTICLE_LATE
        # A post scheduled at or after 22:30 does not get a longer window.
        if hard > start:
            late = min(late, hard)
        if late > end:
            end = late
    return start, end


class Store:
    """queue.json plus the receipts; in GitHub Actions every change is committed and pushed."""

    def __init__(self, root, commit, branch='main'):
        self.root = Path(root)
        self.queue_path = self.root / 'social' / 'queue.json'
        self.receipts_dir = self.root / 'social' / 'receipts'
        self.commit, self.branch = commit, branch
        self.queue = self._read()

    def _read(self):
        return json.loads(self.queue_path.read_text(encoding='utf-8'))

    def entry(self, entry_id):
        return next((e for e in self.queue if isinstance(e, dict) and e.get('id') == entry_id), None)

    def _apply(self, entry_id, fields, receipt):
        entry = self.entry(entry_id)
        if entry is None:
            raise Abort(f'{entry_id} disappeared from queue.json')
        entry.update(fields)
        self.queue_path.write_text(json.dumps(self.queue, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if receipt:
            self.receipts_dir.mkdir(parents=True, exist_ok=True)
            path = self.receipts_dir / (receipt['ts'][:7] + '.jsonl')
            with path.open('a', encoding='utf-8') as f:
                f.write(json.dumps(receipt, ensure_ascii=False) + '\n')

    def _git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], capture_output=True, text=True)

    def _push(self, message):
        self._git('add', 'social/queue.json', 'social/receipts')
        if self._git('diff', '--cached', '--quiet').returncode == 0:
            return True
        done = self._git('-c', f'user.name={BOT_NAME}', '-c', f'user.email={BOT_EMAIL}', 'commit', '-q', '-m', message)
        if done.returncode != 0:
            return False
        return self._git('push', '-q', 'origin', f'HEAD:{self.branch}').returncode == 0

    def update(self, entry_id, fields, receipt=None, message='chore(threads): update queue'):
        self._apply(entry_id, fields, receipt)
        if not self.commit:
            return
        for _ in range(3):
            if self._push(message):
                return
            # Someone pushed in between (for example a new trend entry): rebuild this
            # one change on top of the newest main instead of merging JSON by hand.
            self._git('fetch', '-q', 'origin', self.branch)
            self._git('reset', '-q', '--hard', f'origin/{self.branch}')
            self.queue = self._read()
            self._apply(entry_id, fields, receipt)
        raise Abort(f'could not push the queue change for {entry_id}; stopped before doing anything else')


class Runner:
    def __init__(self, root=REPO_ROOT, env=None, api=http_api, clock=None, sleep=time.sleep, head=http_head, commit=None, meta_api=None):
        self.env = os.environ if env is None else env
        self.root = Path(root)
        self.token = self.env.get('HIBOU_THREADS_TOKEN', '').strip()
        self.fb_token = self.env.get('HIBOU_FB_PAGE_TOKEN', '').strip()
        self.ig_user_id = self.env.get('HIBOU_IG_USER_ID', '').strip()
        self._api, self.sleep, self.head = api, sleep, head
        self._meta_api = meta_api or M.graph
        self.now = clock or (lambda: datetime.now(TAIPEI))
        if commit is None:
            commit = self.env.get('GITHUB_ACTIONS') == 'true'
        self.branch = self.env.get('GITHUB_REF_NAME') or 'main'
        self.store = Store(self.root, commit, self.branch)
        self.summary = []
        self.user_id = None
        self.failed = False
        run_id = self.env.get('GITHUB_RUN_ID')
        self.run_id = run_id
        self.run_url = (f"{self.env.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                        f"{self.env.get('GITHUB_REPOSITORY', '')}/actions/runs/{run_id}") if run_id else None

    # ---- output -------------------------------------------------------------

    def say(self, line, level=None):
        print(f'::{level}::{line}' if level else line)
        prefix = {'error': '❌ ', 'warning': '⚠️ '}.get(level, '')
        self.summary.append(prefix + line)

    def write_summary(self, title):
        path = self.env.get('GITHUB_STEP_SUMMARY')
        if not path:
            return
        with open(path, 'a', encoding='utf-8') as f:
            f.write(f'## {title}\n\n' + ''.join(f'- {line}\n' for line in self.summary) + '\n')

    # ---- API ----------------------------------------------------------------

    def call(self, method, path, params=None):
        try:
            return self._api(method, path, params or {}, self.token)
        except ApiError as e:
            if e.auth:
                raise Abort('Threads token 無效或已過期，Threads 這次不發，佇列不改。'
                            '請 Otto 重新產生 token，更新 HIBOU_THREADS_TOKEN 與 HIBOU_THREADS_TOKEN_ISSUED') from None
            raise

    def publishing_limit(self):
        """Return the quota payload, or None if the lookup stayed temporarily down.

        Auth errors still raise Abort (via call). Any other non-transient error
        is re-raised so Threads stops. Facebook and Instagram are decided later.
        """
        path = f'/{self.user_id}/threads_publishing_limit'
        params = {'fields': 'quota_usage,config,reply_quota_usage,reply_config'}
        last = None
        for attempt in range(LIMIT_ATTEMPTS):
            try:
                return self.call('GET', path, params)
            except Abort:
                raise
            except ApiError as err:
                last = err
                if not err.transient or attempt == LIMIT_ATTEMPTS - 1:
                    break
                wait = LIMIT_BACKOFF_SECONDS[min(attempt, len(LIMIT_BACKOFF_SECONDS) - 1)]
                self.say(f'24 小時額度查詢暫時失敗，{wait} 秒後重試（第 {attempt + 1} 次）')
                self.sleep(wait)
        if last is not None and last.transient:
            self.say(
                f'讀不到 24 小時發文額度（{last}）。已重試 {LIMIT_ATTEMPTS - 1} 次，這次改靠每日上限繼續',
                'warning',
            )
            return None
        raise last

    def preflight(self):
        """Account, token age, quota. Returns True when the quota still has room."""
        if not self.token:
            raise Abort('HIBOU_THREADS_TOKEN 沒有設定')
        expected = self.env.get('HIBOU_THREADS_USERNAME', '').strip().lstrip('@')
        if not expected:
            raise Abort('HIBOU_THREADS_USERNAME 沒有設定')
        expected_id = self.env.get('HIBOU_THREADS_USER_ID', '').strip()
        me = self.call('GET', '/me', {'fields': 'id,username'})
        username, user_id = me.get('username'), str(me.get('id', ''))
        if username != expected:
            raise Abort(f'帳號不符：預期 @{expected}，實際 @{username}；Threads 這次不發')
        if expected_id and user_id != expected_id:
            raise Abort(f'帳號不符：預期 @{expected}（id {expected_id}），實際 @{username}（id {user_id}）；Threads 這次不發')
        self.user_id = user_id
        self.say(f'帳號：@{username}（id {user_id}）')
        if not expected_id:
            self.say('HIBOU_THREADS_USER_ID 還沒設定：請把上面的 id 填進 repo variable', 'warning')

        issued = self.env.get('HIBOU_THREADS_TOKEN_ISSUED', '').strip()
        try:
            left = TOKEN_DAYS - (self.now().date() - date.fromisoformat(issued)).days
        except ValueError:
            self.say('HIBOU_THREADS_TOKEN_ISSUED 沒有設定或格式不是 YYYY-MM-DD，無法計算 token 剩餘天數', 'warning')
        else:
            if left <= TOKEN_ALARM_DAYS:
                self.say(f'token 剩 {left} 天：請 Otto 今天就執行 social/refresh_token.sh', 'error')
                self.failed = True
            elif left <= TOKEN_WARN_DAYS:
                self.say(f'token 剩 {left} 天：請 Otto 執行 social/refresh_token.sh', 'warning')
            else:
                self.say(f'token 剩 {left} 天')

        limit = self.publishing_limit()
        if limit is None:
            # Transient lookup failure. Daily cap still applies inside the send loop.
            return True
        row = (limit.get('data') or [{}])[0]
        usage = row.get('quota_usage')
        total = (row.get('config') or {}).get('quota_total')
        replies = row.get('reply_quota_usage')
        reply_total = (row.get('reply_config') or {}).get('quota_total')
        self.say(f'24 小時額度：貼文 {usage}/{total}，回覆 {replies}/{reply_total}')
        if usage is not None and usage >= QUOTA_STOP:
            self.say(f'貼文額度已用 {usage}，達到 {QUOTA_STOP} 的停發線', 'error')
            return False
        return True

    def validate(self):
        problems = V.validate_queue(self.store.queue, self.root)
        for entry_id, problem in problems:
            print(f'::error::{entry_id}: {problem}')
        if problems:
            self.summary.append(f'❌ queue.json 有 {len(problems)} 項驗證錯誤（詳見 log）')
        return not problems

    def recent_posts(self):
        posts = self.call('GET', f'/{self.user_id}/threads',
                          {'fields': 'id,text,timestamp,permalink,media_type', 'limit': RECENT_LIMIT})
        return posts.get('data') or []

    # ---- helpers ------------------------------------------------------------

    def receipt(self, entry, action, **fields):
        row = {
            'ts': self.now().isoformat(timespec='seconds'),
            'entry_id': entry['id'], 'slot': entry.get('slot'), 'action': action,
            'container_id': None, 'media_id': None, 'permalink': None,
            'run_id': self.run_id, 'run_url': self.run_url, 'note': None,
        }
        row.update(fields)
        return row

    def posts_today(self, recent):
        today = self.now().date()
        test_ids = {str(e.get('published_id')) for e in self.store.queue if e.get('slot') == 'test' and e.get('published_id')}
        from_api = 0
        for post in recent:
            when = parse_threads_time(post.get('timestamp'))
            if when and when.date() == today and post.get('media_type') != 'REPOST_FACADE' and str(post.get('id')) not in test_ids:
                from_api += 1
        from_receipts = 0
        path = self.store.receipts_dir / f'{today.isoformat()[:7]}.jsonl'
        if path.exists():
            for line in path.read_text(encoding='utf-8').splitlines():
                row = json.loads(line)
                if row.get('platform') in ('facebook', 'instagram'):
                    continue
                if row.get('action') == 'post' and row.get('slot') != 'test' and row.get('ts', '')[:10] == today.isoformat():
                    from_receipts += 1
        return max(from_api, from_receipts)

    def wait_ready(self, container, media_type='TEXT'):
        every = VIDEO_POLL_EVERY if media_type == 'VIDEO' else POLL_EVERY
        limit = VIDEO_POLL_MAX if media_type == 'VIDEO' else POLL_MAX
        waited = 0
        while waited < limit:
            self.sleep(every)
            waited += every
            try:
                status = self.call('GET', f'/{container}', {'fields': 'status,error_message'})
            except ApiError:
                status = {}
            state = status.get('status')
            if state is None:
                # Images sometimes omit status; a short wait is enough. A video with
                # no status is still processing, so keep polling until the limit.
                if media_type != 'VIDEO':
                    self.sleep(max(POLL_FALLBACK - waited, 0))
                    return
                continue
            if state == 'FINISHED':
                return
            if state in ('ERROR', 'EXPIRED'):
                raise PostError(f'container {state}: {status.get("error_message", "")}')
        raise PostError(f'container not FINISHED after {limit}s')

    def create(self, params):
        container = self.call('POST', f'/{self.user_id}/threads', params).get('id')
        if not container:
            raise PostError('Threads returned no container id')
        self.wait_ready(container, params.get('media_type'))
        media_id = self.call('POST', f'/{self.user_id}/threads_publish', {'creation_id': container}).get('id')
        if not media_id:
            raise PostError(f'Threads returned no media id for container {container}')
        return container, media_id

    def late_promo_blocked(self, entry, now):
        """An article promo past its slot window must stay at least 3 hours from other posts.

        Inside the original slot window the schedule is unchanged. Past that, and
        still before the 22:30 cap, skip this run instead of stacking two posts.
        The entry stays approved so a later cron can send it once the gap is clear
        and the late window is still open.
        """
        if not article_promo(entry):
            return False
        _start, normal_end = slot_deadline(entry)
        if now <= normal_end:
            return False
        platform = V.entry_platform(entry)
        for other in self.store.queue:
            if not isinstance(other, dict) or other.get('id') == entry.get('id'):
                continue
            if V.entry_platform(other) != platform or other.get('slot') == 'test':
                continue
            if other.get('status') not in ('approved', 'publishing', 'published', 'posted_by_chrome'):
                continue
            anchor = V.parse_publish_at(other.get('published_at')) or V.parse_publish_at(other.get('publish_at'))
            if anchor and abs(anchor - now) < POST_GAP:
                return True
        return False

    def describe(self, entry):
        self.say(f"dry-run：{entry['id']} 會建立 {entry['media_type']} 貼文「{' / '.join(entry['text'][:40].splitlines())}」"
                 f"，主題 {entry.get('topic_tag') or '（無）'}")
        if entry['media_type'] == 'IMAGE':
            status, ctype, size = self.head(entry['image_url'])
            self.say(f'圖片 HEAD：{status}，{ctype}，{size} bytes', None if status == 200 else 'warning')
        if entry['media_type'] == 'VIDEO':
            status, ctype, size = self.head(entry['video_url'])
            self.say(f'影片 HEAD：{status}，{ctype}，{size} bytes', None if status == 200 else 'warning')
        if entry.get('self_reply'):
            self.say(f"發完會自己回覆「{entry['self_reply']['text'][:40]}」")

    # ---- modes --------------------------------------------------------------

    def check(self):
        try:
            quota_ok = self.preflight()
        except ApiError as exc:
            self.say(f'Threads 前置檢查失敗：{exc}', 'error')
            self.failed = True
            quota_ok = False
        valid = self.validate()
        queue, now = self.store.queue, self.now()
        counts = {}
        for e in queue:
            counts[e.get('status')] = counts.get(e.get('status'), 0) + 1
        self.say('佇列：' + ('，'.join(f'{k} {v}' for k, v in sorted(counts.items())) or '空的'))
        for e in queue:
            if V.entry_platform(e) != 'threads':
                continue
            if e.get('status') == 'publishing':
                self.say(f"{e['id']} 卡在 publishing：請到 @lovehibou 核對有沒有發出，再改成 published 或 failed", 'warning')
            elif e.get('status') == 'approved' and V.parse_publish_at(e.get('publish_at')) and e.get('slot') in WINDOWS:
                if now > window(e)[1]:
                    self.say(f"{e['id']} 已過時間窗還沒發：下一次 publish 會標成 skipped，需要的話請改期", 'warning')
        upcoming = sorted((e for e in queue if V.entry_platform(e) == 'threads' and e.get('status') == 'approved'
                           and V.parse_publish_at(e.get('publish_at')) and V.parse_publish_at(e['publish_at']) >= now),
                          key=lambda e: e['publish_at'])
        for e in upcoming[:4]:
            self.say(f"接下來：{e['publish_at'][:16]} {e['slot']} {e['id']}")
        if self.user_id:
            for post in self.recent_posts()[:5]:
                self.say(f"最近貼文：{(post.get('timestamp') or '')[:16]} {post.get('permalink', '')} 「{first_line(post.get('text'))[:30]}」")
        self.note_meta()
        self.check_meta()
        return 1 if (self.failed or not valid or not quota_ok) else 0

    META_SCOPES = ('pages_read_engagement', 'pages_manage_posts', 'instagram_basic', 'instagram_content_publish')

    def check_meta(self):
        """Read-only: confirm the page token reaches the HiBOU page and Instagram. Posts nothing."""
        if not self.fb_token:
            return
        client = M.Client(self.fb_token, self.ig_user_id, self.env.get('HIBOU_FB_PAGE_ID', ''),
                          api=self._meta_api, sleep=self.sleep, head=self.head)
        try:
            page_id, name = client.load_page()
        except M.PageMismatch as exc:
            self.say(f'Meta 檢查：粉專不符，預期 {exc.expected}，實際 {exc.actual}', 'warning')
            return
        except M.GraphError as exc:
            reason = 'token 無效或過期' if exc.auth else ('權限不足' if exc.permission else str(exc)[:120])
            self.say(f'Meta 檢查：讀不到粉專（{reason}）', 'warning')
            return
        self.say(f'Meta 檢查：粉專 {name}（id {page_id}）')
        try:
            info = client.token_info()
        except M.GraphError:
            info = None
        if info:
            expires = '不會過期' if not info['expires_at'] else time.strftime('%Y-%m-%d', time.gmtime(info['expires_at']))
            self.say(f"Meta 檢查：token 來自 {info['app'] or info['app_id']}，類型 {info['type']}，到期 {expires}")
            missing = [scope for scope in self.META_SCOPES if scope not in info['scopes']]
            if missing:
                self.say(f"Meta 檢查：token 缺少 {', '.join(missing)}", 'warning')
        if self.ig_user_id:
            try:
                username, _ = client.load_instagram()
            except M.GraphError as exc:
                self.say(f'Meta 檢查：讀不到 Instagram 帳號（{str(exc)[:120]}）', 'warning')
            else:
                self.say(f'Meta 檢查：Instagram @{username}')

    def publish(self, dry_run=False, entry_id=None):
        cli_dry = dry_run
        target = None
        if entry_id:
            target = self.store.entry(entry_id)
            if target is None:
                raise Abort(f'queue.json 沒有 {entry_id}')
        # Invalid copy blocks every platform. A Threads failure does not.
        if not self.validate():
            raise Abort('queue.json 驗證不通過，本次整批不發')

        run_threads = target is None or V.entry_platform(target) == 'threads'
        if run_threads:
            blocked = self._threads_block()
            if blocked:
                self.say(blocked, 'error')
                self.failed = True
            else:
                try:
                    self._send_threads(dry_run, target)
                except Abort as exc:
                    self.say(str(exc), 'error')
                    self.failed = True
                except ApiError as exc:
                    self.say(f'Threads 發文中斷：{exc}', 'error')
                    self.failed = True

        if target is None or V.entry_platform(target) != 'threads':
            try:
                self.publish_meta(cli_dry, target)
            except Abort as exc:
                self.say(str(exc), 'error')
                self.failed = True
        return 1 if self.failed else 0

    def _threads_block(self):
        """None when Threads may publish. Otherwise an error that blocks Threads only."""
        try:
            quota_ok = self.preflight()
        except Abort as exc:
            return str(exc)
        except ApiError as exc:
            return f'Threads 前置檢查失敗：{exc}'
        if not quota_ok:
            return '24 小時貼文額度快用完，Threads 這次不發'
        return None

    def _send_threads(self, dry_run, target):
        enabled = self.env.get('THREADS_PUBLISH_ENABLED', '').strip().lower() == 'true'
        if not dry_run and not enabled:
            if target and target.get('slot') == 'test' and target.get('approved_by') == 'otto':
                self.say('THREADS_PUBLISH_ENABLED 不是 true，但這是 Otto 核准的測試貼文，照常發出')
            else:
                dry_run = True
                self.say('THREADS_PUBLISH_ENABLED 不是 true（總開關關著），Threads 本次改為 dry-run', 'notice')
        if not dry_run and self.branch != 'main':
            raise Abort(f'只能從 main 發 Threads，這次是 {self.branch}')

        for e in self.store.queue:
            if e.get('status') == 'publishing':
                self.say(f"{e['id']} 卡在 publishing（之前的執行中斷）：不重試，請到 @lovehibou 核對後手動改成 published 或 failed", 'warning')

        now = self.now()
        recent = self.recent_posts()
        sent = 0
        for entry in ([target] if target else list(self.store.queue)):
            if V.entry_platform(entry) != 'threads':
                continue
            if entry.get('status') != 'approved':
                if target:
                    self.say(f"{entry['id']} 的狀態是 {entry.get('status')}，不是 approved，不處理")
                continue
            start, end = window(entry)
            if now < start:
                if target:
                    self.say(f"{entry['id']} 還沒到發文時間（{entry['publish_at']}）")
                continue

            line = first_line(entry['text'])
            match = next((p for p in recent if first_line(p.get('text')) == line), None)
            if match:
                note = 'found existing: 帳號上已有同樣第一行的貼文，不重發'
                self.say(f"{entry['id']}：{note} {match.get('permalink', '')}")
                if not dry_run:
                    self.store.update(entry['id'], {
                        'status': 'published', 'published_id': match.get('id'), 'permalink': match.get('permalink'),
                        'published_at': match.get('timestamp'), 'run_id': self.run_id, 'note': note,
                    }, self.receipt(entry, 'skip', media_id=match.get('id'), permalink=match.get('permalink'), note=note),
                        f"chore(threads): {entry['id']} already on Threads")
                continue

            if now > end:
                note = 'missed window'
                self.say(f"{entry['id']} 已過時間窗（{entry['publish_at'][11:16]} 起算），不補發，標成 skipped", 'warning')
                if not dry_run:
                    self.store.update(entry['id'], {'status': 'skipped', 'note': note, 'run_id': self.run_id},
                                      self.receipt(entry, 'skip', note=note), f"chore(threads): skip {entry['id']} (missed window)")
                continue

            if self.late_promo_blocked(entry, now):
                self.say(f"{entry['id']} 已過原本的 90 分鐘，而且距同一平台另一則不足 3 小時，這次不發", 'warning')
                continue

            if entry['slot'] != 'test':
                today = self.posts_today(recent)
                if today >= DAILY_POST_CAP:
                    self.say(f"{entry['id']} 沒發：今天（台北）已有 {today} 則頂層貼文，達到每日上限 {DAILY_POST_CAP}", 'error')
                    self.failed = True
                    continue

            if dry_run:
                self.describe(entry)
                continue

            self.store.update(entry['id'], {'status': 'publishing', 'run_id': self.run_id}, None,
                              f"chore(threads): publishing {entry['id']}")
            params = {'media_type': entry['media_type'], 'text': entry['text']}
            if entry['media_type'] == 'IMAGE':
                params['image_url'] = entry['image_url']
            elif entry['media_type'] == 'VIDEO':
                # Same two-step as IMAGE: container with a public URL, then threads_publish.
                # https://developers.facebook.com/docs/threads/posts — media_type=VIDEO, video_url.
                params['video_url'] = entry['video_url']
            if entry.get('link'):
                params['link_attachment'] = entry['link']
            if entry.get('topic_tag'):
                params['topic_tag'] = entry['topic_tag']
            try:
                container, media_id = self.create(params)
            except (ApiError, PostError, Abort) as err:
                note = f'{err}'[:300]
                self.say(f"{entry['id']} 發文失敗：{note}。請到 @lovehibou 核對是否已出現，不會自動重試", 'error')
                self.store.update(entry['id'], {'status': 'failed', 'error': note},
                                  self.receipt(entry, 'fail', note=note), f"chore(threads): {entry['id']} failed")
                self.failed = True
                # A dead token stops the rest of Threads. Other platforms still run.
                if isinstance(err, Abort):
                    break
                continue

            permalink = None
            try:
                permalink = self.call('GET', f'/{media_id}', {'fields': 'permalink'}).get('permalink')
            except (ApiError, Abort) as err:
                self.say(f"{entry['id']} 已發出，但讀不到 permalink：{err}", 'warning')
            fields = {
                'status': 'published', 'container_id': container, 'published_id': media_id, 'permalink': permalink,
                'published_at': self.now().isoformat(timespec='seconds'), 'run_id': self.run_id, 'error': None,
            }
            if entry.get('pin_after_post'):
                fields['needs_pin'] = True
            self.store.update(entry['id'], fields,
                              self.receipt(entry, 'post', container_id=container, media_id=media_id, permalink=permalink,
                                           note='needs_pin' if entry.get('pin_after_post') else None),
                              f"chore(threads): published {entry['id']}")
            self.say(f"已發出 {entry['id']}：{permalink or media_id}")
            recent.insert(0, {'id': media_id, 'text': entry['text'], 'timestamp': self.now().strftime('%Y-%m-%dT%H:%M:%S%z'),
                              'permalink': permalink})
            sent += 1

            reply = entry.get('self_reply')
            if reply:
                try:
                    reply_container, reply_id = self.create({'media_type': 'TEXT', 'text': reply['text'], 'reply_to_id': media_id})
                except (ApiError, PostError, Abort) as err:
                    note = f'{err}'[:300]
                    self.say(f"{entry['id']} 主文已發出，但自己回覆的導流連結失敗：{note}", 'warning')
                    self.store.update(entry['id'], {}, self.receipt(entry, 'fail', note='self_reply: ' + note),
                                      f"chore(threads): {entry['id']} self-reply failed")
                else:
                    self.store.update(entry['id'], {'reply_id': reply_id},
                                      self.receipt(entry, 'self_reply', container_id=reply_container, media_id=reply_id),
                                      f"chore(threads): {entry['id']} self-reply")
                    self.say(f"{entry['id']} 已自己回覆導流連結")

        if sent == 0 and not self.failed:
            self.say('這次沒有要發的貼文' if not dry_run else 'dry-run 結束，沒有發任何貼文')

    def note_meta(self):
        """One status line. The token and the Instagram id are never printed."""
        fb_on = self.env.get('FB_PUBLISH_ENABLED', '').strip().lower() == 'true'
        ig_on = self.env.get('IG_PUBLISH_ENABLED', '').strip().lower() == 'true'
        self.say(
            f"Facebook 開關{'開' if fb_on else '關'}，粉專 token {'有' if self.fb_token else '沒有'}；"
            f"Instagram 開關{'開' if ig_on else '關'}，IG id {'有' if self.ig_user_id else '沒有'}"
        )

    def _meta_mode(self, platform, cli_dry):
        """Return 'live', 'dry' or 'skip'. 'skip' leaves the queue entry untouched."""
        flag = 'FB_PUBLISH_ENABLED' if platform == 'facebook' else 'IG_PUBLISH_ENABLED'
        label = 'Facebook' if platform == 'facebook' else 'Instagram'
        enabled = self.env.get(flag, '').strip().lower() == 'true'
        if cli_dry or not enabled:
            if not cli_dry and not enabled:
                self.say(f'{flag} 不是 true，{label} 只模擬，不發文', 'notice')
            return 'dry'
        if self.branch != 'main':
            self.say(f'只能從 main 發 {label}，這次是 {self.branch}，改為模擬', 'notice')
            return 'dry'
        if not self.fb_token:
            self.say(f'HIBOU_FB_PAGE_TOKEN 沒有設定，{label} 這次略過，佇列不改', 'warning')
            return 'skip'
        if platform == 'instagram' and not self.ig_user_id:
            self.say('HIBOU_IG_USER_ID 沒有設定，Instagram 這次略過，佇列不改', 'warning')
            return 'skip'
        return 'live'

    def describe_meta(self, entry):
        platform = V.entry_platform(entry)
        self.say(f"dry-run：{entry['id']} 會在 {platform} 發「{first_line(entry['text'])[:40]}」")
        if platform == 'facebook':
            self.say(f"連結貼文：{entry.get('link')}")
        if entry.get('bio_link'):
            self.say(f"發文前請把 Instagram 簡介連結改成 {entry['bio_link']}（這則說明不會貼出去）")
        urls = []
        if platform == 'instagram':
            urls = list(entry.get('image_urls') or [])
            if entry.get('image_url'):
                urls.append(entry['image_url'])
        for url in urls:
            if not self.head:
                continue
            status, ctype, size = self.head(url)
            self.say(f'圖片 HEAD：{status}，{ctype}，{size} bytes', None if status == 200 else 'warning')

    def publish_meta(self, cli_dry, target):
        """Facebook and Instagram after Threads. A missing secret does not change Threads."""
        if target is not None and V.entry_platform(target) == 'threads':
            return
        if target is not None and target.get('status') != 'approved':
            self.say(f"{target['id']} 的狀態是 {target.get('status')}，不是 approved，不處理")
            return
        if target is not None:
            grouped = {V.entry_platform(target): [target]}
        else:
            grouped = {'facebook': [], 'instagram': []}
            for entry in list(self.store.queue):
                platform = V.entry_platform(entry)
                if platform in grouped:
                    grouped[platform].append(entry)
        modes = {}
        for platform in ('facebook', 'instagram'):
            group = grouped.get(platform) or []
            if not group:
                continue
            actionable = [entry for entry in group if entry.get('status') == 'approved']
            for entry in group:
                if entry.get('status') == 'publishing':
                    where = '粉專' if platform == 'facebook' else 'Instagram'
                    self.say(f"{entry['id']} 卡在 publishing：請到{where}核對後手動改成 published 或 failed", 'warning')
            if not actionable:
                continue
            grouped[platform] = actionable
            modes[platform] = self._meta_mode(platform, cli_dry)
        if not modes:
            return

        client = None
        if any(mode == 'live' for mode in modes.values()):
            client = M.Client(
                self.fb_token, self.ig_user_id, self.env.get('HIBOU_FB_PAGE_ID', ''),
                api=self._meta_api, sleep=self.sleep, head=self.head,
            )
            try:
                page_id, name = client.load_page()
            except M.PageMismatch as exc:
                self.say(f'粉專不符：預期 {exc.expected}，實際 {exc.actual}；Facebook 與 Instagram 這次不發，佇列不改', 'error')
                self.failed = True
                client = None
                modes = {platform: 'dry' for platform in modes}
            except M.GraphError as exc:
                if exc.auth or exc.permission:
                    self.say('Facebook token 無效或權限不足，Facebook 與 Instagram 這次略過，佇列不改', 'warning')
                    return
                self.say(f'Facebook 粉專讀取失敗：{exc}。這次不發，佇列不改', 'error')
                self.failed = True
                return
            else:
                self.say(f'Facebook 粉專：{name}（id {page_id}）')
            if client is not None and modes.get('instagram') == 'live':
                try:
                    username, _ig_id = client.load_instagram()
                except M.GraphError as exc:
                    self.say(f'Instagram 帳號讀不到（{exc}），Instagram 這次略過，佇列不改', 'warning')
                    modes['instagram'] = 'skip'
                else:
                    self.say(f'Instagram：@{username}')
                    if not client.ig_quota_ok():
                        self.say(f'Instagram 24 小時發文額度已到 {M.IG_QUOTA_STOP}，這次略過', 'warning')
                        modes['instagram'] = 'skip'

        recent = {}
        for platform, mode in modes.items():
            if mode != 'live' or client is None:
                continue
            try:
                recent[platform] = client.recent_facebook() if platform == 'facebook' else client.recent_instagram()
            except M.GraphError as exc:
                self.say(f'{platform} 讀不到近期貼文：{exc}。這次略過，佇列不改', 'warning')
                modes[platform] = 'skip'

        now = self.now()
        for platform in ('facebook', 'instagram'):
            mode = modes.get(platform)
            if not mode or mode == 'skip':
                continue
            # A push failure on one platform must not skip the other.
            try:
                for entry in grouped.get(platform) or []:
                    self._meta_one(client, entry, mode == 'dry', now, recent.get(platform) or [])
            except Abort as exc:
                self.say(str(exc), 'error')
                self.failed = True

    def _meta_one(self, client, entry, dry, now, recent):
        platform = V.entry_platform(entry)
        label = 'Facebook' if platform == 'facebook' else 'Instagram'
        if entry.get('status') != 'approved':
            if dry and entry.get('status') == 'draft':
                return
            return
        if entry.get('slot') not in WINDOWS or V.parse_publish_at(entry.get('publish_at')) is None:
            self.say(f"{entry['id']} 的時間或時段無法判斷，略過", 'warning')
            return
        start, end = window(entry)
        if now < start:
            return
        text_key = 'message' if platform == 'facebook' else 'caption'
        line = first_line(entry.get('text'))
        match = next((post for post in recent if first_line(post.get(text_key)) == line), None)
        if match:
            note = 'found existing: 帳號上已有同樣第一行的貼文，不重發'
            permalink = match.get('permalink_url') or match.get('permalink')
            self.say(f"{entry['id']}：{note} {permalink or ''}")
            if not dry:
                self.store.update(entry['id'], {
                    'status': 'published', 'published_id': match.get('id'), 'permalink': permalink,
                    'published_at': match.get('created_time') or match.get('timestamp'),
                    'run_id': self.run_id, 'note': note,
                }, self._meta_receipt(entry, 'skip', media_id=match.get('id'), permalink=permalink, note=note),
                    f"chore({platform}): {entry['id']} already posted")
            return
        if now > end:
            note = 'missed window'
            self.say(f"{entry['id']} 已過時間窗（{entry['publish_at'][11:16]} 起算），不補發，標成 skipped", 'warning')
            if not dry:
                self.store.update(entry['id'], {'status': 'skipped', 'note': note, 'run_id': self.run_id},
                                  self._meta_receipt(entry, 'skip', note=note),
                                  f"chore({platform}): skip {entry['id']} (missed window)")
            return
        if self.late_promo_blocked(entry, now):
            self.say(f"{entry['id']} 已過原本的 90 分鐘，而且距同一平台另一則不足 3 小時，這次不發", 'warning')
            return
        if dry:
            self.describe_meta(entry)
            return
        self.store.update(entry['id'], {'status': 'publishing', 'run_id': self.run_id}, None,
                          f"chore({platform}): publishing {entry['id']}")
        try:
            if platform == 'facebook':
                container, media_id, permalink = client.publish_facebook(entry)
            else:
                container, media_id, permalink = client.publish_instagram(entry)
        except (M.GraphError, M.PostError) as exc:
            note = f'{exc}'[:300]
            self.say(f"{entry['id']} 發文失敗：{note}。請到{label}核對是否已出現，不會自動重試", 'error')
            self.store.update(entry['id'], {'status': 'failed', 'error': note},
                              self._meta_receipt(entry, 'fail', note=note),
                              f"chore({platform}): {entry['id']} failed")
            self.failed = True
            return
        self.store.update(entry['id'], {
            'status': 'published', 'container_id': container, 'published_id': media_id, 'permalink': permalink,
            'published_at': self.now().isoformat(timespec='seconds'), 'run_id': self.run_id, 'error': None,
        }, self._meta_receipt(entry, 'post', container_id=container, media_id=media_id, permalink=permalink),
            f"chore({platform}): published {entry['id']}")
        self.say(f"已發出 {entry['id']}：{permalink or media_id}")
        recent.insert(0, {'id': media_id, text_key: entry['text'], 'permalink': permalink, 'permalink_url': permalink})

    def _meta_receipt(self, entry, action, **fields):
        row = self.receipt(entry, action, **fields)
        row['platform'] = V.entry_platform(entry)
        return row


def main(argv=None, **runner_args):
    parser = argparse.ArgumentParser(description='Publish approved HiBOU Threads posts.')
    parser.add_argument('mode', choices=('check', 'publish'))
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--entry-id')
    args = parser.parse_args(argv)
    if args.entry_id and not ENTRY_ID_RE.match(args.entry_id):
        print('::error::--entry-id may contain only letters, digits, . _ -')
        return 1
    runner = Runner(**runner_args)
    title = 'Threads 檢查' if args.mode == 'check' else ('Threads 發文（dry-run）' if args.dry_run else 'Threads 發文')
    try:
        return runner.check() if args.mode == 'check' else runner.publish(args.dry_run, args.entry_id)
    except Abort as e:
        runner.say(str(e), 'error')
        return 1
    finally:
        runner.write_summary(title)


if __name__ == '__main__':
    sys.exit(main())
