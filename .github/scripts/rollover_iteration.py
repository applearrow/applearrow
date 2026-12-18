#!/usr/bin/env python3
"""Move unfinished GitHub Project v2 items from completed iterations to the current iteration."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

GRAPHQL_URL = "https://api.github.com/graphql"

PROJECT_QUERY = """
query($owner: String!, $number: Int!) {
  user(login: $owner) {
    projectV2(number: $number) {
      id
      title
      public
      fields(first: 50) {
        nodes {
          __typename
          ... on ProjectV2FieldCommon {
            name
          }
          ... on ProjectV2IterationField {
            id
            name
            configuration {
              iterations {
                id
                title
                startDate
                duration
              }
              completedIterations {
                id
                title
                startDate
                duration
              }
            }
          }
        }
      }
    }
  }
}
"""

ITEMS_QUERY = """
query($projectId: ID!, $cursor: String, $iterationFieldName: String!, $statusFieldName: String!) {
  node(id: $projectId) {
    ... on ProjectV2 {
      items(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          type
          isArchived
          content {
            __typename
            ... on Issue {
              title
              number
              url
              repository {
                isPrivate
              }
            }
            ... on PullRequest {
              title
              number
              url
              repository {
                isPrivate
              }
            }
            ... on DraftIssue {
              title
            }
          }
          iterationValue: fieldValueByName(name: $iterationFieldName) {
            __typename
            ... on ProjectV2ItemFieldIterationValue {
              iterationId
              title
              startDate
              duration
            }
          }
          statusValue: fieldValueByName(name: $statusFieldName) {
            __typename
            ... on ProjectV2ItemFieldSingleSelectValue {
              name
            }
          }
        }
      }
    }
  }
}
"""

UPDATE_ITERATION_MUTATION = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $iterationId: String!) {
  updateProjectV2ItemFieldValue(
    input: {
      projectId: $projectId
      itemId: $itemId
      fieldId: $fieldId
      value: { iterationId: $iterationId }
    }
  ) {
    projectV2Item {
      id
    }
  }
}
"""


