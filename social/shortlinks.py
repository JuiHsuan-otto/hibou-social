"""Short links for post text (Otto 2026-12-12: 用自己網域的短網址).

A post shows https://www.ihibou.com/go/<code> instead of the full page URL with
its UTM query. The website (hibou-website, api/_shared/social-shortlinks.js)
answers that address with one redirect to the full URL, so GA4 still gets the
same utm_source / utm_medium / utm_campaign / utm_content.

social/shortlinks.json is the map. The website reads it from GitHub main at
click time, so a code added here works as soon as it is merged.

    python3 social/shortlinks.py social/queue.json            # shorten draft/approved posts
    python3 social/shortlinks.py social/queue.json --check    # exit 1 if any are left

A bare /articles/ or /journals/ URL (no query) is shortened to a /go code whose
destination is that page plus utm_source, utm_medium=organic_social and
utm_campaign=article_<slug with underscores>. The same code is written into
the Threads or Facebook link field. bio_link is not touched. validate.py and
--check reject any plain ihibou.com URL, with or without a query, in draft or
approved text and self_reply.

Only the standard library is used (Mac Python 3.9 and the GitHub runner).
"""
from __future__ import annotations

import json
import re
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MAP_PATH = REPO_ROOT / 'social' / 'shortlinks.json'
SITE_HOST = 'www.ihibou.com'
SHORT_PREFIX = f'https://{SITE_HOST}/go/'
# Keep in step with CODE_RE / PATH_RE / UTM rules in hibou-website social-shortlinks.js.
CODE_RE = re.compile(r'^(?:ic|th|fb|ig)\d{2,4}[a-z]?$')
PATH_RE = re.compile(r'^/(?:(?:articles|guides|products|journals|collections)/)?[a-z0-9][a-z0-9-]{1,80}$')
ARTICLE_BARE_RE = re.compile(r'^/(?:articles|journals)/[a-z0-9][a-z0-9-]{1,80}$')
UTM_KEYS = ('utm_source', 'utm_medium', 'utm_campaign', 'utm_content')
VALUE_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
SOURCES = ('facebook', 'instagram', 'threads', 'youtube')
URL_RE = re.compile(r'https?://[^\s<>"\'（）「」，。、！？]+')
SHORT_RE = re.compile(r'https://www\.ihibou\.com/go/([a-z0-9]+)(?![a-z0-9/_-])')
TRAILING_PUNCT = '.,;:!?)]}'
PENDING = ('draft', 'approved')
PREFIX = {'threads': 'th', 'facebook': 'fb', 'instagram': 'ig'}


def map_path(root=REPO_ROOT):
    return Path(root) / 'social' / 'shortlinks.json'


def load_map(path=MAP_PATH):
    """code -> URL; {} when the file does not exist yet."""
    path = Path(path)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    return dict(data.get('links') or {})


def save_map(links, path=MAP_PATH):
    data = {
        'schemaVersion': 1,
        'note': 'code -> full URL for https://www.ihibou.com/go/<code>. Read live by hibou-website; edit with social/shortlinks.py.',
        'links': dict(sorted(links.items())),
    }
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def destination_problem(url):
    """None when the website will accept this destination, else the reason."""
    if not isinstance(url, str) or len(url) > 400:
        return 'not a string of at most 400 characters'
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != 'https' or parts.netloc != SITE_HOST:
        return f'not on https://{SITE_HOST}'
    if parts.fragment:
        return 'has a #fragment'
    if not PATH_RE.match(parts.path):
        return 'path is not a top-level page or an /articles/, /guides/, /products/, /journals/ or /collections/ page'
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys) or any(k not in UTM_KEYS for k in keys):
        return 'query must be utm_source, utm_medium, utm_campaign and optional utm_content, once each'
    if any(k not in keys for k in UTM_KEYS[:3]):
        return 'utm_source, utm_medium and utm_campaign are required'
    if any(not VALUE_RE.match(v) for _, v in pairs):
        return 'utm values must be lowercase slugs'
    if dict(pairs)['utm_source'] not in SOURCES:
        return 'utm_source is not facebook, instagram, threads or youtube'
    return None


