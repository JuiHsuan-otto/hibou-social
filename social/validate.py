"""Validate social/queue.json before anything is sent.

    python3 social/validate.py social/queue.json

CI runs this on every pull request and publish.py runs it before every send.
If a single draft or approved entry breaks a rule, the whole run sends nothing.
Only the standard library is used, so it runs on the Mac (Python 3.9) and on
the GitHub runner (Python 3.12) alike.
"""
from __future__ import annotations

import hashlib
import json
import re
import struct
import sys
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shortlinks as SL  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_BASE = 'https://raw.githubusercontent.com/JuiHsuan-otto/hibou-social/main/'
IMAGE_PREFIX = RAW_BASE + 'social/images/'
VIDEO_PREFIX = RAW_BASE + 'social/videos/'
SITE_HOST = 'www.ihibou.com'

SLOTS = ('morning', 'noon', 'evening', 'bedtime', 'test')
STATUSES = ('draft', 'approved', 'publishing', 'published', 'failed', 'skipped', 'posted_by_chrome')
MEDIA_TYPES = ('TEXT', 'IMAGE', 'VIDEO')
PLATFORMS = ('threads', 'facebook', 'instagram')
# Facebook link posts and Instagram captions. Threads text stays on TEXT_LIMIT.
META_FB_LIMIT = 500
META_IG_LIMIT = 2200
GIFT_DATE_LINE = '有送禮日的話，先用 LINE 問我們'
# A date promise has to be this sentence. Mentioning 禮物 on its own is fine.
GIFT_DATE_CUES = ('送禮日', '趕得及', '來得及', '預產期', '指定日期', '指定日', '趕不趕')
ARTICLE_PATH_RE = re.compile(r'^/(articles|journals)/[A-Za-z0-9][A-Za-z0-9_-]*$')
IG_LINK_HINTS = ('連結放在簡介',)
# Extra blocks for Facebook and Instagram copy. Threads keeps the BANNED list only.
# AI / how-it-was-made, medical claims, stock, lead time, Japan marketing lines, service tone.
META_BANNED = (
    'ChatGPT', 'Gemini', 'Claude', '人工智慧', '語言模型', '自動生成', 'AI生成', 'AI 生成', '生成式',
    '代工', '治療', '療效', '治癒', '預防疾病', '不會過敏', '抗過敏', '無毒', '醫療效果', '藥效',
    '醫師推薦', '臨床證實', '診斷', '處方', '保證有效',
    '現貨', '缺貨', '補貨', '庫存', '預購', '交期', '出貨', '到貨', '備貨', '製作天數', '只剩',
    '感謝您的分享', '非常理解您的感受', '非常理解你的感受', '希望對您有幫助', '希望對你有幫助',
    '每個寶寶都是獨一無二的', '有任何問題歡迎', '很高興為您', '祝您', '親愛的', '不便之處', '敬請',
    '日本製', '日本設計', '日本熱銷',
    '宝宝', '妈妈', '这个', '没有',
)
META_PRICE_RE = re.compile(
    r'(?:nt\$|ntd|twd|台幣|美金|售價|定價|特價|價錢|價格)|(?:[$¥￥]\s*\d)|(?:\d[\d,]*\s*(?:元|塊))',
    re.I,
)
META_LIST_RE = re.compile(r'^(?:\d+[\.、\)]|[一二三四五六七八九十]+[、.]|[-*•・])\s*\S')
META_HASHTAG_RE = re.compile(r'[#＃]')
# Entries still waiting to go out get the full content check; finished ones only the structural one.
CONTENT_CHECKED = ('draft', 'approved')
REQUIRED = ('id', 'slot', 'publish_at', 'status', 'media_type', 'text')

TEXT_LIMIT = 500
LINK_LIMIT = 5
IMAGE_MAX_BYTES = 8 * 1024 * 1024
IMAGE_MIN_WIDTH, IMAGE_MAX_WIDTH = 320, 1440
IMAGE_MAX_RATIO = 10
# Threads video limits (developers.facebook.com/docs/threads/overview, "Video Specifications"):
# MP4 or MOV, moov atom at the front, no edit lists; H.264 or HEVC; AAC, 1–2 channels, ≤48 kHz;
# 23–60 FPS; width ≤1920; aspect ratio 0.01:1–10:1 (9:16 recommended); video bitrate ≤100 Mbps;
# audio bitrate 128 kbps; duration >0 and ≤300 s; file size ≤1 GB.
# Local checks cover the URL, the .mp4 suffix, size, the ftyp box, and mdat-before-moov.
# Codec, frame rate, and duration are not parsed here, and videos have no checksum field.
VIDEO_MAX_BYTES = 1024 * 1024 * 1024

