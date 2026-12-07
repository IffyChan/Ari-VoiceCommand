import unittest

from agent import grounding_guard


class GroundingPolicyTests(unittest.TestCase):
    def test_each_supported_language_has_rules(self):
        for language in grounding_guard.SUPPORTED_LANGUAGES:
            with self.subTest(language=language):
                policy = grounding_guard.build_policy(language)
                self.assertIn("web_search", policy)
                self.assertGreater(len(policy), 200)

    def test_unknown_language_falls_back_to_english(self):
        self.assertEqual(grounding_guard.normalize_language("de"), "en")
        self.assertEqual(grounding_guard.build_policy("de"), grounding_guard.build_policy("en"))


class LiveGroundingDetectionTests(unittest.TestCase):
    def test_volatile_and_verification_requests_are_grounded(self):
        for text in (
            "Кто президент Франции?",
            "Какой курс доллара сегодня?",
            "Какая погода завтра?",
            "Сколько стоит iPhone?",
            "Проверь в интернете, правда ли это",
            "what is the latest version of Python",
        ):
            with self.subTest(text=text):
                self.assertTrue(grounding_guard.needs_live_grounding(text))

    def test_static_questions_are_not_grounded(self):
        for text in (
            "Что такое фотосинтез?",
            "Курсор мыши не работает",
            "Оценка качества кода",
            "Я закончил работу",
            "Кто такой Пушкин?",
            "Расскажи анекдот",
            "",
        ):
            with self.subTest(text=text):
                self.assertFalse(grounding_guard.needs_live_grounding(text))


class AnswerAuditTests(unittest.TestCase):
    def test_unsupported_numbers_get_a_note(self):
        answer = "Продажи выросли на 12% в 2026 году."
        audited = grounding_guard.audit_answer(answer, had_tool_evidence=False, language="ru")
        self.assertGreater(len(audited), len(answer))
        self.assertIn("не сверен с источником", audited)

    def test_tool_backed_answer_is_left_untouched(self):
        answer = "Продажи выросли на 12% в 2026 году."
        self.assertEqual(
            grounding_guard.audit_answer(answer, had_tool_evidence=True, language="ru"),
            answer,
        )

    def test_plain_answer_is_left_untouched(self):
        answer = "Фотосинтез — это процесс, при котором растения превращают свет в энергию."
        self.assertEqual(
            grounding_guard.audit_answer(answer, had_tool_evidence=False, language="ru"),
            answer,
        )

    def test_note_is_not_duplicated(self):
        answer = "Цена выросла на 5%."
        once = grounding_guard.audit_answer(answer, had_tool_evidence=False, language="ru")
        twice = grounding_guard.audit_answer(once, had_tool_evidence=False, language="ru")
        self.assertEqual(once, twice)


if __name__ == "__main__":
    unittest.main()
