"""Accept only structured output of a successful PR creation tool."""

import json
import re
from typing import Optional

from .pr_scope import parse_pull_request
from .tool_targets import tool_name


_CREATE = re.compile(
    r"(?:(?:mcp__)?(?:github|ado|azure[-_]?devops)(?:__|[./]))?"
    r"((?:repo_)?create_pull_request|createpullrequest|pull_request_write)"
)


def created_pr(payload: dict) -> Optional[str]:
    """Return the actual web URL. Never search arguments or free text for PR links."""
    if not isinstance(payload, dict) or payload.get("error") or payload.get("isError") or payload.get("is_error"):
        return None
    name = tool_name(payload)
    match = _CREATE.fullmatch(name) if len(name) <= 128 else None
    if not match:
        return None
    args = payload.get("toolArgs", payload.get("tool_input", {}))
    if isinstance(args, str):
        if len(args) > 64_000:
            return None
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return None
    if not isinstance(args, dict) or args.get("dry_run") or args.get("dryRun"):
        return None
    actions = [args[k] for k in ("action", "method", "operation") if k in args]
    if (not actions and match[1] == "pull_request_write") or any(a != "create" for a in actions):
        return None

    result = payload.get("toolResult", payload.get("tool_response"))
    if not isinstance(result, dict):
        return None
    item = result.get("structuredContent", result.get("structured_content", result.get("result", result)))
    if not isinstance(item, dict):
        return None
    success = False
    for record in (result, item):
        if (record.get("error") or record.get("errors") or record.get("dry_run") or record.get("dryRun")
                or record.get("status") in ("failed", "failure", "error", "cancelled", "canceled")):
            return None
        if any(record[k] != "create" for k in ("action", "operation") if k in record):
            return None
        for key, expected in (("resultType", "success"), ("result_type", "success"),
                              ("success", True), ("isError", False), ("is_error", False)):
            if key in record:
                if type(record[key]) is not type(expected) or record[key] != expected:
                    return None
                success = True
    if not success:
        return None
    links = [item[k] for k in ("html_url", "htmlUrl", "webUrl", "web_url") if k in item]
    web = item.get("_links")
    if isinstance(web, dict) and isinstance(web.get("web"), dict):
        links.append(web["web"].get("href"))
    url = links[0] if links else item.get("url")
    if not isinstance(url, str) or len(url) > 2048 or any(link != url for link in links):
        return None
    repo, number = parse_pull_request(url)
    if not repo or any(type(item[k]) not in (int, str) or item[k] not in (number, str(number))
                       for k in ("number", "pullRequestId") if k in item):
        return None
    return url