def map_problems(links):
    problems = []
    for code, url in links.items():
        if not CODE_RE.match(code):
            problems.append(f'shortlinks.json: code {code!r} does not match {CODE_RE.pattern}')
        reason = destination_problem(url)
        if reason:
            problems.append(f'shortlinks.json: {code} {reason}')
    return problems


def _clean(url):
    while url and url[-1] in TRAILING_PUNCT:
        url = url[:-1]
    return url


def long_urls(text):
    """Site URLs with a query string: the ones that belong behind a short link."""
    found = []
    for raw in URL_RE.findall(text or ''):
        url = _clean(raw)
        parts = urllib.parse.urlsplit(url)
        if parts.netloc == SITE_HOST and parts.query:
            found.append(url)
    return found


def plain_site_urls(text):
    """Every ihibou.com URL in text that is not https://www.ihibou.com/go/<code>."""
    found = []
    for raw in URL_RE.findall(text or ''):
        url = _clean(raw)
        parts = urllib.parse.urlsplit(url)
        if parts.netloc != SITE_HOST or parts.scheme not in ('http', 'https'):
            continue
        if SHORT_RE.fullmatch(url):
            continue
        found.append(url)
    return found


def bare_article_destination(url, entry):
    """Full UTM URL for a bare /articles/ or /journals/ link, or None.

    utm_campaign is article_<slug with underscores>, matching the article posts
    already in shortlinks.json. A URL that already has a query is left alone.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != 'https' or parts.netloc != SITE_HOST or parts.query or parts.fragment:
        return None
    if parts.username or parts.password:
        return None
    path = parts.path.rstrip('/')
    if not ARTICLE_BARE_RE.match(path):
        return None
    slug = path.rsplit('/', 1)[-1].replace('-', '_')
    source = {'facebook': 'facebook', 'instagram': 'instagram'}.get(_platform(entry), 'threads')
    query = urllib.parse.urlencode((
        ('utm_source', source),
        ('utm_medium', 'organic_social'),
        ('utm_campaign', 'article_' + slug),
    ))
    return f'https://{SITE_HOST}{path}?{query}'


def short_codes(text):
    return SHORT_RE.findall(text or '')


def expand(text, links=None):
    """Text with every known short link replaced by its full URL (for insights)."""
    if not text:
        return text
    links = load_map() if links is None else links
    return SHORT_RE.sub(lambda m: links.get(m.group(1), m.group(0)), text)


def _platform(entry):
    return entry.get('platform') or 'threads'


def new_code(entry, links):
    publish = datetime.fromisoformat(str(entry['publish_at']))
    base = PREFIX.get(_platform(entry), 'th') + publish.strftime('%m%d')
    for suffix in [''] + list('bcdefghijklmnopqrstuvwxyz'):
        if base + suffix not in links:
            return base + suffix
    raise ValueError(f'no free short code for {entry.get("id")}')


def _code_for(entry, dest, links, texts=()):
    """Code for this destination. texts, when given, prefer a /go code already in this post."""
    path = urllib.parse.urlsplit(dest).path.rstrip('/')
    for text in texts:
        for code in short_codes(text):
            current = links.get(code)
            if current and urllib.parse.urlsplit(current).path.rstrip('/') == path:
                return code
    code = next((c for c, url in links.items() if url == dest), None)
    if code is None:
        code = new_code(entry, links)
        links[code] = dest
    return code


def _entry_texts(entry):
    texts = [entry.get('text') if isinstance(entry.get('text'), str) else '']
    reply = entry.get('self_reply')
    if isinstance(reply, dict) and isinstance(reply.get('text'), str):
        texts.append(reply['text'])
    return texts


def _shorten_text(text, entry, links, used):
    """Replace shorten-able site URLs. Longer URLs first, so a bare path is not cut out of a query URL."""
    pairs = []
    seen = set()
    for url in long_urls(text):
        if destination_problem(url) or url in seen:
            continue  # validate.py reports a destination the website would refuse
        pairs.append((url, url))
        seen.add(url)
    for url in plain_site_urls(text):
        if url in seen:
            continue
        dest = bare_article_destination(url, entry)
        if not dest or destination_problem(dest):
            continue
        pairs.append((url, dest))
        seen.add(url)
    for shown, dest in sorted(pairs, key=lambda item: len(item[0]), reverse=True):
        code = _code_for(entry, dest, links)
        text = text.replace(shown, SHORT_PREFIX + code)
        used.append(code)
    return text


def _shorten_link(link, entry, links):
    """Return (link, codes). Instagram bio_link is never passed here."""
    if not isinstance(link, str) or SHORT_RE.fullmatch(link):
        return link, []
    if destination_problem(link) is None:
        dest = link
    else:
        dest = bare_article_destination(link, entry)
        if not dest or destination_problem(dest):
            return link, []
    code = _code_for(entry, dest, links, _entry_texts(entry))
    return SHORT_PREFIX + code, [code]


def shorten_entry(entry, links):
    """Replace site URLs in a pending entry's text, self_reply and link. Returns the codes used.

    bio_link is left as the plain article URL. It is typed into the Instagram bio by hand.
    """
    if not isinstance(entry, dict) or entry.get('status') not in PENDING:
        return []
    used = []
    if isinstance(entry.get('text'), str):
        entry['text'] = _shorten_text(entry['text'], entry, links, used)
    reply = entry.get('self_reply')
    if isinstance(reply, dict) and isinstance(reply.get('text'), str):
        reply['text'] = _shorten_text(reply['text'], entry, links, used)
    if _platform(entry) != 'instagram':
        link, codes = _shorten_link(entry.get('link'), entry, links)
        if link != entry.get('link'):
            entry['link'] = link
            used.extend(codes)
    return used


def shorten_queue(entries, root=REPO_ROOT):
    """Shorten every pending entry in place and save new codes. Returns [(id, codes)]."""
    links = load_map(map_path(root))
    before = dict(links)
    done = []
    for entry in entries:
        used = shorten_entry(entry, links)
        if used:
            done.append((entry.get('id'), used))
    if links != before:
        save_map(links, map_path(root))
    return done


def save_with_short_links(queue_path, queue, new_entries, root, validate):
    """Shorten new_entries, validate the queue and write it; the map is put back on failure.

    validate(queue, root) returns [(id, problem)]. Returns those problems (empty when written).
    """
    path = map_path(root)
    existed, before = path.exists(), (path.read_bytes() if path.exists() else b'')
    shorten_queue(new_entries, root)
    problems = validate(queue, root)
    if problems:
        if existed:
            path.write_bytes(before)
        elif path.exists():
            path.unlink()
        return problems
    Path(queue_path).write_text(json.dumps(queue, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return []


def pending_plain_urls(entry):
    """Plain ihibou.com URLs in a draft or approved post's text or self_reply."""
    if not isinstance(entry, dict) or entry.get('status') not in PENDING:
        return []
    texts = [entry.get('text')]
    reply = entry.get('self_reply')
    if isinstance(reply, dict):
        texts.append(reply.get('text'))
    return [u for t in texts for u in plain_site_urls(t)]


def text_problems(label, text, links):
    """Problems for site links in post text: plain ihibou.com URLs and unknown short codes."""
    problems = []
    for url in plain_site_urls(text):
        problems.append(f'{label} has a plain ihibou.com link; run python3 social/shortlinks.py social/queue.json: {url}')
    for code in short_codes(text):
        if code not in links:
            problems.append(f'{label} short link {SHORT_PREFIX}{code} is not in social/shortlinks.json')
    return problems


def main(argv):
    args = [a for a in argv[1:] if not a.startswith('--')]
    check = '--check' in argv
    queue_path = Path(args[0] if args else REPO_ROOT / 'social' / 'queue.json')
    queue = json.loads(queue_path.read_text(encoding='utf-8'))
    root = queue_path.resolve().parent.parent
    if check:
        left = [(e.get('id'), u) for e in queue for u in pending_plain_urls(e)]
        for entry_id, url in left:
            print(f'{entry_id}: plain ihibou.com link left in text: {url}')
        return 1 if left else 0
    done = shorten_queue(queue, root)
    for entry_id, used in done:
        print(f'{entry_id}: ' + ', '.join(SHORT_PREFIX + c for c in used))
    if done:
        queue_path.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'{len(done)} entries shortened')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
