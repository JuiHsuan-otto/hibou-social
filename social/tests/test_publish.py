"""Tests for publish.py and validate.py against a fake Threads API.

    python3 -m unittest discover -s social/tests -v

Nothing here touches the network or git.
"""
import hashlib
import json
import struct
import sys
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import publish as P  # noqa: E402
import shortlinks as SL  # noqa: E402
import validate as V  # noqa: E402

TAIPEI = timezone(timedelta(hours=8))
USER_ID = '1234567890'
ENV = {
    'HIBOU_THREADS_TOKEN': 'fake-token-for-tests',
    'HIBOU_THREADS_USERNAME': 'lovehibou',
    'HIBOU_THREADS_USER_ID': USER_ID,
    'HIBOU_THREADS_TOKEN_ISSUED': '2026-10-20',
    'THREADS_PUBLISH_ENABLED': 'true',
}


def png_bytes(width, height):
    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body) & 0xFFFFFFFF)
    raw = b''.join(b'\x00' + b'\x00' * width * 3 for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def jpeg_bytes(width, height):
    sof = b'\xff\xc0' + struct.pack('>HBHHB', 11, 8, height, width, 1) + b'\x01\x11\x00'
    return b'\xff\xd8' + b'\xff\xe0' + struct.pack('>H', 16) + b'JFIF\x00' + b'\x00' * 9 + sof + b'\xff\xd9'


def mp4_box(kind, payload=b''):
    return struct.pack('>I', 8 + len(payload)) + kind + payload


def mp4_bytes():
    return mp4_box(b'ftyp', b'isom' + b'\x00\x00\x02\x00' + b'isommp41')


class FakeThreads:
    """Records every call; answers like the Threads API."""

    def __init__(self, username='lovehibou', user_id=USER_ID, recent=None, quota=10, fail=None, statuses=None,
                 limit_errors=None):
        self.username, self.user_id = username, user_id
        self.recent = list(recent or [])
        self.quota = quota
        self.fail = fail or {}            # path suffix -> ApiError to raise
        self.limit_errors = list(limit_errors or [])  # popped on each quota lookup; None means success
        self.statuses = statuses           # container status answers, None = FINISHED
        self.calls = []
        self.count = 0

    @property
    def posts(self):
        return [c for c in self.calls if c[0] == 'POST']

    def __call__(self, method, path, params, token):
        assert token == ENV['HIBOU_THREADS_TOKEN']
        self.calls.append((method, path, dict(params)))
        for suffix, error in self.fail.items():
            if path.endswith(suffix):
                raise error
        if path == '/me':
            return {'id': self.user_id, 'username': self.username}
        if path.endswith('/threads_publishing_limit'):
            if self.limit_errors:
                error = self.limit_errors.pop(0)
                if error is not None:
                    raise error
            return {'data': [{'quota_usage': self.quota, 'config': {'quota_total': 250},
                              'reply_quota_usage': 0, 'reply_config': {'quota_total': 1000}}]}
        if method == 'GET' and path.endswith('/threads'):
            return {'data': self.recent}
        if method == 'POST' and path.endswith('/threads'):
            self.count += 1
            return {'id': f'container{self.count}'}
        if method == 'POST' and path.endswith('/threads_publish'):
            return {'id': 'media-' + params['creation_id']}
        if path.startswith('/container'):
            if self.statuses:
                return self.statuses.pop(0)
            return {'status': 'FINISHED'}
        if path.startswith('/media-'):
            return {'permalink': 'https://www.threads.com/@lovehibou/post/' + path[1:]}
        raise AssertionError(f'unexpected call {method} {path}')


def auth_error():
    return P.ApiError('GET', '/me', 400, json.dumps({'error': {'message': 'Error validating access token: Session has expired',
                                                               'type': 'OAuthException', 'code': 190}}))


def limit_error(status, code, message='An unknown error has occurred'):
    body = json.dumps({'error': {'message': message, 'type': 'OAuthException', 'code': code}})
    return P.ApiError('GET', f'/{USER_ID}/threads_publishing_limit', status, body)


class Base(unittest.TestCase):
    now = datetime(2026, 10, 30, 21, 35, tzinfo=TAIPEI)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'social' / 'images' / '2026').mkdir(parents=True)
        self.image = jpeg_bytes(1080, 1350)
        (self.root / 'social/images/2026/1030-bedtime.jpg').write_bytes(self.image)
        self.write_queue([self.entry()])

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, **changes):
        entry = {
            'id': '2026-10-30-bedtime', 'slot': 'bedtime', 'publish_at': '2026-10-30T21:30:00+08:00',
            'status': 'approved', 'media_type': 'IMAGE',
            'text': '萬聖節前夕，推車裡突然冒出一隻兔子。\n幫這張圖配一句台詞。',
            'image_url': V.RAW_BASE + 'social/images/2026/1030-bedtime.jpg',
            'image_sha256': hashlib.sha256(self.image).hexdigest(),
            'link': None, 'topic_tag': '育兒日常', 'self_reply': None, 'pin_after_post': False,
            'source': 'schedule.json#2026-10-30', 'approved_by': 'claude (CLAUDE_AUTHORIZATION §6)',
            'approved_at': '2026-10-24T15:00:00+08:00',
        }
        entry.update(changes)
        return entry

    def write_queue(self, queue):
        self.queue_path = self.root / 'social' / 'queue.json'
        self.queue_path.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        self.queue_before = self.queue_path.read_bytes()

    def queue(self):
        return json.loads(self.queue_path.read_text(encoding='utf-8'))

    def receipts(self):
        path = self.root / 'social' / 'receipts' / '2026-10.jsonl'
        return [json.loads(l) for l in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []

    def run_publish(self, api, *args, env=None, now=None, sleep=None):
        env = dict(ENV, **(env or {}))
        return P.main(['publish', *args], root=self.root, env=env, api=api, clock=lambda: now or self.now,
                      sleep=sleep or (lambda s: None), head=lambda url: (200, 'image/jpeg', '1234'), commit=False)


class PreflightTests(Base):
    def test_wrong_account_stops_without_any_post_or_write(self):
        api = FakeThreads(username='deeptutor.tw')
        self.assertEqual(self.run_publish(api), 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)
        self.assertEqual(self.receipts(), [])

    def test_wrong_user_id_stops(self):
        api = FakeThreads(user_id='999')
        self.assertEqual(self.run_publish(api), 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)

    def test_expired_token_skips_whole_batch(self):
        api = FakeThreads(fail={'/me': auth_error()})
        self.assertEqual(self.run_publish(api), 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)

    def test_quota_nearly_used_stops(self):
        api = FakeThreads(quota=240)
        self.assertEqual(self.run_publish(api), 1)
        self.assertEqual(api.posts, [])

    def test_invalid_queue_sends_nothing(self):
        self.write_queue([self.entry(), self.entry(id='2026-10-31-bedtime', text='這條有 UPF 50+')])
        api = FakeThreads()
        self.assertEqual(self.run_publish(api), 1)
        self.assertEqual(api.posts, [])

    def test_check_mode_is_read_only(self):
        api = FakeThreads()
        code = P.main(['check'], root=self.root, env=dict(ENV), api=api, clock=lambda: self.now,
                      sleep=lambda s: None, head=None, commit=False)
        self.assertEqual(code, 0)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)


