import unittest
from types import SimpleNamespace

from autopost.passages import numbered_sources
from autopost.style import clean_copy, style_issue


class CopyTests(unittest.TestCase):
    def test_passages_are_contiguous_and_bounded(self):
        for summary in ["А" * 401, "И предложение. " * 204, "слово " * 700]:
            source = {
                "summary": summary,
                "title": "Новость",
                "published": "today",
                "url": "https://example.org/a",
            }
            passages = numbered_sources({1: source})[1]["passages"]
            self.assertGreater(len(passages), 1)
            for snippet in passages.values():
                self.assertIn(snippet, summary)
                self.assertTrue(15 <= len(snippet) <= 400)

    def test_no_arbitrary_cut_or_qualifier_removal(self):
        body = "«Важно отметить, что решение пока не принято», — сообщили в банке.\n\nУсловия могут измениться."
        self.assertEqual(clean_copy(body), body)
        self.assertFalse(style_issue(body, ["важно отметить"], []))
        self.assertTrue(style_issue("ДАВАЙТЕ, разберемся!", ["давайте разберёмся"], []))
        self.assertFalse(
            style_issue("Было бы важно отметиться на входе", ["важно отметить"], [])
        )

    def test_final_phrase_reused(self):
        end = "я всё равно оставил бы эти деньги на отпуск."
        old = SimpleNamespace(text="При других обстоятельствах " + end)
        self.assertIn("Финал", style_issue("Вместо покупки машины " + end, [], [old]))
