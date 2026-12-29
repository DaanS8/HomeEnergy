"""Check that n8n deployment updates in place and that test runs stay in the test channel."""

import copy
import json
import re
import sys
import unittest
from pathlib import Path

DEPLOY = Path(__file__).parents[1] / "deploy"
sys.path.insert(0, str(DEPLOY))
from sync_n8n import sync

TEMPLATES = [json.loads(path.read_text(encoding="utf-8")) for path in sorted((DEPLOY / "n8n").glob("*.json"))]


class FakeN8n:
    def __init__(self, workflows):
        self.workflows, self.saved, self.active = workflows, {}, set()

    def __call__(self, method, path, json=None, params=None):
        if method == "GET":
            return {"data": [{"id": "bot", "name": "Bot", "type": "discordBotApi"}]
                    if path == "/credentials" else self.workflows}
        if path.endswith("/activate"):
            self.active.add(path.split("/")[2])
            return {}
        workflow_id = path.split("/")[2] if method == "PUT" else f"new-{len(self.saved)}"
        self.saved[workflow_id] = json
        return {"id": workflow_id}


class SyncTests(unittest.TestCase):
    def test_updates_existing_and_activates_only_new_workflows(self):
        n8n = FakeN8n([{"id": "old", "name": TEMPLATES[0]["name"]}])
        sync(n8n, copy.deepcopy(TEMPLATES))
        self.assertEqual(n8n.saved["old"]["name"], TEMPLATES[0]["name"])
        self.assertEqual(len(n8n.saved), len(TEMPLATES))
        self.assertEqual(n8n.active, set(n8n.saved) - {"old"})

    def test_renamed_workflow_is_updated_in_place(self):
        template = {**copy.deepcopy(TEMPLATES[0]), "name": "New name", "renamedFrom": "Old name"}
        n8n = FakeN8n([{"id": "old", "name": "Old name"}])
        sync(n8n, [template])
        self.assertEqual({key: body["name"] for key, body in n8n.saved.items()}, {"old": "New name"})
        both = FakeN8n([{"id": "old", "name": "Old name"}, {"id": "new", "name": "New name"}])
        with self.assertRaisesRegex(RuntimeError, "keep one"):
            sync(both, [template])

    def test_channel_override_redirects_every_message_without_pings_or_schedules(self):
        n8n = FakeN8n([])
        sync(n8n, copy.deepcopy(TEMPLATES), "http://app:8000", "123")
        nodes = [node for body in n8n.saved.values() for node in body["nodes"]]
        discord = [node for node in nodes if node["type"].endswith(".discord")]
        self.assertEqual({node["parameters"]["channelId"]["value"] for node in discord}, {"123"})
        self.assertFalse([node for node in discord if re.search("<@&", node["parameters"]["content"])])
        self.assertEqual(n8n.active, set())

    def test_duplicate_names_stop_before_any_write(self):
        n8n = FakeN8n([{"id": i, "name": TEMPLATES[-1]["name"]} for i in "ab"])
        with self.assertRaisesRegex(RuntimeError, "keep one"):
            sync(n8n, copy.deepcopy(TEMPLATES))
        self.assertEqual(n8n.saved, {})


if __name__ == "__main__":
    unittest.main()