class LimitOutageTests(Base):
    """A blip on threads_publishing_limit must not abort the run."""

    def publish(self, api, **kwargs):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.run_publish(api, **kwargs)
        text = buf.getvalue()
        self.assertNotIn(ENV['HIBOU_THREADS_TOKEN'], text)
        return code, text

    def test_transient_classification(self):
        self.assertTrue(limit_error(500, 1).transient)
        self.assertTrue(limit_error(503, 1).transient)
        self.assertTrue(limit_error(400, 1).transient)
        self.assertTrue(limit_error(400, 2, 'Service temporarily unavailable').transient)
        self.assertTrue(P.ApiError('GET', f'/{USER_ID}/threads_publishing_limit', 0, 'timed out').transient)
        expired = auth_error()
        self.assertTrue(expired.auth)
        self.assertFalse(expired.transient)
        hard = limit_error(400, 100, 'Invalid parameter')
        self.assertFalse(hard.auth)
        self.assertFalse(hard.transient)

    def test_http_500_code_1_retries_then_publishes(self):
        sleeps = []
        api = FakeThreads(fail={'/threads_publishing_limit': limit_error(500, 1)})
        code, text = self.publish(api, sleep=lambda seconds: sleeps.append(seconds))
        self.assertEqual(code, 0)
        limits = [call for call in api.calls if call[1].endswith('/threads_publishing_limit')]
        self.assertEqual(len(limits), P.LIMIT_ATTEMPTS)
        self.assertEqual(sleeps[:len(P.LIMIT_BACKOFF_SECONDS)], list(P.LIMIT_BACKOFF_SECONDS))
        self.assertEqual(sleeps[len(P.LIMIT_BACKOFF_SECONDS):], [P.POLL_EVERY])
        self.assertIn('改靠每日上限繼續', text)
        self.assertEqual(self.queue()[0]['status'], 'published')
        self.assertEqual(len(api.posts), 2)

    def test_oauth_code_2_does_not_abort(self):
        api = FakeThreads(fail={'/threads_publishing_limit': limit_error(400, 2, 'Service temporarily unavailable')})
        code, text = self.publish(api)
        self.assertEqual(code, 0)
        self.assertEqual(self.queue()[0]['status'], 'published')
        self.assertIn('改靠每日上限繼續', text)

    def test_timeout_does_not_abort(self):
        api = FakeThreads(fail={'/threads_publishing_limit': P.ApiError(
            'GET', f'/{USER_ID}/threads_publishing_limit', 0, 'timed out')})
        code, text = self.publish(api)
        self.assertEqual(code, 0)
        self.assertEqual(self.queue()[0]['status'], 'published')
        self.assertIn('改靠每日上限繼續', text)

    def test_retry_then_success_still_reads_the_quota(self):
        sleeps = []
        api = FakeThreads(limit_errors=[limit_error(500, 1), limit_error(500, 1)])
        code, text = self.publish(api, sleep=lambda seconds: sleeps.append(seconds))
        self.assertEqual(code, 0)
        self.assertEqual(sleeps[:len(P.LIMIT_BACKOFF_SECONDS)], list(P.LIMIT_BACKOFF_SECONDS))
        self.assertEqual(sleeps[len(P.LIMIT_BACKOFF_SECONDS):], [P.POLL_EVERY])
        self.assertIn('24 小時額度：貼文 10/250', text)
        self.assertNotIn('改靠每日上限繼續', text)
        self.assertEqual(self.queue()[0]['status'], 'published')

    def test_auth_on_the_limit_endpoint_is_not_retried(self):
        sleeps = []
        api = FakeThreads(fail={'/threads_publishing_limit': auth_error()})
        code, text = self.publish(api, sleep=lambda seconds: sleeps.append(seconds))
        self.assertEqual(code, 1)
        self.assertEqual(sleeps, [])
        limits = [call for call in api.calls if call[1].endswith('/threads_publishing_limit')]
        self.assertEqual(len(limits), 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'approved')
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)
        self.assertIn('Threads 這次不發', text)

    def test_non_transient_limit_error_stops_threads(self):
        api = FakeThreads(fail={'/threads_publishing_limit': limit_error(400, 100, 'Invalid parameter')})
        code, text = self.publish(api)
        self.assertEqual(code, 1)
        limits = [call for call in api.calls if call[1].endswith('/threads_publishing_limit')]
        self.assertEqual(len(limits), 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'approved')
        self.assertNotIn('改靠每日上限繼續', text)

    def test_daily_cap_still_applies_when_the_limit_endpoint_is_down(self):
        recent = [{'id': str(i), 'text': f'早安貼文 {i}', 'timestamp': f'2026-10-30T{i:02d}:00:00+0000', 'permalink': ''}
                  for i in range(15)]
        api = FakeThreads(recent=recent, fail={'/threads_publishing_limit': limit_error(500, 1)})
        code, text = self.publish(api)
        self.assertEqual(code, 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'approved')
        self.assertIn(f'每日上限 {P.DAILY_POST_CAP}', text)

    def test_real_quota_exhaustion_still_stops_threads(self):
        api = FakeThreads(quota=P.QUOTA_STOP)
        code, text = self.publish(api)
        self.assertEqual(code, 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'approved')
        self.assertIn('Threads 這次不發', text)

    def test_check_survives_a_limit_500(self):
        import io
        from contextlib import redirect_stdout
        api = FakeThreads(fail={'/threads_publishing_limit': limit_error(500, 1)})
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = P.main(['check'], root=self.root, env=dict(ENV), api=api, clock=lambda: self.now,
                          sleep=lambda _seconds: None, head=None, commit=False)
        text = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn('改靠每日上限繼續', text)
        self.assertNotIn(ENV['HIBOU_THREADS_TOKEN'], text)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)