def graphql(token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = urllib.request.Request(
        GRAPHQL_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "applearrow-project-iteration-rollover",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API HTTP {exc.code}: {error_body}") from exc

    if body.get("errors"):
        raise RuntimeError(f"GitHub GraphQL errors: {json.dumps(body['errors'])}")
    return body["data"]


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def find_iterations(
    config: dict[str, Any], today: dt.date
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    """Return (current_iteration, completed_iterations_by_id)."""
    current: dict[str, Any] | None = None
    completed: dict[str, dict[str, Any]] = {}

    for it in config.get("completedIterations", []):
        completed[it["id"]] = it

    for it in config.get("iterations", []):
        start = dt.date.fromisoformat(it["startDate"])
        end = start + dt.timedelta(days=int(it["duration"]))
        if start <= today < end:
            current = it
        elif end <= today:
            completed[it["id"]] = it

    return current, completed


def format_iteration(it: dict[str, Any]) -> str:
    """Format an iteration summary for diagnostic logs."""
    return f"{it.get('title')} ({it.get('startDate')}, {it.get('duration')}d, id={it.get('id')})"


def is_past_iteration(
    iteration_value: dict[str, Any],
    current_it: dict[str, Any],
    completed_by_id: dict[str, dict[str, Any]],
    today: dt.date,
) -> bool:
    """Return True if the item's iteration precedes the current iteration or has ended."""
    item_iteration_id = iteration_value.get("iterationId")
    if not item_iteration_id or item_iteration_id == current_it["id"]:
        return False
    if item_iteration_id in completed_by_id:
        return True

    start_date_str = iteration_value.get("startDate")
    if not start_date_str:
        return False

    item_start = dt.date.fromisoformat(start_date_str)
    current_start = dt.date.fromisoformat(current_it["startDate"])
    if item_start < current_start:
        return True

    if iteration_value.get("duration") is not None:
        item_end = item_start + dt.timedelta(days=int(iteration_value["duration"]))
        if item_end <= today:
            return True

    return False


def fetch_all_items(
    token: str,
    project_id: str,
    iteration_field_name: str,
    status_field_name: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        data = graphql(
            token,
            ITEMS_QUERY,
            {
                "projectId": project_id,
                "cursor": cursor,
                "iterationFieldName": iteration_field_name,
                "statusFieldName": status_field_name,
            },
        )
        conn = data["node"]["items"]
        items.extend(conn["nodes"])
        page_info = conn["pageInfo"]
        if not page_info["hasNextPage"]:
            break
        cursor = page_info["endCursor"]
    return items


def write_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("Error: GH_TOKEN environment variable is required.", file=sys.stderr)
        return 1

    owner = os.environ.get("PROJECT_OWNER", "applearrow")
    project_number = int(os.environ.get("PROJECT_NUMBER", "1"))
    iteration_field_name = os.environ.get("ITERATION_FIELD_NAME", "Iteration")
    status_field_name = os.environ.get("STATUS_FIELD_NAME", "Status")
    done_statuses = {
        s.strip().lower()
        for s in os.environ.get("DONE_STATUSES", "Done").split(",")
        if s.strip()
    }
    dry_run = parse_bool(os.environ.get("DRY_RUN"), default=False)
    show_private_titles = parse_bool(os.environ.get("SHOW_PRIVATE_TITLES"), default=False)
    today = dt.datetime.now(dt.timezone.utc).date()

    data = graphql(token, PROJECT_QUERY, {"owner": owner, "number": project_number})
    project = (data.get("user") or {}).get("projectV2")
    if not project:
        print(f"Error: Project #{project_number} for user '{owner}' not found.", file=sys.stderr)
        return 1

    project_is_public = bool(project.get("public"))
    field_summaries = [
        f"{f.get('name') or '(unnamed)'} ({f.get('__typename') or 'unknown'})"
        for f in project["fields"]["nodes"]
        if f
    ]
    print("Project fields: " + (", ".join(field_summaries) or "(none)"))

    iteration_field = next(
        (
            f
            for f in project["fields"]["nodes"]
            if f.get("__typename") == "ProjectV2IterationField"
            and f.get("name") == iteration_field_name
        ),
        None,
    )
    if not iteration_field:
        print(
            f"Error: Iteration field '{iteration_field_name}' not found in project '{project['title']}'.",
            file=sys.stderr,
        )
        return 1

    config = iteration_field["configuration"]
    current_it, completed_by_id = find_iterations(config, today)
    print(
        "Config iterations: "
        + (", ".join(format_iteration(it) for it in config.get("iterations", [])) or "(none)")
    )
    print(
        "Config completedIterations: "
        + (
            ", ".join(format_iteration(it) for it in config.get("completedIterations", []))
            or "(none)"
        )
    )
    if not current_it:
        msg = f"No active iteration found for {today.isoformat()} in '{project['title']}'. Nothing to do."
        print(msg)
        write_summary([f"### Iteration Rollover ({project['title']})", msg])
        return 0

    print(
        f"Project: {project['title']} (#{project_number}) | Today (UTC): {today.isoformat()} | "
        f"Current iteration: {current_it['title']} ({current_it['startDate']}, {current_it['duration']}d) | "
        f"Dry run: {dry_run}"
    )

    items = fetch_all_items(token, project["id"], iteration_field_name, status_field_name)
    candidates: list[dict[str, str]] = []
    archived_count = 0
    active_count = 0
    item_types: dict[str, int] = {}
    breakdown: dict[tuple[str, str], int] = {}

    for item in items:
        if item.get("isArchived"):
            archived_count += 1
            continue
        active_count += 1

        item_type = item.get("type") or "UNKNOWN"
        item_types[item_type] = item_types.get(item_type, 0) + 1

        raw_iteration = item.get("iterationValue") or {}
        iteration_value = (
            raw_iteration
            if raw_iteration.get("__typename") == "ProjectV2ItemFieldIterationValue"
            else {}
        )
        raw_status = item.get("statusValue") or {}
        status_value = (
            raw_status
            if raw_status.get("__typename") == "ProjectV2ItemFieldSingleSelectValue"
            else {}
        )

        item_iteration_id: str | None = iteration_value.get("iterationId")
        item_iteration_title: str | None = iteration_value.get("title")
        item_status: str | None = status_value.get("name")

        iteration_label = item_iteration_title or item_iteration_id or "(none)"
        status_label = item_status or "(no status)"
        breakdown[(iteration_label, status_label)] = (
            breakdown.get((iteration_label, status_label), 0) + 1
        )

        if not is_past_iteration(iteration_value, current_it, completed_by_id, today):
            continue

        if item_status and item_status.strip().lower() in done_statuses:
            continue

        content = item.get("content") or {}
        is_private_repo = bool((content.get("repository") or {}).get("isPrivate"))
        if not show_private_titles and (not project_is_public or is_private_repo):
            title = "(private item)"
            url = ""
        else:
            title = content.get("title") or "(untitled)"
            url = content.get("url") or ""
        from_iteration = (
            item_iteration_title
            or (completed_by_id.get(item_iteration_id or "") or {}).get("title")
            or item_iteration_id
            or "(unknown)"
        )
        candidates.append(
            {
                "id": item["id"],
                "title": title,
                "url": url,
                "status": status_label,
                "from_iteration": from_iteration,
            }
        )

    print(f"Scanned {len(items)} item(s) ({active_count} active, {archived_count} archived).")
    if item_types:
        print(
            "Active item types: "
            + ", ".join(f"{t}={count}" for t, count in sorted(item_types.items()))
        )
    redacted_count = item_types.get("REDACTED", 0)
    if redacted_count > 0:
        print(
            f"::warning::Found {redacted_count} REDACTED item(s). "
            "GH_TOKEN likely lacks read access to their private repository, "
            "causing GitHub to hide their Iteration/Status fields."
        )
    if breakdown:
        print("Active items by (iteration, status):")
        for (it_label, st_label), count in sorted(breakdown.items()):
            print(f"  - ({it_label}, {st_label}): {count}")

    if not candidates:
        msg = f"No unfinished items found in completed iterations. Everything is up to date."
        print(msg)
        write_summary([f"### Iteration Rollover ({project['title']})", msg])
        return 0

    mode_label = "[DRY RUN] " if dry_run else ""
    print(f"{mode_label}Moving {len(candidates)} item(s) to '{current_it['title']}':")

    summary_lines = [
        f"### {mode_label}Iteration Rollover — {project['title']}",
        f"Target iteration: **{current_it['title']}** (starts `{current_it['startDate']}`)",
        "",
        "| Item | Status | From | To |",
        "| --- | --- | --- | --- |",
    ]

    for c in candidates:
        print(
            f"  - {c['title']} [Status: {c['status']}] "
            f"({c['from_iteration']} -> {current_it['title']})"
        )
        if not dry_run:
            graphql(
                token,
                UPDATE_ITERATION_MUTATION,
                {
                    "projectId": project["id"],
                    "itemId": c["id"],
                    "fieldId": iteration_field["id"],
                    "iterationId": current_it["id"],
                },
            )
        item_label = f"[{c['title']}]({c['url']})" if c["url"] else c["title"]
        summary_lines.append(
            f"| {item_label} | {c['status']} | {c['from_iteration']} | {current_it['title']} |"
        )

    write_summary(summary_lines)
    print(f"{mode_label}Done ({len(candidates)} item(s) processed).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
