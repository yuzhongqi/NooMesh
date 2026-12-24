import json
import unittest

from local_learning_runtime.pr_event import created_pr


class CreationEventTests(unittest.TestCase):
    url = "https://github.com/owner/project/pull/17"

    def test_codex_create_result_and_mcp_write(self):
        event = {"tool_name": "functions.mcp__github__create_pull_request",
                 "tool_response": {"isError": False, "structuredContent": {
                     "number": 17, "html_url": self.url, "url": "https://api.github.com/repos/owner/project/pulls/17"}}}
        self.assertEqual(created_pr(event), self.url)
        event["tool_name"] = "mcp__github__pull_request_write"
        self.assertIsNone(created_pr(event))
        for mode in ("action", "method"):
            self.assertEqual(created_pr(dict(event, tool_input={mode: "create"})), self.url)
        for args in ({"method": "update"}, {"action": "create", "method": "merge"}, "{bad", "x" * 65000):
            self.assertIsNone(created_pr(dict(event, tool_input=args)))

    def test_copilot_azure_web_link(self):
        url = "https://dev.azure.com/team/app/_git/mobile/pullrequest/12"
        event = {"toolName": "mcp__azure_devops__repo_create_pull_request", "toolArgs": json.dumps({"title": "Review"}),
                 "toolResult": {"resultType": "success", "result": {"pullRequestId": 12, "_links": {"web": {"href": url}}}}}
        self.assertEqual(created_pr(event), url)
        self.assertEqual(created_pr(dict(event, toolResult={"resultType": "success", "webUrl": url})), url)

    def test_reject_unreliable_results_and_unrelated_tools(self):
        valid = {"result_type": "success", "html_url": self.url}
        event = {"tool_name": "create_pull_request", "tool_input": {"url": self.url}, "tool_response": valid}
        self.assertEqual(created_pr(event), self.url)
        for name in ("exec_command", "get_pull_request", "update_pull_request", "recreate_pull_request",
                     "mcp__unknown__create_pull_request", "attach_pull_request"):
            self.assertIsNone(created_pr(dict(event, tool_name=name)))
        for bad in (self.url, None, {}, {"html_url": self.url}, {"resultType": "success", "textResultForLlm": self.url},
                    {"isError": False, "content": [{"type": "text", "text": self.url}]},
                    dict(valid, isError=True), dict(valid, success=False), dict(valid, result_type="failure"),
                    dict(valid, action="update"), dict(valid, dryRun=True),
                    dict(valid, error="denied"), dict(valid, number=9), dict(valid, html_url="x" * 2049),
                    dict(valid, html_url="https://github.com/owner/project/issues/17"),
                    dict(valid, webUrl=self.url + "1"), dict(valid, result={"isError": True, "html_url": self.url})):
            self.assertIsNone(created_pr(dict(event, tool_response=bad)))