class PublishTests(Base):
    def test_go_link_is_attached_without_expanding_it(self):
        dest = ('https://www.ihibou.com/articles/parenting-bib-guide'
                '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_parenting_bib_guide')
        SL.save_map({'th1030': dest}, SL.map_path(self.root))
        go = 'https://www.ihibou.com/go/th1030'
        self.write_queue([self.entry(media_type='TEXT', image_url=None, image_sha256=None, link=go,
                                     text='圍兜怎麼挑？\n' + go)])
        api = FakeThreads()
        self.assertEqual(self.run_publish(api), 0)
        create = api.posts[0][2]
        self.assertEqual(create['link_attachment'], go)
        self.assertNotIn('utm_', create['link_attachment'])
        self.assertEqual(create['text'], '圍兜怎麼挑？\n' + go)

    def test_publishes_due_entry_and_records_it(self):
        api = FakeThreads()
        self.assertEqual(self.run_publish(api), 0)
        create, publish = api.posts
        self.assertEqual(create[2]['media_type'], 'IMAGE')
        self.assertEqual(create[2]['topic_tag'], '育兒日常')
        self.assertEqual(publish[2], {'creation_id': 'container1'})
        entry = self.queue()[0]
        self.assertEqual(entry['status'], 'published')
        self.assertEqual(entry['published_id'], 'media-container1')
        self.assertTrue(entry['permalink'].endswith('media-container1'))
        self.assertEqual([r['action'] for r in self.receipts()], ['post'])

    def test_waits_for_container_before_publishing(self):
        api = FakeThreads(statuses=[{'status': 'IN_PROGRESS'}, {'status': 'FINISHED'}])
        self.assertEqual(self.run_publish(api), 0)
        polls = [c for c in api.calls if c[1] == '/container1']
        self.assertEqual(len(polls), 2)

    def test_container_error_marks_failed_without_publish(self):
        api = FakeThreads(statuses=[{'status': 'ERROR', 'error_message': 'bad image'}])
        self.assertEqual(self.run_publish(api), 1)
        self.assertEqual([c[1] for c in api.posts], [f'/{USER_ID}/threads'])
        self.assertEqual(self.queue()[0]['status'], 'failed')
        self.assertEqual(self.receipts()[0]['action'], 'fail')

    def test_stuck_publishing_is_never_retried(self):
        self.write_queue([self.entry(status='publishing')])
        api = FakeThreads()
        self.assertEqual(self.run_publish(api), 0)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'publishing')

    def test_existing_post_with_same_first_line_is_not_sent_again(self):
        recent = [{'id': '777', 'text': '萬聖節前夕，推車裡突然冒出一隻兔子。\n（Chrome 發的）',
                   'timestamp': '2026-10-30T13:31:00+0000', 'permalink': 'https://www.threads.com/@lovehibou/post/x'}]
        api = FakeThreads(recent=recent)
        self.assertEqual(self.run_publish(api), 0)
        self.assertEqual(api.posts, [])
        entry = self.queue()[0]
        self.assertEqual(entry['status'], 'published')
        self.assertEqual(entry['published_id'], '777')
        self.assertEqual(self.receipts()[0]['action'], 'skip')

    def test_second_run_of_same_entry_is_blocked(self):
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, '--entry-id', '2026-10-30-bedtime'), 0)
        posts_after_first = len(api.posts)
        self.assertEqual(self.run_publish(api, '--entry-id', '2026-10-30-bedtime'), 0)
        self.assertEqual(len(api.posts), posts_after_first)

    def test_outside_window_is_skipped_not_sent(self):
        api = FakeThreads()
        late = datetime(2026, 10, 30, 23, 40, tzinfo=TAIPEI)
        self.assertEqual(self.run_publish(api, now=late), 0)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'skipped')
        self.assertEqual(self.receipts()[0]['note'], 'missed window')

    def test_trend_window_is_90_minutes(self):
        entry = self.entry(id='2026-10-30-noon', slot='noon', publish_at='2026-10-30T12:30:00+08:00')
        self.write_queue([entry])
        api = FakeThreads()
        self.run_publish(api, now=datetime(2026, 10, 30, 14, 1, tzinfo=TAIPEI))
        self.assertEqual(self.queue()[0]['status'], 'skipped')

    def article(self, **changes):
        dest = ('https://www.ihibou.com/articles/baby-winter-sleep-warmth'
                '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_baby_winter_sleep_warmth')
        SL.save_map({'th1030': dest}, SL.map_path(self.root))
        go = 'https://www.ihibou.com/go/th1030'
        entry = self.entry(
            id='2026-10-30-threads-warmth', slot='evening', publish_at='2026-10-30T18:05:00+08:00',
            media_type='TEXT', image_url=None, image_sha256=None,
            text='冷氣團來了，先摸後頸再決定要不要加一件。\n' + go,
            link=go,
            source='article:/articles/baby-winter-sleep-warmth',
        )
        entry.update(changes)
        return entry

    def test_article_promo_window_is_three_hours_and_stops_at_2230(self):
        promo = {'slot': 'evening', 'publish_at': '2026-11-28T18:05:00+08:00',
                 'source': 'article:/articles/baby-winter-sleep-warmth'}
        self.assertEqual(P.window(promo)[1], datetime(2026, 11, 28, 21, 5, tzinfo=TAIPEI))
        later = {'slot': 'evening', 'publish_at': '2026-11-28T20:00:00+08:00', 'source': 'article:/articles/x'}
        self.assertEqual(P.window(later)[1], datetime(2026, 11, 28, 22, 30, tzinfo=TAIPEI))
        plain = {'slot': 'evening', 'publish_at': '2026-11-28T20:00:00+08:00', 'source': 'threads_drafts'}
        self.assertEqual(P.window(plain)[1], datetime(2026, 11, 28, 21, 30, tzinfo=TAIPEI))
        morning = {'slot': 'morning', 'publish_at': '2026-11-30T07:05:00+08:00', 'source': 'article:/articles/x'}
        self.assertEqual(P.window(morning)[1], datetime(2026, 11, 30, 10, 5, tzinfo=TAIPEI))

    def test_article_promo_still_publishes_inside_the_late_window(self):
        self.write_queue([self.article()])
        api = FakeThreads()
        when = datetime(2026, 10, 30, 20, 40, tzinfo=TAIPEI)
        self.assertEqual(self.run_publish(api, now=when), 0)
        self.assertEqual(self.queue()[0]['status'], 'published')
        self.assertEqual(len(api.posts), 2)

    def test_article_promo_after_2230_cap_is_skipped(self):
        self.write_queue([self.article(
            id='2026-10-30-threads-late', publish_at='2026-10-30T20:00:00+08:00',
            source='article:/articles/baby-winter-sleep-warmth',
        )])
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, now=datetime(2026, 10, 30, 22, 31, tzinfo=TAIPEI)), 0)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'skipped')

    def test_late_article_promo_waits_when_another_post_is_within_three_hours(self):
        other = self.entry(
            id='2026-10-30-evening-other', slot='evening', publish_at='2026-10-30T20:00:00+08:00',
            media_type='TEXT', image_url=None, image_sha256=None, link=None,
            text='風大的日子，外套先披在大人身上。', source='threads_drafts_test',
        )
        self.write_queue([self.article(), other])
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, now=datetime(2026, 10, 30, 20, 40, tzinfo=TAIPEI)), 0)
        saved = {entry['id']: entry for entry in self.queue()}
        self.assertEqual(saved['2026-10-30-threads-warmth']['status'], 'approved')
        self.assertEqual(saved['2026-10-30-evening-other']['status'], 'published')
        self.assertEqual(len(api.posts), 2)

    def test_plain_evening_post_stays_on_the_90_minute_window(self):
        entry = self.entry(
            id='2026-10-30-evening', slot='evening', publish_at='2026-10-30T20:00:00+08:00',
            media_type='TEXT', image_url=None, image_sha256=None, link=None,
            text='風大的日子，外套先披在大人身上。', source='threads_drafts_test',
        )
        self.write_queue([entry])
        api = FakeThreads()
        self.run_publish(api, now=datetime(2026, 10, 30, 21, 40, tzinfo=TAIPEI))
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'skipped')

    def test_not_yet_due_is_left_alone(self):
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, now=datetime(2026, 10, 30, 21, 0, tzinfo=TAIPEI)), 0)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)

    def cap_recent(self, count):
        return [{'id': str(i), 'text': f'早安貼文 {i}', 'timestamp': f'2026-10-30T{i:02d}:00:00+0000', 'permalink': ''}
                for i in range(count)]

    def test_daily_cap_of_fifteen_top_level_posts(self):
        api = FakeThreads(recent=self.cap_recent(15))
        self.assertEqual(self.run_publish(api), 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue()[0]['status'], 'approved')

    def test_fourteen_top_level_posts_still_allow_one_more(self):
        api = FakeThreads(recent=self.cap_recent(14))
        self.assertEqual(self.run_publish(api), 0)
        self.assertEqual(self.queue()[0]['status'], 'published')

    def test_test_posts_do_not_count_toward_cap(self):
        recent = self.cap_recent(15)
        self.write_queue([self.entry(id='t1', slot='test', approved_by='otto')])
        api = FakeThreads(recent=recent)
        self.assertEqual(self.run_publish(api, '--entry-id', 't1'), 0)
        self.assertEqual(len(api.posts), 2)

    def test_self_reply_goes_under_the_new_post(self):
        dest = ('https://www.ihibou.com/articles/parenting-bib-guide'
                '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_parenting_bib_guide')
        SL.save_map({'th1030': dest}, SL.map_path(self.root))
        self.write_queue([self.entry(self_reply={'text': '延伸看：https://www.ihibou.com/go/th1030'})])
        api = FakeThreads()
        self.assertEqual(self.run_publish(api), 0)
        reply_create = api.posts[2]
        self.assertEqual(reply_create[2]['reply_to_id'], 'media-container1')
        self.assertEqual(reply_create[2]['media_type'], 'TEXT')
        self.assertEqual(self.queue()[0]['reply_id'], 'media-container2')
        self.assertEqual([r['action'] for r in self.receipts()], ['post', 'self_reply'])

    def test_failed_self_reply_keeps_main_post_published(self):
        dest = ('https://www.ihibou.com/articles/parenting-bib-guide'
                '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_parenting_bib_guide')
        SL.save_map({'th1030': dest}, SL.map_path(self.root))
        self.write_queue([self.entry(self_reply={'text': '延伸看：https://www.ihibou.com/go/th1030'})])
        api = FakeThreads(statuses=[{'status': 'FINISHED'}, {'status': 'ERROR', 'error_message': 'x'}])
        self.assertEqual(self.run_publish(api), 0)
        self.assertEqual(self.queue()[0]['status'], 'published')
        self.assertEqual([r['action'] for r in self.receipts()], ['post', 'fail'])

    def test_pin_request_is_noted(self):
        self.write_queue([self.entry(pin_after_post=True)])
        self.run_publish(FakeThreads())
        self.assertTrue(self.queue()[0]['needs_pin'])

    def test_publishes_video_container_then_self_reply(self):
        url = V.VIDEO_PREFIX + '2026/owl_shorts/ep03_s1.mp4'
        SL.save_map({'th1106': 'https://www.ihibou.com/guides/baby-gift-budget-timing'
                               '?utm_source=threads&utm_medium=organic_social&utm_campaign=owl_shorts_202611'},
                    SL.map_path(self.root))
        reply = '延伸看：https://www.ihibou.com/go/th1106'
        self.write_queue([self.entry(
            id='2026-11-06-evening-owl-ep03-s1', slot='evening',
            publish_at='2026-11-06T20:00:00+08:00', media_type='VIDEO',
            text='風一吹，小被子又想溜走。', image_url=None, image_sha256=None, video_url=url,
            self_reply={'text': reply}, topic_tag='小鷹短影音導流',
            approved_by='otto', approved_at='2026-11-05T18:00:00+08:00',
        )])
        sleeps = []
        api = FakeThreads()
        when = datetime(2026, 11, 6, 20, 10, tzinfo=TAIPEI)
        code = P.main(['publish'], root=self.root, env=dict(ENV), api=api, clock=lambda: when,
                      sleep=lambda s: sleeps.append(s), head=lambda u: (200, 'video/mp4', '10'), commit=False)
        self.assertEqual(code, 0)
        create, publish, reply_create, reply_publish = api.posts
        self.assertEqual(create[2]['media_type'], 'VIDEO')
        self.assertEqual(create[2]['video_url'], url)
        self.assertNotIn('image_url', create[2])
        self.assertEqual(publish[2], {'creation_id': 'container1'})
        self.assertEqual(reply_create[2]['media_type'], 'TEXT')
        self.assertEqual(reply_create[2]['reply_to_id'], 'media-container1')
        self.assertEqual(reply_create[2]['text'], reply)
        self.assertEqual(reply_publish[2], {'creation_id': 'container2'})
        self.assertEqual(sleeps, [P.VIDEO_POLL_EVERY, P.POLL_EVERY])
        entry = self.queue()[0]
        self.assertEqual(entry['status'], 'published')
        self.assertEqual(entry['reply_id'], 'media-container2')

    def test_dry_run_heads_the_video_url(self):
        url = V.VIDEO_PREFIX + '2026/owl_shorts/ep03_s1.mp4'
        self.write_queue([self.entry(
            id='2026-11-06-evening-owl-ep03-s1', slot='evening',
            publish_at='2026-11-06T20:00:00+08:00', media_type='VIDEO',
            text='風一吹，小被子又想溜走。', image_url=None, image_sha256=None, video_url=url,
            approved_by='otto',
        )])
        seen = []
        api = FakeThreads()
        when = datetime(2026, 11, 6, 20, 10, tzinfo=TAIPEI)
        code = P.main(['publish', '--dry-run'], root=self.root, env=dict(ENV), api=api, clock=lambda: when,
                      sleep=lambda s: None, head=lambda u: seen.append(u) or (200, 'video/mp4', '10'), commit=False)
        self.assertEqual(code, 0)
        self.assertEqual(api.posts, [])
        self.assertEqual(seen, [url])
        self.assertEqual(self.queue()[0]['status'], 'approved')