# Wording that must never go out. Sources:
# - handoff spec hibou-threads-api-spec-20261024.md §6 rule 4
# - _review/threads-plan-20261013/TREND_PLAYBOOK.md 「寫法」（UPF、抗菌、防蟎、低敏、可當雨衣、睡眠用；商品名不寫日本）
# - AGENTS.md 動畫公開文案規則（不寫 AI 製作／參考原作／非親繪／非實景）
# - GOTS/OCS 有機棉證書 2020 已失效，對外不寫「有機棉」（只擋這個詞，「有機會」不受影響）
BANNED = (
    'UPF', '抗菌', '防蟎', '低敏', '可當雨衣', '睡眠用', '日本', '保證', '有機棉',
    'AI 製作', 'AI製作', '以 AI', '以AI', '參考原作', '參考 HiBOU 原作', '非親繪', '非 Tetsu 親繪', '非實景',
)

# Self-replies may only link to pages on this list. It started as the
# TREND_PLAYBOOK.md 「連結清單」. Article paths are added when the link stays
# in the reply and the main Threads text is a link-free community question.
SELF_REPLY_PATHS = (
    '/',
    '/products/hibou-windshield',
    '/articles/parenting-windshield-usage',
    '/articles/parenting-outing-bag-checklist',
    '/parenting-notes',
    '/products/hibou-custom',
    '/articles/parenting-baby-gift-guide',
    '/articles/parenting-maternity-list',
    '/articles/parenting-bib-guide',
    '/articles/parenting-bib-types-guide',
    '/articles/parenting-baby-soothing',
    '/articles/parenting-gauze-washing',
    '/articles/parenting-rainy-laundry',
    '/articles/parenting-6gauze-guide',
    '/products/hibou-carrier',
    '/guides/baby-gift-budget-timing',
    '/guides/stroller-winter-warmth',
    '/products/hibou-giftbox',
    '/articles/baby-carrier-winter-layers',
    '/articles/second-baby-mi-yue-gift',
    '/articles/baby-bedtime-routine',
    '/articles/baby-photos-at-home',
    '/articles/mi-yue-greeting-card-messages',
    '/articles/newborn-swaddle-guide',
    '/articles/baby-sleep-sack-guide',
    '/articles/family-return-trip-two-bags',
    '/articles/baby-winter-bath',
    '/guides/baby-month-cards',
    '/articles/newborn-supplies-zones',
    '/articles/postpartum-confinement-prep',
    '/articles/baby-first-lunar-new-year',
    '/guides/baby-subsidy-calculator',
)

URL_RE = re.compile(r'https?://[^\s<>"\'（）「」，。、！？]+')
ID_RE = re.compile(r'^[A-Za-z0-9._-]+$')
TRAILING_PUNCT = '.,;:!?)]}'
EMOJI_RANGES = (
    (0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x2300, 0x23FF),
    (0xFE0F, 0xFE0F), (0x200D, 0x200D), (0x3030, 0x3030), (0x303D, 0x303D),
    (0x3297, 0x3297), (0x3299, 0x3299), (0xE0020, 0xE007F),
)


def is_emoji(ch):
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in EMOJI_RANGES)


def text_length(text):
    """Threads counts emoji by their UTF-8 bytes; everything else counts as one."""
    return sum(len(ch.encode('utf-8')) if is_emoji(ch) else 1 for ch in text)


def find_urls(text):
    return [u.rstrip(TRAILING_PUNCT) for u in URL_RE.findall(text or '')]


def parse_publish_at(value):
    """Return an aware datetime for a '+08:00' timestamp, or None."""
    if not isinstance(value, str) or not value.endswith('+08:00'):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.utcoffset() == timedelta(hours=8) else None


