"""Offline coverage of the local QR flow, including scanner-only first contact."""

import contextlib
import io
import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from local_learning_runtime import cli, feishu, feishu_connect as connect, feishu_ws
from local_learning_runtime.core import RuntimeErrorBase, Store
from local_learning_runtime.menubar import _feishu_snapshot


URL = "https://open.feishu.cn/page/launcher?code=only-for-qr&createOnly=true"
APP = {"client_id": "cli_demo", "client_secret": "private-test-key",
       "user_info": {"open_id": "ou_scanner", "tenant_brand": "feishu"}}


class FeishuConnectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name))
        self.addCleanup(self.store.close)
        self.home = self.store.home
        self.config = self.home / "feishu.json"
        self.sdk = types.ModuleType("lark_oapi")
        self.sdk.register_app = Mock(side_effect=self.approve)
        for ctx in (patch.dict(sys.modules, {"lark_oapi": self.sdk}),
                    patch.object(connect, "sdk_available", return_value=False),
                    patch.object(feishu, "sdk_available", return_value=True),
                    patch.object(connect, "activate_sdk")):
            ctx.start()
            self.addCleanup(ctx.stop)
        for name in ("ensure_host", "ensure_sdk"):
            ctx = patch.object(connect, name)
            setattr(self, name, ctx.start())
            self.addCleanup(ctx.stop)

    @staticmethod
    def approve(**kwargs):
        kwargs["on_qr_code"]({"url": URL, "expire_in": 3600})
        return APP

    def invoke(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(["--home", str(self.home), "feishu-connect", *args])
        self.assertNotIn(APP["client_secret"], out.getvalue() + err.getvalue())
        self.assertNotIn("ou_scanner", out.getvalue() + err.getvalue())
        return rc, [json.loads(line) for line in out.getvalue().splitlines()]

    def dm(self, owner="ou_scanner", chat="oc_mychat", mid="om_first", text="你好"):
        cfg = feishu.read_config(self.home)
        event = {"header": {"event_type": "im.message.receive_v1", "app_id": "cli_demo", "tenant_key": "org"},
                 "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": owner}},
                           "message": {"chat_id": chat, "message_id": mid, "chat_type": "p2p",
                                       "message_type": "text", "create_time": str(int(time.time() * 1000)),
                                       "content": json.dumps({"text": text})}}}
        return feishu.handle_event(self.store, event, cfg["connection"])

    def test_qr_creates_new_minimal_bot_and_routes_first_dm_once(self):
        rc, events = self.invoke("--approve")
        self.assertEqual(rc, 0)
        self.assertEqual([v["status"] for v in events], ["preparing", "installing", "preparing", "waiting", "connected"])
        self.assertEqual(events[-2]["url"], URL)
        self.assertLessEqual(events[-2]["expires_at"], int(time.time()) + 600)
        options = self.sdk.register_app.call_args.kwargs
        self.assertTrue(options["create_only"])
        self.assertNotIn("app_id", options)
        self.assertEqual(options["addons"], {"preset": False,
                         "scopes": {"tenant": ["im:message.p2p_msg:readonly", "im:message:send_as_bot"]},
                         "events": {"items": {"tenant": ["im.message.receive_v1"]}},
                         "callbacks": {"items": ["card.action.trigger"]}})
        self.ensure_host.assert_called_once_with(self.home)
        self.ensure_sdk.assert_called_once_with(self.home)
        self.assertNotIn(URL, self.config.read_text())
        state = _feishu_snapshot(self.store)
        self.assertTrue(state["awaiting_owner"])
        self.assertFalse(state["paired"])
        self.assertNotIn("ou_scanner", json.dumps(state))
        with self.assertRaises(RuntimeErrorBase):
            feishu.pair_feishu(self.store, True)
        self.assertIsNone(self.dm(owner="ou_another"))
        self.assertIsNone(self.dm(owner="ou_another", text="/pair 12345678"))
        self.assertIn("Codex", self.dm()["text"])
        self.assertIsNone(self.dm())
        self.assertIsNone(self.dm(chat="oc_other", mid="om_2"))
        self.assertTrue(feishu.feishu_status(self.store)["paired"])
        self.assertFalse(feishu.feishu_status(self.store)["awaiting_owner"])
        self.assertEqual([r[0] for r in self.store.db.execute("SELECT text FROM feishu_jobs")], ["你好"])

    def test_approval_existing_configuration_and_concurrent_save(self):
        self.assertEqual(self.invoke()[0], 1)
        self.ensure_sdk.assert_not_called()
        def racing(**kwargs):
            feishu.configure_feishu(self.store, True, "cli_keep", "manual")
            return self.approve(**kwargs)
        self.sdk.register_app.side_effect = racing
        self.assertEqual(self.invoke("--approve")[0], 1)
        self.assertEqual(feishu.read_config(self.home)["app_id"], "cli_keep")
        self.assertEqual(self.invoke("--approve")[0], 1)
        self.sdk.register_app.assert_called_once()
        self.ensure_host.assert_not_called()

    def test_invalid_url_cancellation_expiry_and_redacted_failures(self):
        for url in ("https://open.feishu.cn.evil.test/", "http://open.feishu.cn/", "https://open.feishu.cn:81/",
                    "https://someone@open.feishu.cn/", "https://open.feishu.cn/?device_code=do-not-display"):
            with self.subTest(url=url):
                self.sdk.register_app.side_effect = lambda **kw: kw["on_qr_code"]({"url": url, "expire_in": 60})
                rc, events = self.invoke("--approve")
                self.assertEqual(rc, 1)
                self.assertFalse(any("url" in e for e in events))
        for code in ("access_denied", "expired_token", "other"):
            error = RuntimeError(APP["client_secret"])
            error.code = code
            self.sdk.register_app.side_effect = error
            rc, events = self.invoke("--approve")
            self.assertEqual(rc, 1)
            self.assertEqual(events[-1]["status"], "error")
        self.ensure_host.assert_not_called()
        self.assertFalse(self.config.exists())

    def test_missing_scanner_uses_existing_manual_pairing_only(self):
        self.assertFalse(feishu.save_registration(self.store, dict(APP, user_info={})))
        self.assertIsNone(self.dm())
        ticket = feishu.pair_feishu(self.store, True)
        self.assertIn("配对成功", self.dm(text="/pair " + ticket["code"])["text"])

    def test_pending_scanner_can_be_revoked_and_paused(self):
        self.invoke("--approve")
        feishu.configure_feishu(self.store, True, enabled=False)
        self.assertIsNone(self.dm())
        feishu.configure_feishu(self.store, True, enabled=True)
        feishu.unpair_feishu(self.store, True)
        self.assertIsNone(self.dm())
        self.assertNotIn("pending_owner", feishu.read_config(self.home))

    def test_install_command_is_local_and_restarts_an_enabled_host(self):
        self.invoke("--approve")
        self.ensure_host.reset_mock()
        self.ensure_sdk.reset_mock()
        with self.assertRaises(RuntimeErrorBase):
            connect.install(self.home, False)
        self.ensure_sdk.assert_not_called()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = cli.main(["--home", str(self.home), "feishu-install-sdk", "--approve"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out.getvalue())["sdk_available"])
        self.ensure_host.assert_called_once_with(self.home)
        self.ensure_sdk.assert_called_once_with(self.home)

    def test_welcome_goes_only_to_scanner_and_first_chat_must_match(self):
        self.invoke("--approve")
        cfg = feishu.read_config(self.home)
        client = Mock()
        create = client.im.v1.message.create
        create.return_value.success.return_value = True
        create.return_value.data.chat_id = "oc_mychat"
        # Fake the SDK builders only. The worker must not need a user credential or pair code.
        builders = types.ModuleType("lark_oapi.api.im.v1")
        builders.CreateMessageRequest = Mock()
        builders.CreateMessageRequestBody = Mock()
        with patch.dict(sys.modules, {builders.__name__: builders}):
            self.assertTrue(feishu_ws._welcome(self.store, client, cfg["connection"]))
            self.assertTrue(feishu_ws._welcome(self.store, client, cfg["connection"]))
        create.assert_called_once()
        builders.CreateMessageRequestBody.builder.return_value.receive_id.assert_called_once_with("ou_scanner")
        self.assertIsNone(self.dm(chat="oc_other"))
        self.assertIn("Codex", self.dm()["text"])
