"""Offline regressions for the full timeline returned by /history."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
import service


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def history(self, scroll):
        with patch.object(service, "_authz", return_value="shared"), \
                patch.object(service, "_ensure_collection"), \
                patch.object(service, "_qdrant", scroll):
            return await service.history(None, subject="Project", slot="status")

    async def test_history_scrolls_facts_and_transitions_before_sorting(self):
        pages = {
            ("fact_key", None): (4, "current", "next-fact"),
            ("fact_key", "next-fact"): (1, "retired", None),
            ("about_key", None): (3, "transition", 7),
            ("about_key", 7): (2, "transition", None),
        }

        async def scroll(method, path, body):
            field = body["filter"]["must"][0]
            self.assertEqual(field["match"]["value"], "project::status")
            ts, status, offset = pages.pop((field["key"], body.get("offset")))
            point = {"id": ts, "payload": {"valid_from": ts, "status": status}}
            return {"result": {"points": [point], "next_page_offset": offset}}

        result = await self.history(scroll)
        self.assertEqual(result["count"], 4)
        self.assertEqual([p["id"] for p in result["timeline"]], [1, 2, 3, 4])
        self.assertFalse(pages)

    async def test_missing_transition_index_is_optional_but_page_errors_propagate(self):
        async def scroll(method, path, body):
            if body["filter"]["must"][0]["key"] == "fact_key":
                return {"result": {"points": [{"id": 1, "payload": {}}]}}
            if has_index and "offset" not in body:
                return {"result": {"points": [], "next_page_offset": 2}}
            raise service.HTTPException(400, "scroll failed")

        has_index = False
        self.assertEqual((await self.history(scroll))["count"], 1)
        has_index = True
        with self.assertRaises(service.HTTPException):
            await self.history(scroll)


if __name__ == "__main__":
    unittest.main()