def image_info(data):
    """Return (format, width, height) for JPEG/PNG bytes, or None."""
    if data[:8] == b'\x89PNG\r\n\x1a\n' and data[12:16] == b'IHDR':
        width, height = struct.unpack('>II', data[16:24])
        return 'PNG', width, height
    if data[:2] != b'\xff\xd8':
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            i += 1 if marker == 0xFF else 2
            continue
        length = struct.unpack('>H', data[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height, width = struct.unpack('>HH', data[i + 5:i + 9])
            return 'JPEG', width, height
        i += 2 + length
    return None


def entry_platform(entry):
    """Missing platform is Threads, so the existing queue does not change meaning."""
    if not isinstance(entry, dict):
        return ''
    value = entry.get('platform')
    if value in (None, ''):
        return 'threads'
    return value


def article_path(url):
    """Return the /articles/ or /journals/ path, or None.

    The stored link has no query and no fragment, so the card URL stays stable.
    """
    if not isinstance(url, str):
        return None
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme != 'https' or parts.netloc != SITE_HOST or parts.query or parts.fragment:
        return None
    if parts.username or parts.password:
        return None
    path = parts.path.rstrip('/')
    if not ARTICLE_PATH_RE.match(path or ''):
        return None
    return path


def canonical_article_url(url):
    path = article_path(url)
    if not path:
        return None
    return f'https://{SITE_HOST}{path}'


def go_link_code(url):
    """The code in https://www.ihibou.com/go/<code>, or None."""
    if not isinstance(url, str):
        return None
    match = SL.SHORT_RE.fullmatch(url.strip())
    return match.group(1) if match else None


def article_destination_path(url):
    """/articles/ or /journals/ path. A query is allowed; short-link destinations carry UTM."""
    if not isinstance(url, str):
        return None
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme != 'https' or parts.netloc != SITE_HOST or parts.fragment:
        return None
    if parts.username or parts.password:
        return None
    path = parts.path.rstrip('/')
    if not ARTICLE_PATH_RE.match(path or ''):
        return None
    return path


def preview_link_path(url, links):
    """Article or journal path for a Facebook or Threads link field.

    A stored page URL still has no query. A /go link is accepted when its code
    is in the short-link map and the destination is an /articles/ or /journals/ page.
    """
    direct = article_path(url)
    if direct:
        return direct
    code = go_link_code(url)
    if not code:
        return None
    dest = (links or {}).get(code)
    if not isinstance(dest, str):
        return None
    return article_destination_path(dest)


def public_image_problem(url):
    """Instagram has to fetch a public JPEG or PNG from the HiBOU site."""
    if not isinstance(url, str) or not url.strip():
        return 'image url is missing'
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme != 'https' or parts.netloc != SITE_HOST:
        return f'image must be on https://{SITE_HOST}'
    if parts.username or '..' in parts.path.split('/'):
        return 'image path is invalid'
    if not re.search(r'\.(jpe?g|png)$', parts.path, re.I):
        return 'image must be a JPEG or PNG'
    return None


def meta_copy_problems(text, platform):
    """Guardrails for Facebook and Instagram copy. Empty list means it may be queued."""
    problems = []
    raw = text if isinstance(text, str) else ''
    stripped = raw.strip()
    if not stripped:
        return ['text is empty']
    limit = META_IG_LIMIT if platform == 'instagram' else META_FB_LIMIT
    length = text_length(stripped)
    if length > limit:
        problems.append(f'text is {length} characters (limit {limit})')
    emoji = sorted({ch for ch in stripped if is_emoji(ch)})
    if emoji:
        problems.append('text contains emoji ' + ' '.join(f'U+{ord(c):04X}' for c in emoji) + ' (use XD／哈哈)')
    if META_HASHTAG_RE.search(stripped):
        problems.append('text contains a hashtag')
    if '您' in stripped:
        problems.append('text contains 「您」')
    if META_PRICE_RE.search(stripped):
        problems.append('text contains a price')
    list_lines = sum(1 for line in stripped.splitlines() if META_LIST_RE.match(line.strip()))
    if list_lines >= 2:
        problems.append('text is a list')
    if any(cue in stripped for cue in GIFT_DATE_CUES) and GIFT_DATE_LINE not in stripped:
        problems.append(f'gift dates must use 「{GIFT_DATE_LINE}」')
    lowered = stripped.lower()
    for word in BANNED + META_BANNED:
        if word.lower() in lowered:
            problems.append(f'text contains banned wording 「{word}」')
    urls = find_urls(stripped)
    if platform == 'instagram':
        if urls:
            problems.append('instagram caption cannot contain a link')
        if not any(hint.lower() in lowered for hint in IG_LINK_HINTS) and 'link in bio' not in lowered:
            problems.append('instagram caption needs 「連結放在簡介」')
    else:
        for url in urls:
            parts = urllib.parse.urlsplit(url)
            if parts.scheme != 'https' or parts.netloc != SITE_HOST:
                problems.append(f'text links outside https://{SITE_HOST}: {url}')
    return problems


def meta_entry_problems(entry, links=None):
    """Content rules for a Facebook or Instagram queue entry."""
    problems = []
    platform = entry_platform(entry)
    for key in ('id', 'slot', 'publish_at', 'status', 'media_type', 'text', 'platform'):
        if entry.get(key) in (None, ''):
            problems.append(f'missing {key}')
    if entry.get('slot') not in SLOTS:
        problems.append(f'slot {entry.get("slot")!r} is not one of {", ".join(SLOTS)}')
    problems.extend(meta_copy_problems(entry.get('text'), platform))
    media = entry.get('media_type')
    if platform == 'facebook':
        if media != 'LINK':
            problems.append('facebook posts use media_type LINK')
        if not preview_link_path(entry.get('link'), links):
            problems.append(
                f'facebook link must be an https://{SITE_HOST}/articles/ or /journals/ URL with no query, '
                'or a /go link whose code is in social/shortlinks.json and points at one'
            )
        if entry.get('image_url') or entry.get('image_urls') or entry.get('video_url'):
            problems.append('facebook link posts do not take image_url, image_urls or video_url')
    else:
        if media not in ('IMAGE', 'CAROUSEL'):
            problems.append('instagram media_type must be IMAGE or CAROUSEL')
        if entry.get('link'):
            problems.append('instagram posts cannot include a link attachment')
        if entry.get('video_url'):
            problems.append('instagram queue entries do not take video_url')
        if media == 'IMAGE':
            problem = public_image_problem(entry.get('image_url'))
            if problem:
                problems.append(problem)
            if entry.get('image_urls'):
                problems.append('image_urls is only for CAROUSEL')
        elif media == 'CAROUSEL':
            urls = entry.get('image_urls')
            if not isinstance(urls, list) or not 2 <= len(urls) <= 10:
                problems.append('carousel needs image_urls with 2–10 images')
            else:
                for url in urls:
                    problem = public_image_problem(url)
                    if problem:
                        problems.append(problem)
            if entry.get('image_url'):
                problems.append('carousel uses image_urls, not image_url')
    if entry.get('self_reply'):
        problems.append('self_reply is only for Threads')
    if entry.get('topic_tag'):
        problems.append('topic_tag is only for Threads')
    bio = entry.get('bio_link')
    if bio not in (None, ''):
        if platform != 'instagram' or not article_path(bio):
            problems.append('bio_link is only for Instagram and must be an article or journal URL')
    if entry.get('status') == 'approved':
        for key in ('approved_by', 'approved_at'):
            if not entry.get(key):
                problems.append(f'approved entries need {key}')
        if entry.get('slot') == 'test' and entry.get('approved_by') != 'otto':
            problems.append('test posts need approved_by "otto"')
    return problems


def check_text(label, text, problems):
    if not isinstance(text, str) or not text.strip():
        problems.append(f'{label} is empty')
        return
    length = text_length(text)
    if length > TEXT_LIMIT:
        problems.append(f'{label} is {length} characters (limit {TEXT_LIMIT})')
    emoji = sorted({ch for ch in text if is_emoji(ch)})
    if emoji:
        problems.append(f'{label} contains emoji ' + ' '.join(f'U+{ord(c):04X}' for c in emoji) + ' (HiBOU Threads uses XD／哈哈 instead)')
    lowered = text.lower()
    for word in BANNED:
        if word.lower() in lowered:
            problems.append(f'{label} contains banned wording 「{word}」')
    urls = find_urls(text)
    if len(set(urls)) > LINK_LIMIT:
        problems.append(f'{label} has {len(set(urls))} distinct links (limit {LINK_LIMIT})')
    for url in urls:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != 'https' or parts.netloc != SITE_HOST:
            problems.append(f'{label} links outside https://{SITE_HOST}: {url}')
    return urls


def video_file_problem(data):
    """Return a problem for MP4 bytes, or None when the local checks pass."""
    if not data:
        return 'video file is empty'
    if len(data) > VIDEO_MAX_BYTES:
        return f'video is {len(data)} bytes (limit 1 GB)'
    if len(data) < 12 or data[4:8] != b'ftyp':
        return 'video is not an MP4 (expected an ftyp box at the start)'
    box_size = struct.unpack('>I', data[:4])[0]
    if box_size == 1:
        if len(data) < 16:
            return 'video MP4 header is truncated'
        box_size = struct.unpack('>Q', data[8:16])[0]
    if box_size < 12 or box_size > len(data):
        return 'video MP4 ftyp box is truncated'
    order = []
    i, n = 0, len(data)
    while i + 8 <= n and len(order) < 64:
        size = struct.unpack('>I', data[i:i + 4])[0]
        kind = data[i + 4:i + 8]
        header = 8
        if size == 1:
            if i + 16 > n:
                break
            size = struct.unpack('>Q', data[i + 8:i + 16])[0]
            header = 16
        elif size == 0:
            size = n - i
        if size < header:
            break
        order.append(kind)
        if i + size > n:
            break
        i += size
    if b'mdat' in order and b'moov' in order and order.index(b'mdat') < order.index(b'moov'):
        return 'video has mdat before moov (Threads requires the moov atom at the front of the file)'
    return None


def check_video(entry, root, problems):
    url = entry.get('video_url')
    if not isinstance(url, str) or not url.startswith(VIDEO_PREFIX):
        problems.append(f'video_url must start with {VIDEO_PREFIX}')
        return
    rel = url[len(RAW_BASE):]
    parts = rel.split('/')
    if not rel.endswith('.mp4') or '..' in parts or '?' in url or '#' in url:
        problems.append('video_url must be an .mp4 file under social/videos/ with no query string')
        return
    path = root / rel
    # Binaries may arrive in a later commit. Until the file is in the tree,
    # the raw-URL shape is the whole check — do not invent a checksum.
    if not path.is_file():
        return
    size = path.stat().st_size
    if size > VIDEO_MAX_BYTES:
        problems.append(f'video is {size} bytes (limit 1 GB)')
        return
    problem = video_file_problem(path.read_bytes())
    if problem:
        problems.append(problem)


def check_image(entry, root, problems):
    url = entry.get('image_url')
    if not isinstance(url, str) or not url.startswith(IMAGE_PREFIX):
        problems.append(f'image_url must start with {IMAGE_PREFIX}')
        return
    path = root / url[len(RAW_BASE):]
    if not path.is_file():
        problems.append(f'image file missing in repo: {url[len(RAW_BASE):]}')
        return
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != entry.get('image_sha256'):
        problems.append('image_sha256 does not match the file')
    if len(data) >= IMAGE_MAX_BYTES:
        problems.append(f'image is {len(data)} bytes (limit 8 MB)')
    info = image_info(data)
    if not info:
        problems.append('image is not a JPEG or PNG')
        return
    _, width, height = info
    if not IMAGE_MIN_WIDTH <= width <= IMAGE_MAX_WIDTH:
        problems.append(f'image width {width}px is outside {IMAGE_MIN_WIDTH}–{IMAGE_MAX_WIDTH}')
    if min(width, height) == 0 or max(width, height) / min(width, height) > IMAGE_MAX_RATIO:
        problems.append(f'image aspect ratio {width}x{height} exceeds {IMAGE_MAX_RATIO}:1')


def validate_entry(entry, root=REPO_ROOT, links=None):
    """Return a list of problems for one entry (empty when it is fine).

    links is the short-link map (social/shortlinks.json under root when None).
    """
    problems = []
    if not isinstance(entry, dict):
        return ['entry is not an object']
    status = entry.get('status')
    if status not in STATUSES:
        problems.append(f'status {status!r} is not one of {", ".join(STATUSES)}')
    if not ID_RE.match(str(entry.get('id') or '')):
        problems.append('id is missing or has characters other than letters, digits, . _ -')
    if parse_publish_at(entry.get('publish_at')) is None:
        problems.append('publish_at must be an ISO time ending in +08:00')
    raw_platform = entry.get('platform')
    if raw_platform not in (None, '') and raw_platform not in PLATFORMS:
        problems.append(f'platform {raw_platform!r} is not one of {", ".join(PLATFORMS)}')
    if status == 'posted_by_chrome' or status not in CONTENT_CHECKED:
        return problems
    # Site links in post text are short links on our own domain (Otto 2026-12-12).
    if links is None:
        links = SL.load_map(SL.map_path(root))
    problems += SL.text_problems('text', entry.get('text'), links)
    if isinstance(entry.get('self_reply'), dict):
        problems += SL.text_problems('self_reply.text', entry['self_reply'].get('text'), links)
    platform = entry_platform(entry)
    if platform in ('facebook', 'instagram'):
        return problems + meta_entry_problems(entry, links)
    if platform != 'threads':
        return problems

    for key in REQUIRED:
        if entry.get(key) in (None, ''):
            problems.append(f'missing {key}')
    if entry.get('slot') not in SLOTS:
        problems.append(f'slot {entry.get("slot")!r} is not one of {", ".join(SLOTS)}')
    media_type = entry.get('media_type')
    if media_type not in MEDIA_TYPES:
        problems.append(f'media_type {media_type!r} is not one of {", ".join(MEDIA_TYPES)}')
    check_text('text', entry.get('text'), problems)

    if media_type == 'IMAGE':
        check_image(entry, root, problems)
    elif entry.get('image_url'):
        problems.append('image_url is set but media_type is not IMAGE')

    if media_type == 'VIDEO':
        check_video(entry, root, problems)
    elif entry.get('video_url'):
        problems.append('video_url is set but media_type is not VIDEO')

    link = entry.get('link')
    if link:
        if media_type != 'TEXT':
            problems.append('link can only be used with media_type TEXT')
        if go_link_code(link):
            if not preview_link_path(link, links):
                problems.append(
                    'link /go code must be in social/shortlinks.json and point at an /articles/ or /journals/ page'
                )
        else:
            parts = urllib.parse.urlsplit(link)
            if parts.scheme != 'https' or parts.netloc != SITE_HOST:
                problems.append(f'link must be on https://{SITE_HOST}: {link}')

    tag = entry.get('topic_tag')
    if tag is not None:
        if not isinstance(tag, str) or not 1 <= len(tag) <= 50:
            problems.append('topic_tag must be 1–50 characters')
        elif '.' in tag or '&' in tag:
            problems.append('topic_tag cannot contain . or &')

    reply = entry.get('self_reply')
    if reply is not None:
        if not isinstance(reply, dict):
            problems.append('self_reply must be {"text": ...} or null')
        else:
            urls = check_text('self_reply.text', reply.get('text'), problems) or []
            for url in urls:
                path = urllib.parse.urlsplit(SL.expand(url, links)).path.rstrip('/') or '/'
                if path not in SELF_REPLY_PATHS:
                    problems.append(f'self_reply link is not on the TREND_PLAYBOOK link list: {url}')

    if status == 'approved':
        for key in ('approved_by', 'approved_at'):
            if not entry.get(key):
                problems.append(f'approved entries need {key}')
        if entry.get('slot') == 'test' and entry.get('approved_by') != 'otto':
            problems.append('test posts need approved_by "otto"')
    return problems


def validate_queue(queue, root=REPO_ROOT):
    """Return [(entry id, problem)] for the whole queue."""
    if not isinstance(queue, list):
        return [('(queue)', 'queue.json must be a JSON array')]
    problems = []
    try:
        links = SL.load_map(SL.map_path(root))
    except (OSError, ValueError) as e:
        return [('social/shortlinks.json', f'cannot read: {e}')]
    problems += [('social/shortlinks.json', p) for p in SL.map_problems(links)]
    seen = set()
    for entry in queue:
        entry_id = entry.get('id') if isinstance(entry, dict) else None
        if entry_id in seen:
            problems.append((entry_id, 'duplicate id'))
        seen.add(entry_id)
        problems += [(entry_id or '(no id)', p) for p in validate_entry(entry, root, links)]
    return problems


def main(argv):
    path = Path(argv[0]) if argv else REPO_ROOT / 'social' / 'queue.json'
    try:
        queue = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        print(f'::error::cannot read {path}: {e}')
        return 1
    problems = validate_queue(queue, path.resolve().parent.parent)
    for entry_id, problem in problems:
        print(f'::error::{entry_id}: {problem}')
    print(f'{len(queue)} entries checked, {len(problems)} problems')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