class SafetyTests(Base):
    def test_dry_run_sends_and_writes_nothing(self):
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, '--dry-run'), 0)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)
        self.assertFalse((self.root / 'social' / 'receipts').exists())

    def test_kill_switch_forces_dry_run(self):
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, env={'THREADS_PUBLISH_ENABLED': 'false'}), 0)
        self.assertEqual(api.posts, [])
        self.assertEqual(self.queue_path.read_bytes(), self.queue_before)

    def test_kill_switch_lets_otto_approved_test_through(self):
        self.write_queue([self.entry(id='t1', slot='test', approved_by='otto')])
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, '--entry-id', 't1', env={'THREADS_PUBLISH_ENABLED': 'false'}), 0)
        self.assertEqual(len(api.posts), 2)

    def test_kill_switch_blocks_test_without_entry_id(self):
        self.write_queue([self.entry(id='t1', slot='test', approved_by='otto')])
        api = FakeThreads()
        self.run_publish(api, env={'THREADS_PUBLISH_ENABLED': 'false'})
        self.assertEqual(api.posts, [])

    def test_publishing_only_from_main(self):
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, env={'GITHUB_REF_NAME': 'claude/threads-api-20261024'}), 1)
        self.assertEqual(api.posts, [])

    def test_token_never_appears_in_errors(self):
        error = P.ApiError('POST', f'/{USER_ID}/threads', 500, '{"error":{"message":"boom"}}')
        self.assertNotIn(ENV['HIBOU_THREADS_TOKEN'], str(error))

    def test_unknown_entry_id_aborts(self):
        api = FakeThreads()
        self.assertEqual(self.run_publish(api, '--entry-id', 'nope'), 1)
        self.assertEqual(api.posts, [])

    def test_bad_entry_id_characters_rejected(self):
        self.assertEqual(self.run_publish(FakeThreads(), '--entry-id', 'x; rm -rf'), 1)


