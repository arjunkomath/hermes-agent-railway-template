#!/usr/bin/env python3
"""Retry a failed Railway deployment once.

Runs from GitHub Actions on a schedule. If the newest deployment for the
configured service is FAILED/CRASHED, it redeploys that deployment once.
If that retry also fails, it stops (and fails the workflow run so it is
visible) instead of retrying forever.

Deduplication is stateless: a retry of deployment F produces a newer
deployment R with the same commit hash. If the newest deployment is R and
the immediately previous deployment is F (same commit, also failed, within
the dedupe window), the single automatic retry has already been used.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_URL = "https://backboard.railway.com/graphql/v2"

# Defaults for the Saga Hermes Agent production service. Override with
# repository variables / environment if this workflow is reused elsewhere.
DEFAULT_PROJECT_ID = "3e23bb18-5829-492a-8897-42afc235957c"
DEFAULT_ENVIRONMENT_ID = "bbb1ff6c-7f56-4471-ab5d-26eab4e7c935"
DEFAULT_SERVICE_ID = "075219a5-20a9-4112-9ba8-1ebff1ae6bb6"

FAILED_STATUSES = {"FAILED", "CRASHED"}
IN_PROGRESS_STATUSES = {
    "QUEUED",
    "INITIALIZING",
    "BUILDING",
    "DEPLOYING",
}


def env(name, default=""):
    return os.environ.get(name) or default


def write_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def fail(message):
    print(f"::error::{message}")
    write_summary(f"### Railway auto-retry\n\n**Error:** {message}")
    sys.exit(1)


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def parse_meta(meta):
    if isinstance(meta, str):
        try:
            return json.loads(meta)
        except json.JSONDecodeError:
            return {}
    return meta or {}


def auth_headers():
    project_token = env("RAILWAY_PROJECT_TOKEN")
    if project_token:
        return {"Project-Access-Token": project_token}
    account_token = env("RAILWAY_TOKEN")
    if account_token:
        return {"Authorization": f"Bearer {account_token}"}
    fail("Neither RAILWAY_PROJECT_TOKEN nor RAILWAY_TOKEN secret is set.")


def graphql(query, variables, headers):
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    request = urllib.request.Request(
        API_URL,
        data=body,
        method="POST",
        headers={
            **headers,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "hermes-agent-railway-auto-retry/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise RuntimeError(f"Railway API HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Railway API request failed: {exc.reason}") from exc

    if payload.get("errors"):
        messages = "; ".join(str(e.get("message", e)) for e in payload["errors"])
        raise RuntimeError(f"Railway API GraphQL error: {messages}")
    return payload.get("data") or {}


DEPLOYMENTS_QUERY = """
query LatestDeployments($projectId: String!, $environmentId: String!, $serviceId: String!) {
  deployments(
    first: 10
    input: {
      projectId: $projectId
      environmentId: $environmentId
      serviceId: $serviceId
    }
  ) {
    edges {
      node {
        id
        status
        createdAt
        statusUpdatedAt
        canRedeploy
        meta
      }
    }
  }
}
"""

REDEPLOY_MUTATION = """
mutation RedeployDeployment($id: String!) {
  deploymentRedeploy(id: $id) {
    id
    status
    createdAt
  }
}
"""


def main():
    project_id = env("RAILWAY_PROJECT_ID", DEFAULT_PROJECT_ID)
    environment_id = env("RAILWAY_ENVIRONMENT_ID", DEFAULT_ENVIRONMENT_ID)
    service_id = env("RAILWAY_SERVICE_ID", DEFAULT_SERVICE_ID)
    dry_run = env("DRY_RUN").strip().lower() in {"1", "true", "yes", "on"}
    try:
        dedupe_hours = float(env("DEDUPE_WINDOW_HOURS", "4"))
    except ValueError:
        dedupe_hours = 4.0
    dedupe_seconds = dedupe_hours * 3600

    headers = auth_headers()
    data = graphql(
        DEPLOYMENTS_QUERY,
        {
            "projectId": project_id,
            "environmentId": environment_id,
            "serviceId": service_id,
        },
        headers,
    )

    nodes = [
        edge["node"]
        for edge in ((data.get("deployments") or {}).get("edges") or [])
        if edge and edge.get("node")
    ]
    if not nodes:
        write_summary("### Railway auto-retry\n\nNo deployments found; nothing to do.")
        print("No deployments found; nothing to do.")
        return

    nodes.sort(key=lambda n: parse_time(n["createdAt"]), reverse=True)
    latest = nodes[0]
    previous = nodes[1] if len(nodes) > 1 else None
    latest_meta = parse_meta(latest.get("meta"))
    commit = latest_meta.get("commitHash") or ""
    short_sha = commit[:12] or "unknown"

    summary_lines = [
        "### Railway auto-retry",
        "",
        f"- Newest deployment: `{latest['id']}` — **{latest['status']}** — commit `{short_sha}` — created {latest['createdAt']}",
        f"- Service: `{service_id}` / environment `{environment_id}`",
    ]

    if latest["status"] in IN_PROGRESS_STATUSES:
        summary_lines += ["", "Deployment is still in progress; no action taken."]
        write_summary("\n".join(summary_lines))
        print("\n".join(summary_lines))
        return

    if latest["status"] not in FAILED_STATUSES:
        summary_lines += ["", f"Latest deployment is `{latest['status']}`; no retry needed."]
        write_summary("\n".join(summary_lines))
        print("\n".join(summary_lines))
        return

    # Latest deployment failed. Check whether this is already the automatic
    # retry of an immediately preceding failed deployment of the same commit.
    already_retried = False
    previous_reason = ""
    if previous is not None:
        prev_meta = parse_meta(previous.get("meta"))
        prev_commit = prev_meta.get("commitHash") or ""
        same_commit = bool(commit) and commit == prev_commit
        if same_commit and previous["status"] in FAILED_STATUSES:
            delta = (
                parse_time(latest["createdAt"]) - parse_time(previous["createdAt"])
            ).total_seconds()
            if 0 <= delta <= dedupe_seconds:
                already_retried = True
                previous_reason = (
                    f"previous deployment `{previous['id']}` ({previous['status']}, "
                    f"same commit `{short_sha}`, created {previous['createdAt']})"
                )

    if already_retried:
        message = (
            f"Deployment `{latest['id']}` ({latest['status']}) is already the one automatic "
            f"retry of commit `{short_sha}` — {previous_reason}. Not retrying again; "
            "manual intervention is needed."
        )
        summary_lines += ["", f"**Stopped:** {message}"]
        write_summary("\n".join(summary_lines))
        fail(message)

    if not latest.get("canRedeploy", False):
        message = f"Deployment `{latest['id']}` failed but Railway reports canRedeploy=false."
        summary_lines += ["", f"**Stopped:** {message}"]
        write_summary("\n".join(summary_lines))
        fail(message)

    if dry_run:
        message = (
            f"DRY RUN: would redeploy failed deployment `{latest['id']}` "
            f"(status {latest['status']}, commit `{short_sha}`) once."
        )
        summary_lines += ["", message]
        write_summary("\n".join(summary_lines))
        print(message)
        return

    result = graphql(REDEPLOY_MUTATION, {"id": latest["id"]}, headers)
    new_deployment = result.get("deploymentRedeploy") or {}
    message = (
        f"Triggered one automatic retry for failed deployment `{latest['id']}` "
        f"(commit `{short_sha}`): new deployment `{new_deployment.get('id', 'unknown')}` "
        f"is `{new_deployment.get('status', 'unknown')}`."
    )
    summary_lines += ["", message]
    write_summary("\n".join(summary_lines))
    print(message)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - surface failure in Actions logs
        fail(str(exc))
