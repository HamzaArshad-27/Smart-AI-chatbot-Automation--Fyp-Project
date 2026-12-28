from django.test import SimpleTestCase

from apps.ai_assistant.graph import answer, fallback_plan


class NaturalChatbotResponseTests(SimpleTestCase):
    def test_greeting_response_is_friendly(self):
        plan = fallback_plan("hello", [], [])
        response = answer({"plan": plan, "facts": []})["response"].lower()
        self.assertTrue(any(word in response for word in ["hello", "hi", "hey"]))
        self.assertIn("shopping", response)

    def test_product_search_extracts_a_catalog_query(self):
        plan = fallback_plan("show me laptops", [], [])
        self.assertEqual(plan.intent, "search")
        self.assertEqual(plan.query, "laptops")
