"""Create or overwrite the n8n workflows from the templates next to this script."""

import json
import os
import re
import sys
from pathlib import Path

import requests

TEMPLATES = Path(__file__).parent / "n8n"


def prepare(workflow, credentials, base_url=None, channel=None):
    """Return the API body for a template, adapted to the target n8n."""
    for node in workflow["nodes"]:
        parameters = node["parameters"]
        if node["name"] == "Settings" and base_url:
            for value in parameters["assignments"]["assignments"]:
                if value["name"] == "base_url":
                    value["value"] = base_url
        if "discordBotApi" in node.get("credentials", {}):
            wanted = node["credentials"]["discordBotApi"]["name"]
            matches = [c for c in credentials if c["type"] == "discordBotApi"]
            if len(matches) > 1:
                matches = [c for c in matches if c["name"] == wanted]
            if len(matches) != 1:
                raise RuntimeError(f"n8n needs exactly one Discord bot credential named '{wanted}'.")
            node["credentials"]["discordBotApi"] = {"id": matches[0]["id"], "name": matches[0]["name"]}
            if channel:
                parameters["channelId"] = {"__rl": True, "value": channel, "mode": "id"}
                parameters["content"] = re.sub(r"<@&\d+>\s*", "", parameters["content"])
    return {key: workflow[key] for key in ("name", "nodes", "connections", "settings")}


def sync(request, templates, base_url=None, channel=None):
    """Upsert by name, or by a template's renamedFrom until n8n has the new name.

    Existing workflows keep their on/off state; new ones start unless a test channel is set.
    """
    def listing(path):
        items, cursor = [], None
        while True:
            page = request("GET", path, params={"limit": 100, **({"cursor": cursor} if cursor else {})})
            items += page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return items

    credentials = listing("/credentials")
    existing = {}
    for item in listing("/workflows"):
        if not item.get("isArchived"):
            existing.setdefault(item["name"], []).append(item["id"])
    plan = []
    for template in templates:
        ids = existing.get(template["name"], []) + existing.get(template.get("renamedFrom"), [])
        if len(ids) > 1:
            raise RuntimeError(f"n8n has {len(ids)} workflows for '{template['name']}'; keep one.")
        plan.append((ids[0] if ids else None, prepare(template, credentials, base_url, channel)))
    for workflow_id, body in plan:
        if workflow_id:
            request("PUT", f"/workflows/{workflow_id}", json=body)
        else:
            workflow_id = request("POST", "/workflows", json=body)["id"]
            if not channel:
                request("POST", f"/workflows/{workflow_id}/activate")
        print(f"synced {body['name']} ({workflow_id})", flush=True)


def main():
    url = os.environ["N8N_URL"].rstrip("/") + "/api/v1"
    channel = os.environ.get("DISCORD_CHANNEL_OVERRIDE")
    if channel == "":
        sys.exit("DISCORD_CHANNEL_OVERRIDE is empty; refusing to use the live channels.")
    session = requests.Session()
    session.headers["X-N8N-API-KEY"] = os.environ["N8N_API_KEY"]

    def request(method, path, **kwargs):
        response = session.request(method, url + path, timeout=30, **kwargs)
        if not response.ok:
            raise RuntimeError(f"{method} {path}: HTTP {response.status_code} {response.text[:300]}")
        return response.json()

    templates = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(TEMPLATES.glob("*.json"))]
    sync(request, templates, os.environ.get("HOME_ENERGY_URL"), channel)


if __name__ == "__main__":
    main()
