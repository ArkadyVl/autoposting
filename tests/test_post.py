import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from autopost.post import render_post

CHAT = -1001234567890


def links(text, entities):
    raw = text.encode("utf-16-le")
    return {
        raw[2 * e.offset : 2 * (e.offset + e.length)].decode("utf-16-le"): e.url
        for e in entities
    }


class PostTest(unittest.TestCase):
    def test_exact_link_offsets_and_plain_text(self):
        body = "👩‍💻 Бюджет < 100 ₽ & ставка > 5%.\n\nТекст *без* HTML."
        url = "https://example.org/article?a=1&b=2"
        post = render_post(
            body, "разбор", [url, "https://example.org/b"], CHAT, "example", 42
        )
        text, entities = post.render()
        self.assertEqual(text, body + "\n\nПодписаться | Поделиться | Источник")
        self.assertEqual(len(entities), 3)
        targets = links(text, entities)
        self.assertEqual(targets["Подписаться"], "https://t.me/example")
        self.assertEqual(targets["Источник"], url)
        share = urlsplit(targets["Поделиться"])
        self.assertEqual((share.netloc, share.path), ("t.me", "/share/url"))
        self.assertEqual(parse_qs(share.query), {"url": ["https://t.me/example/42"]})

    def test_column_has_no_fake_source(self):
        text, entities = render_post(
            "Мой взгляд", "мнение", [], CHAT, "example"
        ).render()
        self.assertEqual(text, "💭 Мой взгляд\n\nПодписаться | Поделиться")
        self.assertEqual(len(entities), 2)

    def test_private_post_does_not_expose_invites(self):
        with patch.dict(os.environ, {}, clear=True):
            post = render_post("Текст", "разбор", ["javascript:bad"], CHAT, "", 42)
            targets = links(*post.render())
        self.assertEqual(list(targets), ["Поделиться"])
        self.assertEqual(
            parse_qs(urlsplit(targets["Поделиться"]).query),
            {"url": ["https://t.me/c/1234567890/42"]},
        )

    def test_private_invite_is_explicit_and_channel_specific(self):
        invite = "https://t.me/+example"
        with patch.dict(
            os.environ, {"CHANNEL_INVITE_1001234567890": invite}, clear=True
        ):
            post = render_post("Текст", "совет", [], CHAT, "", 15)
            targets = links(*post.render())
            self.assertEqual(targets["Подписаться"], invite)
            self.assertNotIn("example", targets["Поделиться"])
            other = render_post("Текст", "совет", [], CHAT + 1, "", 15)
            self.assertNotIn("Подписаться", links(*other.render()))
