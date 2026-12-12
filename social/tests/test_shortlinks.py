"""Short links on our own domain (Otto 2026-12-12: 這應該使用短網址，用自己網域)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import insights as I  # noqa: E402
import shortlinks as SL  # noqa: E402
import validate as V  # noqa: E402

UTM = '?utm_source=threads&utm_medium=organic_social&utm_campaign=threads_winter_20261221'
PAGE = 'https://www.ihibou.com/articles/parenting-bib-guide'


def entry(**changes):
    base = {'id': '2026-12-27-noon-bib-guide', 'publish_at': '2026-12-27T12:20:00+08:00', 'status': 'approved',
            'text': f'圍兜怎麼挑？\n{PAGE}{UTM}', 'self_reply': None}
    base.update(changes)
    return base


class DestinationTests(unittest.TestCase):
    def test_accepts_full_utm_link(self):
        self.assertIsNone(SL.destination_problem(PAGE + UTM))
        self.assertIsNone(SL.destination_problem(PAGE + UTM + '&utm_content=ic02-discharge'))
        self.assertIsNone(SL.destination_problem('https://www.ihibou.com/parenting-notes' + UTM))

    def test_refuses_other_hosts_queries_and_fragments(self):
        for url in ('https://evil.example/articles/a' + UTM, 'http://www.ihibou.com/articles/a' + UTM,
                    'https://ihibou.com/articles/a' + UTM, PAGE + UTM + '#x', PAGE + UTM + '&next=/x',
                    PAGE + '?utm_source=threads', PAGE + UTM.replace('threads&', 'Threads&'),
                    PAGE + UTM.replace('utm_source=threads', 'utm_source=line'),
                    'https://www.ihibou.com/articles/../admin' + UTM, 'https://www.ihibou.com/checkout.html' + UTM):
            self.assertIsNotNone(SL.destination_problem(url), url)

    def test_map_codes_follow_the_pattern(self):
        self.assertEqual(SL.map_problems({'th1227': PAGE + UTM, 'ic02': PAGE + UTM}), [])
        self.assertTrue(SL.map_problems({'ig-latest': PAGE + UTM}))
        self.assertTrue(SL.map_problems({'th1227': 'https://evil.example/'}))


class ShortenTests(unittest.TestCase):
    def test_shortens_text_and_self_reply_and_expands_back(self):
        links = {}
        e = entry(self_reply={'text': '延伸看：' + PAGE.replace('bib-guide', 'gauze-washing') + UTM})
        original = json.loads(json.dumps(e))
        self.assertEqual(SL.shorten_entry(e, links), ['th1227', 'th1227b'])
        self.assertEqual(e['text'], '圍兜怎麼挑？\nhttps://www.ihibou.com/go/th1227')
        self.assertEqual(e['self_reply']['text'], '延伸看：https://www.ihibou.com/go/th1227b')
        self.assertEqual(SL.expand(e['text'], links), original['text'])
        self.assertEqual(SL.expand(e['self_reply']['text'], links), original['self_reply']['text'])

    def test_reuses_the_code_for_the_same_url(self):
        links = {'th0101': PAGE + UTM}
        e = entry()
        self.assertEqual(SL.shorten_entry(e, links), ['th0101'])
        self.assertEqual(list(links), ['th0101'])

    def test_platform_prefix_and_collisions(self):
        links = {'fb1227': 'https://www.ihibou.com/articles/other' + UTM}
        e = entry(platform='facebook', text=f'看這篇 {PAGE}{UTM}。')
        self.assertEqual(SL.shorten_entry(e, links), ['fb1227b'])
        self.assertEqual(e['text'], '看這篇 https://www.ihibou.com/go/fb1227b。')

    def test_sent_entries_are_left_alone(self):
        for status in ('published', 'publishing', 'failed', 'skipped', 'posted_by_chrome'):
            e = entry(status=status)
            self.assertEqual(SL.shorten_entry(e, {}), [], status)
            self.assertIn(UTM, e['text'])

    def test_links_the_website_would_refuse_stay_as_they_are(self):
        e = entry(text='https://www.ihibou.com/checkout.html?utm_source=threads')
        self.assertEqual(SL.shorten_entry(e, {}), [])

    def test_bare_article_url_gets_its_own_code_and_the_link_field_shares_it(self):
        winter = PAGE + '?utm_source=threads&utm_medium=organic_social&utm_campaign=threads_winter_20261221'
        links = {'th1223': winter}
        e = entry(text='圍兜怎麼挑？\n' + PAGE, link=PAGE)
        self.assertEqual(SL.shorten_entry(e, links), ['th1227', 'th1227'])
        self.assertEqual(e['text'], '圍兜怎麼挑？\nhttps://www.ihibou.com/go/th1227')
        self.assertEqual(e['link'], 'https://www.ihibou.com/go/th1227')
        self.assertEqual(links['th1223'], winter)
        self.assertEqual(
            links['th1227'],
            PAGE + '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_parenting_bib_guide',
        )

    def test_link_keeps_the_code_already_written_in_the_post(self):
        reminder = PAGE + '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_parenting_bib_guide_reminder'
        generic = PAGE + '?utm_source=threads&utm_medium=organic_social&utm_campaign=article_parenting_bib_guide'
        links = {'th1227': generic, 'th1227b': reminder}
        e = entry(text='看\nhttps://www.ihibou.com/go/th1227b', link=PAGE)
        self.assertEqual(SL.shorten_entry(e, links), ['th1227b'])
        self.assertEqual(e['link'], 'https://www.ihibou.com/go/th1227b')
        self.assertEqual(set(links), {'th1227', 'th1227b'})

    def test_bio_link_is_not_shortened(self):
        e = entry(platform='instagram', text='想看完整的，連結放在簡介。', link=None, bio_link=PAGE)
        self.assertEqual(SL.shorten_entry(e, {}), [])
        self.assertEqual(e['bio_link'], PAGE)
        self.assertNotIn('http', e['text'])


class ValidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'social').mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_long_links_and_unknown_codes_are_reported(self):
        self.assertTrue(SL.text_problems('text', PAGE + UTM, {}))
        self.assertTrue(SL.text_problems('text', 'https://www.ihibou.com/go/th0101', {}))
        self.assertEqual(SL.text_problems('text', 'https://www.ihibou.com/go/th0101', {'th0101': PAGE + UTM}), [])
        self.assertTrue(SL.text_problems('text', 'https://www.ihibou.com/go/ig-latest', {}))
        self.assertTrue(SL.text_problems('text', PAGE, {}))

    def test_bad_map_fails_the_queue(self):
        SL.save_map({'th0101': 'https://evil.example/'}, SL.map_path(self.root))
        problems = V.validate_queue([], self.root)
        self.assertTrue(any(where == 'social/shortlinks.json' for where, _ in problems), problems)

    def test_save_with_short_links_writes_queue_and_map(self):
        queue_path = self.root / 'social' / 'queue.json'
        new = [entry()]
        problems = SL.save_with_short_links(queue_path, new, new, self.root, lambda q, r: [])
        self.assertEqual(problems, [])
        self.assertEqual(SL.load_map(SL.map_path(self.root)), {'th1227': PAGE + UTM})
        self.assertIn('/go/th1227', queue_path.read_text(encoding='utf-8'))

    def test_save_with_short_links_puts_the_map_back_on_failure(self):
        SL.save_map({'ic02': PAGE + UTM}, SL.map_path(self.root))
        before = SL.map_path(self.root).read_bytes()
        queue_path = self.root / 'social' / 'queue.json'
        new = [entry(text=PAGE.replace('bib-guide', 'other') + UTM)]
        problems = SL.save_with_short_links(queue_path, new, new, self.root, lambda q, r: [('x', 'bad')])
        self.assertEqual(problems, [('x', 'bad')])
        self.assertEqual(SL.map_path(self.root).read_bytes(), before)
        self.assertFalse(queue_path.exists())


class InsightsTests(unittest.TestCase):
    def test_campaign_comes_through_a_short_link(self):
        links = {'th1227': PAGE + UTM}
        self.assertEqual(I.extract_utm_campaign('看 https://www.ihibou.com/go/th1227', links=links),
                         'threads_winter_20261221')
        self.assertIsNone(I.extract_utm_campaign('看 https://www.ihibou.com/go/th9999', links=links))


class RepositoryTests(unittest.TestCase):
    def test_repository_map_and_queue(self):
        links = SL.load_map()
        self.assertEqual(SL.map_problems(links), [])
        self.assertIn('ic02', links)
        queue = json.loads((SL.REPO_ROOT / 'social' / 'queue.json').read_text(encoding='utf-8'))
        left = [(e.get('id'), u) for e in queue for u in SL.pending_plain_urls(e)]
        self.assertEqual(left, [])


if __name__ == '__main__':
    unittest.main()
