import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest.mock import patch, MagicMock
from agent.budget_manager import BudgetManager
from agent.config import config
from agent.image_engine import ImageEngine
from agent.generator import ContentGenerator
from agent.runtime import execution_mode


def response(value):
    result = MagicMock()
    result.__enter__.return_value = result
    result.read.return_value = json.dumps(value).encode()
    return result


class TestProviderContracts(unittest.TestCase):
    def test_pov_uses_exact_documented_route_without_faces(self):
        engine = ImageEngine(api_key="dummy")
        with patch("agent.image_engine.urllib.request.urlopen", return_value=response({"code": 422, "data": {}})) as request:
            image, _, error = engine.generate_image("a chair", is_selfie=False, dry_run=False)
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload["model"], "gpt-image-2-6/sunburst-text-to-image")
        self.assertNotIn("input_urls", payload["input"])
        self.assertEqual(payload["input"]["resolution"], "1K")
        self.assertEqual(payload["input"]["quality"], "medium")
        self.assertEqual(payload["input"]["background"], "opaque")
        self.assertIsNone(image)
        self.assertEqual(engine.last_outcome, "rejected")

    def test_selfie_uses_exact_documented_i2i_route(self):
        engine = ImageEngine(api_key="dummy")
        with patch("agent.image_engine.get_or_upload_master_reference", side_effect=["https://example.com/a1", "https://example.com/c5"]), \
             patch("agent.image_engine.urllib.request.urlopen", return_value=response({"code": 422, "data": {}})) as request:
            image, _, error = engine.generate_image("morning selfie", is_selfie=True, dry_run=False)
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload["model"], "gpt-image-2-6/sunburst-image-to-image")
        self.assertEqual(payload["input"]["input_urls"], ["https://example.com/a1", "https://example.com/c5"])
        self.assertEqual(payload["input"]["resolution"], "1K")
        self.assertEqual(payload["input"]["quality"], "medium")
        self.assertEqual(payload["input"]["background"], "opaque")
        self.assertIsNone(image)
        self.assertEqual(engine.last_outcome, "rejected")

    def test_missing_reference_blocks_selfie_before_task_creation(self):
        engine = ImageEngine(api_key="dummy")
        with patch("agent.image_engine.get_or_upload_master_reference", side_effect=["https://example.com/a", None]), patch("agent.image_engine.urllib.request.urlopen") as request:
            image, _, error = engine.generate_image("selfie", is_selfie=True, dry_run=False)
        self.assertIsNone(image)
        self.assertIn("references", error)
        request.assert_not_called()

    def test_completed_image_billed_even_without_download_url(self):
        engine = ImageEngine(api_key="dummy")
        engine.reservation_id = "hold"
        replies = [response({"code": 200, "data": {"taskId": "task"}}), response({"code": 200, "data": {"state": "success", "resultJson": "{}"}})]
        with patch("agent.image_engine.urllib.request.urlopen", side_effect=replies), patch("agent.image_engine.time.sleep"), patch("agent.budget_manager.budget_manager.mark_submitted"), patch("agent.budget_manager.budget_manager.reconcile") as bill:
            image, _, error = engine.generate_image("chair", is_selfie=False, dry_run=False)
        self.assertIsNone(image)
        bill.assert_called_once()
        self.assertEqual(engine.last_task_id, "task")
        self.assertEqual(engine.last_outcome, "completed")

    def test_truncated_text_is_not_published_but_usage_survives(self):
        generator = ContentGenerator()
        generator.openrouter_key = "dummy"
        body = {"id": "request1", "choices": [{"message": {"content": "cut off"}, "finish_reason": "length"}], "usage": {"cost": .01, "completion_tokens": 700}}
        with patch("agent.generator.urllib.request.urlopen", return_value=response(body)):
            self.assertIsNone(generator._query_openrouter("model", "system", "user", 100))
        self.assertEqual(generator.last_usage["cost"], .01)
        self.assertEqual(generator.last_usage["request_id"], "request1")

    def test_deepseek_fallback_bounds_reasoning_effort(self):
        generator = ContentGenerator()
        generator.openrouter_key = "dummy"
        body = {"id": "req-ds", "choices": [{"message": {"content": "quiet reply"}, "finish_reason": "stop"}], "usage": {"cost": .0002, "prompt_tokens": 50, "completion_tokens": 12}}
        with patch("agent.generator.urllib.request.urlopen", return_value=response(body)) as request:
            text = generator._query_openrouter("deepseek-v4.1-flash", "system", "user", 150)
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(text, "quiet reply")
        self.assertEqual(payload.get("reasoning"), {"effort": "low"})

    def test_publish_image_post_fails_closed_when_blob_upload_fails(self):
        from agent.bsky_client import BlueskyClient
        client = BlueskyClient()
        with patch.object(client, "upload_image_blob", return_value=None), \
             patch.object(client, "publish_text_post") as text_fallback:
            res = client.publish_image_post("caption written for image", b"bytes", alt_text="scene")
        self.assertEqual(res, {})
        text_fallback.assert_not_called()

    def test_reconcile_pending_kie_reservations_settles_verified_and_preserves_uncertain(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.object(config, "max_images_per_day", 3), \
             patch.object(config, "allow_images", True), \
             execution_mode("live"):
            budget = BudgetManager(Path(td) / "budget.json")
            res_ok = budget.reserve(0.045, action_type="image_generation", provider="kie.ai")
            res_fail = budget.reserve(0.045, action_type="image_generation", provider="kie.ai")
            res_pending = budget.reserve(0.045, action_type="image_generation", provider="kie.ai")
            budget.mark_submitted(res_ok, "task_ok")
            budget.mark_submitted(res_fail, "task_fail")
            budget.mark_submitted(res_pending, "task_pending")

            # Backdate completed hold to an earlier Seoul day so settling it does not burn today's image quota
            data = budget._load_ledger()
            data["active_reservations"][res_ok]["timestamp"] = "2000-01-01T00:00:00+00:00"
            budget._save_ledger(data)

            # 3 pending image holds saturate MAX_IMAGES_PER_DAY=3
            self.assertFalse(budget.can_generate_image()[0])

            engine = ImageEngine(api_key="dummy")
            # Offline/dry-run modes must never hit the network or alter holds
            with patch("agent.image_engine.urllib.request.urlopen") as req_dry:
                counts_dry = engine.reconcile_pending_image_reservations(budget, dry_run=True)
            req_dry.assert_not_called()
            self.assertEqual(len(budget.get_active_reservations()), 3)
            self.assertEqual(sum(counts_dry.values()), 0)

            with execution_mode("offline"), patch("agent.image_engine.urllib.request.urlopen") as req_off:
                counts_off = engine.reconcile_pending_image_reservations(budget, dry_run=False)
            req_off.assert_not_called()
            self.assertEqual(len(budget.get_active_reservations()), 3)
            self.assertEqual(sum(counts_off.values()), 0)

            def fake_urlopen(req, timeout=15):
                url = req.full_url
                if "task_ok" in url:
                    return response({"code": 200, "data": {"taskId": "task_ok", "state": "success", "status": None, "successFlag": 1}})
                if "task_fail" in url:
                    return response({"code": 200, "data": {"taskId": "task_fail", "state": "fail", "failMsg": "blocked"}})
                if "task_pending" in url:
                    return response({"code": 200, "data": {"taskId": "task_pending", "state": "generating"}})
                raise AssertionError(f"Unexpected task URL: {url}")

            with patch("agent.image_engine.urllib.request.urlopen", side_effect=fake_urlopen):
                counts = engine.reconcile_pending_image_reservations(budget, dry_run=False)

            self.assertEqual(counts, {"completed": 1, "failed": 1, "pending": 1, "missing_task_id": 0, "unknown": 0})
            active = budget.get_active_reservations()
            self.assertEqual(list(active.keys()), [res_pending])
            self.assertEqual(budget.get_summary()["daily_images_count"], 0)
            self.assertAlmostEqual(budget.get_summary()["daily_spend_usd"], 0.045, places=4)
            history_ids = {h.get("request_id"): h.get("cost_usd") for h in budget._load_ledger()["history"]}
            self.assertEqual(history_ids.get("task_ok"), 0.045)
            self.assertEqual(history_ids.get("task_fail"), 0.0)
            self.assertTrue(budget.can_generate_image()[0])

            # Network error and empty request_id must fail closed and retain active holds
            res_err = budget.reserve(0.045, action_type="image_generation", provider="kie.ai")
            res_empty = budget.reserve(0.045, action_type="image_generation", provider="kie.ai")
            budget.mark_submitted(res_err, "task_err")
            budget.mark_submitted(res_empty, "")

            def err_urlopen(req, timeout=15):
                if "task_err" in req.full_url:
                    raise urllib.error.URLError("timeout")
                if "task_pending" in req.full_url:
                    return response({"code": 200, "data": {"taskId": "task_pending", "state": "generating"}})
                raise AssertionError(f"Unexpected task URL: {req.full_url}")

            with patch("agent.image_engine.urllib.request.urlopen", side_effect=err_urlopen) as mocked_req:
                counts_err = engine.reconcile_pending_image_reservations(budget, dry_run=False)

            self.assertEqual(counts_err, {"completed": 0, "failed": 0, "pending": 1, "missing_task_id": 1, "unknown": 1})
            for req_call in mocked_req.call_args_list:
                self.assertIn("taskId=task_", req_call.args[0].full_url)
            active_after = budget.get_active_reservations()
            self.assertIn(res_pending, active_after)
            self.assertIn(res_err, active_after)
            self.assertIn(res_empty, active_after)
