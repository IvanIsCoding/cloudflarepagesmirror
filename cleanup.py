"""Review or remove deployments superseded by this verified Pages upload."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

PROJECT = "ivaniscoding"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def cleanup(receipt, delete):
    records = [json.loads(line) for line in receipt.read_text().splitlines() if line.strip()]
    upload, = [row for row in records if row.get("type") == "pages-deploy-detailed"]
    if (upload["pages_project"], upload["environment"],
        upload["deployment_trigger"]["metadata"]["commit_hash"]) != (
            PROJECT, "production", os.environ["GITHUB_SHA"]):
        raise ValueError("Unexpected upload receipt")
    expected = str(UUID(upload["deployment_id"]))
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    if not re.fullmatch("[0-9a-f]{32}", account):
        raise ValueError("Invalid account ID")
    base = f"https://api.cloudflare.com/client/v4/accounts/{account}/pages/projects/{PROJECT}"
    client = build_opener(NoRedirect())

    def api(path="", method="GET"):
        request = Request(base + path, method=method, headers={
            "Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"]})
        with client.open(request, timeout=30) as response:
            data = json.load(response)
        if data["success"] is not True:
            raise ValueError(f"Cloudflare {method} request failed")
        return data["result"]

    def verify_active():
        project = api()
        active = project["canonical_deployment"]
        if (project["name"], project["subdomain"], project["production_branch"],
            active["id"], active["environment"], active["latest_stage"]["name"],
            active["latest_stage"]["status"]) != (
                PROJECT, PROJECT + ".pages.dev", "main", expected, "production", "deploy", "success"):
            raise ValueError("Active production deployment differs from verified upload")
        return active["created_on"]

    def timestamp(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    uploaded = timestamp(verify_active())
    seen = set()
    page = 1
    while True:
        batch = api(f"/deployments?page={page}&per_page=25")
        if not batch:
            break
        for row in batch:
            deployment = str(UUID(row["id"]))
            if deployment in seen or (deployment != expected and timestamp(row["created_on"]) >= uploaded):
                raise ValueError("Deployment listing changed or contains a newer deployment")
            seen.add(deployment)
        if len(batch) < 25:
            break
        page += 1
    if expected not in seen:
        raise ValueError("Verified upload missing from deployment list")
    for stale in sorted(seen - {expected}):
        print("Delete" if delete else "Would delete", stale, flush=True)
        if delete:
            verify_active()
            api("/deployments/" + stale + "?force=true", "DELETE")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--delete", action="store_true")
    args = parser.parse_args()
    cleanup(args.receipt, args.delete)