class ValidateTests(Base):
    def problems(self, **changes):
        return V.validate_entry(self.entry(**changes), self.root)

    def test_good_entry(self):
        self.assertEqual(self.problems(), [])

    def test_required_fields(self):
        self.assertTrue(any('missing text' in p or 'text is empty' in p for p in self.problems(text='')))

    def test_publish_at_needs_taipei_offset(self):
        self.assertTrue(self.problems(publish_at='2026-10-30T13:30:00Z'))

    def test_duplicate_ids(self):
        problems = V.validate_queue([self.entry(), self.entry()], self.root)
        self.assertIn(('2026-10-30-bedtime', 'duplicate id'), problems)

    def test_length_limit(self):
        self.assertTrue(self.problems(text='哈' * 501))
        self.assertEqual(self.problems(text='哈' * 500), [])

    def test_no_emoji(self):
        self.assertTrue(any('emoji' in p for p in self.problems(text='好可愛😂')))

    def test_banned_words_case_insensitive(self):
        for text in ('防曬 upf 50', '抗菌布料', '日本製', '保證好用', '這張是 AI 製作'):
            self.assertTrue(self.problems(text=text), text)

    def test_ordinary_words_are_not_banned(self):
        self.assertEqual(self.problems(text='有機會的話，留言告訴小鷹'), [])

    def test_links_only_to_ihibou(self):
        self.assertTrue(self.problems(text='看這裡 https://shopee.tw/x'))
        plain = self.problems(text='看這裡 https://www.ihibou.com/products/hibou-custom#name-tag')
        self.assertTrue(any('plain ihibou.com link' in p for p in plain), plain)
        dest = ('https://www.ihibou.com/products/hibou-custom'
                '?utm_source=threads&utm_medium=organic_social&utm_campaign=threads_winter_20261221')
        SL.save_map({'th1030': dest}, SL.map_path(self.root))
        self.assertEqual(self.problems(text='看這裡 https://www.ihibou.com/go/th1030'), [])

    def test_at_most_five_links(self):
        links = ' '.join(f'https://www.ihibou.com/p{i}' for i in range(6))
        self.assertTrue(any('distinct links' in p for p in self.problems(text=links)))

    def test_image_rules(self):
        self.assertTrue(self.problems(image_url='https://example.com/a.jpg'))
        self.assertTrue(any('sha256' in p for p in self.problems(image_sha256='0' * 64)))
        self.assertTrue(any('missing' in p for p in self.problems(image_url=V.IMAGE_PREFIX + '2026/none.jpg')))
        narrow = png_bytes(300, 400)
        (self.root / 'social/images/2026/narrow.png').write_bytes(narrow)
        problems = self.problems(image_url=V.IMAGE_PREFIX + '2026/narrow.png', image_sha256=hashlib.sha256(narrow).hexdigest())
        self.assertTrue(any('width 300px' in p for p in problems))

    def test_image_size_detection(self):
        self.assertEqual(V.image_info(png_bytes(320, 200)), ('PNG', 320, 200))
        self.assertEqual(V.image_info(jpeg_bytes(1080, 1350)), ('JPEG', 1080, 1350))
        self.assertIsNone(V.image_info(b'GIF89a....'))

    def test_topic_tag_rules(self):
        self.assertTrue(self.problems(topic_tag='a.b'))
        self.assertTrue(self.problems(topic_tag='a&b'))
        self.assertTrue(self.problems(topic_tag='字' * 51))
        self.assertEqual(self.problems(topic_tag='帶娃出門崩潰日記'), [])

    def test_link_attachment_only_for_text(self):
        self.assertTrue(any('only be used with media_type TEXT' in p for p in self.problems(link='https://www.ihibou.com/')))
        self.assertEqual(self.problems(media_type='TEXT', image_url=None, image_sha256=None, link='https://www.ihibou.com/'), [])

    def test_go_link_must_point_at_an_article_in_the_map(self):
        fields = dict(media_type='TEXT', image_url=None, image_sha256=None)
        missing = self.problems(**fields, link='https://www.ihibou.com/go/th1030')
        self.assertTrue(any('shortlinks.json' in p for p in missing), missing)
        product = ('https://www.ihibou.com/products/hibou-custom'
                   '?utm_source=threads&utm_medium=organic_social&utm_campaign=threads_winter_20261221')
        SL.save_map({'th1030': product}, SL.map_path(self.root))
        refused = self.problems(**fields, link='https://www.ihibou.com/go/th1030')
        self.assertTrue(any('/articles/' in p for p in refused), refused)
        article = ('https://www.ihibou.com/articles/parenting-bib-guide'
                   '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_parenting_bib_guide')
        SL.save_map({'th1030': article}, SL.map_path(self.root))
        self.assertEqual(self.problems(**fields, link='https://www.ihibou.com/go/th1030'), [])

    def test_self_reply_link_must_be_on_playbook_list(self):
        self.assertTrue(self.problems(self_reply={'text': '延伸看：https://www.ihibou.com/checkout.html'}))
        plain = self.problems(self_reply={'text': '延伸看：https://www.ihibou.com/parenting-notes?utm_source=threads'})
        self.assertTrue(any('plain ihibou.com link' in p for p in plain), plain)
        dest = ('https://www.ihibou.com/parenting-notes'
                '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_parenting_notes')
        SL.save_map({'th1030': dest}, SL.map_path(self.root))
        self.assertEqual(self.problems(self_reply={'text': '延伸看：https://www.ihibou.com/go/th1030'}), [])

    def test_test_posts_need_otto(self):
        self.assertTrue(self.problems(slot='test'))
        self.assertEqual(self.problems(slot='test', approved_by='otto'), [])

    def test_finished_entries_only_get_structural_checks(self):
        self.assertEqual(self.problems(status='posted_by_chrome', text='舊貼文 😂', image_url=None), [])

    def test_video_url_rules(self):
        good_url = V.VIDEO_PREFIX + '2026/owl_shorts/ep01_s1.mp4'
        fields = dict(media_type='VIDEO', image_url=None, image_sha256=None, link=None)
        self.assertEqual(self.problems(**fields, video_url=good_url), [])
        self.assertTrue(self.problems(**fields, video_url='https://example.com/a.mp4'))
        self.assertTrue(any('mp4' in p for p in self.problems(**fields, video_url=V.VIDEO_PREFIX + '2026/clip.mov')))
        self.assertTrue(any('query' in p for p in self.problems(**fields, video_url=good_url + '?dl=1')))
        self.assertTrue(self.problems(media_type='TEXT', image_url=None, image_sha256=None, video_url=good_url))

    def test_video_file_checks_when_present(self):
        folder = self.root / 'social/videos/2026/owl_shorts'
        folder.mkdir(parents=True)
        fields = dict(media_type='VIDEO', image_url=None, image_sha256=None, link=None)
        (folder / 'bad.mp4').write_bytes(b'not-an-mp4!!')
        bad = self.problems(**fields, video_url=V.VIDEO_PREFIX + '2026/owl_shorts/bad.mp4')
        self.assertTrue(any('MP4' in p for p in bad))
        (folder / 'ok.mp4').write_bytes(mp4_bytes())
        self.assertEqual(self.problems(**fields, video_url=V.VIDEO_PREFIX + '2026/owl_shorts/ok.mp4'), [])
        slow = (mp4_box(b'ftyp', b'isom' + b'\x00\x00\x02\x00')
                + mp4_box(b'mdat', b'\x00' * 4) + mp4_box(b'moov', b''))
        (folder / 'slow.mp4').write_bytes(slow)
        self.assertTrue(any('moov' in p for p in self.problems(
            **fields, video_url=V.VIDEO_PREFIX + '2026/owl_shorts/slow.mp4')))
        old = V.VIDEO_MAX_BYTES
        V.VIDEO_MAX_BYTES = 8
        try:
            sized = self.problems(**fields, video_url=V.VIDEO_PREFIX + '2026/owl_shorts/ok.mp4')
        finally:
            V.VIDEO_MAX_BYTES = old
        self.assertTrue(any('1 GB' in p for p in sized))

    def test_new_self_reply_paths_allow_utm(self):
        utm = '?utm_source=threads&utm_medium=organic_social&utm_campaign=owl_shorts_202611'
        paths = ('/guides/baby-gift-budget-timing', '/guides/stroller-winter-warmth', '/products/hibou-giftbox',
                 '/articles/baby-carrier-winter-layers', '/articles/second-baby-mi-yue-gift',
                 '/articles/baby-bedtime-routine', '/articles/baby-photos-at-home',
                 '/articles/mi-yue-greeting-card-messages',
                 '/articles/newborn-swaddle-guide',
                 '/articles/baby-sleep-sack-guide')
        links = {f'th110{i}': 'https://www.ihibou.com' + path + utm for i, path in enumerate(paths)}
        SL.save_map(links, SL.map_path(self.root))
        for code, url in links.items():
            text = '延伸看：https://www.ihibou.com/go/' + code
            self.assertEqual(self.problems(self_reply={'text': text}), [], url)
            # The same link written out in full is a plain ihibou.com URL (Otto 2026-12-12).
            self.assertTrue(any('plain ihibou.com link' in p for p in self.problems(self_reply={'text': '延伸看：' + url})), url)

    def test_short_link_code_must_be_in_the_map(self):
        problems = self.problems(text='延伸看：https://www.ihibou.com/go/th0101')
        self.assertTrue(any('not in social/shortlinks.json' in p for p in problems), problems)

    def test_short_link_to_a_path_off_the_playbook_list_is_refused(self):
        SL.save_map({'th1107': 'https://www.ihibou.com/products/hibou-bib'
                               '?utm_source=threads&utm_medium=organic_social&utm_campaign=x'}, SL.map_path(self.root))
        problems = self.problems(self_reply={'text': '延伸看：https://www.ihibou.com/go/th1107'})
        self.assertTrue(any('TREND_PLAYBOOK' in p for p in problems), problems)


if __name__ == '__main__':
    unittest.main()
