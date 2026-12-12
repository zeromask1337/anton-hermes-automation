"""Unit tests for the jev-router plugin (stdlib unittest only, zero extra deps).

The plugin directory name contains a hyphen, so it is loaded under a safe package
name (``jev_router``) through ``importlib``; relative imports then resolve normally.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "jev-router"

# gate.py computes STATE_DIR at import time, so HERMES_HOME must exist first.
_HERMES_HOME = tempfile.mkdtemp(prefix="jev-test-home-")
os.environ["HERMES_HOME"] = _HERMES_HOME

_spec = importlib.util.spec_from_file_location(
    "jev_router", PLUGIN_DIR / "__init__.py",
    submodule_search_locations=[str(PLUGIN_DIR)],
)
plugin = importlib.util.module_from_spec(_spec)
sys.modules["jev_router"] = plugin
_spec.loader.exec_module(plugin)

from jev_router import buttons, fastpath, gate, history, jev, prefs, queries, status  # noqa: E402


def _noop_typing(_sender: str):
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        yield None

    return _ctx()


def _reset_gate() -> None:
    gate.STATE_DIR.mkdir(parents=True, exist_ok=True)
    for path in (gate.STATE_FILE, gate.AUDIT_FILE):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    gate._turns.clear()
    gate._edit_waits.clear()
    gate._undos.clear()
    gate._ambiguities.clear()


def _teardown_home() -> None:
    shutil.rmtree(_HERMES_HOME, ignore_errors=True)


# --------------------------------------------------------------------------- jev


class JevWriteCutoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "test-key"})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()

    def _answers(self, write_p: float) -> dict:
        return {
            "model": "jev-test-model",
            "answers": {
                "is_prompt_injection": {"noul": 0.05},
                "pending_action": {"choice": "unrelated",
                                   "probabilities": {"unrelated": 0.9}},
                "fast_read": {"choice": "bitrix_tasks",
                              "probabilities": {"bitrix_tasks": 0.93}},
                "has_qualifier": {"noul": 0.05},
                "is_write": {"noul": write_p},
                "domain": {"choice": "tasks", "probabilities": {"tasks": 0.88}},
                "include_tasks": {"noul": 0.9},
                "include_crm": {"noul": 0.2},
                "include_mail": {"noul": 0.8},
                "include_meetings": {"noul": 0.1},
            },
        }

    def test_write_cutoff_constant(self) -> None:
        self.assertEqual(jev.WRITE_CUTOFF, 0.65)

    def test_read_at_half_passes(self) -> None:
        with mock.patch.object(jev, "_post", return_value=self._answers(0.50)):
            decision = jev.decide("покажи задачи", None, [])
        self.assertEqual(decision.fast_read, "bitrix_tasks")
        self.assertAlmostEqual(decision.fast_read_p, 0.93)

    def test_write_at_cutoff_blocks_fast_read(self) -> None:
        with mock.patch.object(jev, "_post", return_value=self._answers(0.65)):
            decision = jev.decide("покажи задачи", None, [])
        self.assertEqual(decision.fast_read, "none")
        self.assertEqual(decision.fast_read_p, 0.0)

    def test_four_digest_nouls(self) -> None:
        questions = jev._questions()
        for name in ("include_tasks", "include_crm", "include_mail", "include_meetings"):
            self.assertEqual(questions[name]["type"], "noul", name)
        with mock.patch.object(jev, "_post", return_value=self._answers(0.1)):
            decision = jev.decide("дайджест", None, [])
        self.assertAlmostEqual(decision.include_tasks_p, 0.9)
        self.assertAlmostEqual(decision.include_crm_p, 0.2)
        self.assertAlmostEqual(decision.include_mail_p, 0.8)
        self.assertAlmostEqual(decision.include_meetings_p, 0.1)

    def test_latency_and_model_reported(self) -> None:
        with mock.patch.object(jev, "_post", return_value=self._answers(0.1)):
            decision = jev.decide("покажи задачи", None, [])
        self.assertEqual(decision.model, "jev-test-model")
        self.assertGreaterEqual(decision.latency_ms, 0)
        self.assertEqual(decision.error, "")

    def test_fail_open_without_key(self) -> None:
        with mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": ""}):
            decision = jev.decide("покажи задачи", None, [])
        self.assertEqual(decision.domain, "chat")
        self.assertEqual(decision.fast_read, "none")
        self.assertIn("OPENCODE_GO_API_KEY", decision.error)

    def test_fail_open_on_transport_error(self) -> None:
        with mock.patch.object(jev, "_post", side_effect=OSError("boom")):
            decision = jev.decide("покажи задачи", None, [])
        self.assertEqual(decision.domain, "chat")
        self.assertEqual(decision.fast_read, "none")
        self.assertEqual(decision.error, "boom")


# -------------------------------------------------------------------------- gate


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        gate.STATE_DIR.mkdir(parents=True, exist_ok=True)
        for path in (gate.STATE_FILE, gate.AUDIT_FILE):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def test_ttl_is_five_minutes(self) -> None:
        self.assertEqual(gate.PENDING_TTL_SECS, 300)
        self.assertEqual(gate.ttl_hint(), "⏱ 5 мин. на подтверждение")

    def test_multi_pending_cards_and_legacy_migration(self) -> None:
        op = {"tool": "mcp__bitrix24__bx24_tasks", "args": {}, "label": "tasks.add"}
        gate.save_pending("u1", "aaa", "first", op, "sess")
        gate.save_pending("u1", "bbb", "second", op, "sess")
        self.assertEqual(gate.get_pending("u1")["card_id"], "bbb")
        claimed, reason = gate.claim_by_card("bbb", "u1")
        self.assertIsNone(reason)
        self.assertEqual(claimed["card_id"], "bbb")
        self.assertEqual(gate.get_pending("u1")["card_id"], "aaa")

        # Legacy shape: one bare dict per sender.
        gate.STATE_FILE.write_text(json.dumps({
            "u2": {"card_id": "old", "text": "legacy", "op": op, "ts": time.time()},
        }), encoding="utf-8")
        legacy = gate.get_pending("u2")
        self.assertEqual(legacy["card_id"], "old")

    def test_outcome_held(self) -> None:
        self.assertEqual(gate._outcome("Not executed yet: tasks.add is held"), "held")
        self.assertEqual(gate._outcome("blocked by policy"), "blocked")
        self.assertEqual(gate._outcome('{"error": "x"}'), "error")
        self.assertEqual(gate._outcome("done"), "ok")

    def test_gmail_confirmation_preview_and_icon(self) -> None:
        op = {
            "tool": "terminal", "label": "email send",
            "args": {"command": "himalaya message send --to a@b.com --subject Hi"},
        }
        text = gate.confirmation_text(op, with_buttons=True)
        self.assertTrue(text.startswith("✉️"), text)
        self.assertIn("Кому: a@b.com", text)
        self.assertIn("Тема: Hi", text)
        self.assertIn("⏱ 5 мин.", text)
        self.assertNotIn("Ответьте «да»", text)
        self.assertIn("Ответьте «да»", gate.confirmation_text(op))


# ----------------------------------------------------------------------- buttons


class _Ctx:
    def __init__(self) -> None:
        self.platform_handlers: list[tuple[str, object]] = []
        self.hooks: dict[str, object] = {}

    def register_platform_handler(self, platform: str, factory: object) -> None:
        self.platform_handlers.append((platform, factory))

    def register_hook(self, name: str, callback: object, **_: object) -> None:
        self.hooks[name] = callback


class ButtonsTests(unittest.TestCase):
    def test_register_handler_wires_telegram(self) -> None:
        ctx = _Ctx()
        buttons.register_handler(ctx)
        self.assertEqual(len(ctx.platform_handlers), 1)
        platform, factory = ctx.platform_handlers[0]
        self.assertEqual(platform, "telegram")
        self.assertIs(factory, buttons._wire_telegram_handler)

    def test_supported_gmail_send(self) -> None:
        gmail = {"tool": "terminal", "label": "email send",
                 "args": {"command": "himalaya message send --to a@b.com"}}
        plain = {"tool": "terminal", "label": "shell", "args": {"command": "ls -la"}}
        self.assertTrue(buttons.supported(gmail))
        self.assertFalse(buttons.supported(plain))
        self.assertTrue(buttons.supported({"tool": "mcp__bitrix24__bx24_tasks", "args": {}}))

    def test_result_line_gmail_vs_bitrix(self) -> None:
        gmail = {"label": "email send"}
        bitrix = {"label": "tasks.add", "tool": "mcp__bitrix24__bx24_tasks"}
        self.assertEqual(buttons._result_line(None, gmail),
                         "❌ Не выполнено: ошибка отправки письма. Подробности в логе.")
        self.assertEqual(buttons._result_line({"ok": True}, gmail), "✅ Письмо отправлено.")
        self.assertEqual(buttons._result_line(None, bitrix),
                         "❌ Не выполнено: Bitrix24 вернул ошибку. Подробности в логе.")
        self.assertEqual(buttons._result_line({"ok": True}, bitrix), "✅ Выполнено.")


# ----------------------------------------------------------------------- fastpath


class FastpathTests(unittest.TestCase):
    def setUp(self) -> None:
        fastpath._digest_cache.clear()

    def test_execute_confirmed_terminal_exit_codes(self) -> None:
        op = {"tool": "terminal", "args": {"command": "true"}}
        with mock.patch.object(fastpath, "_dispatch", return_value={"exit_code": 0, "output": "ok"}):
            self.assertEqual(fastpath.execute_confirmed(op)["exit_code"], 0)
        with mock.patch.object(fastpath, "_dispatch", return_value={"exit_code": 1, "stderr": "no"}):
            self.assertIsNone(fastpath.execute_confirmed(op))

    def test_execute_confirmed_bitrix_sets_confirm(self) -> None:
        seen: dict = {}

        def fake_dispatch(args: dict, tool: str = fastpath.TOOL):
            seen.update(args)
            return {"ok": True}

        op = {"tool": "mcp__bitrix24__bx24_tasks", "args": {"action": "add"}}
        with mock.patch.object(fastpath, "_dispatch", side_effect=fake_dispatch):
            self.assertEqual(fastpath.execute_confirmed(op), {"ok": True})
        self.assertTrue(seen["confirm"])

    def test_digest_selective_cache_and_fallback(self) -> None:
        calls: dict[str, int] = {}
        sources = {}
        for key in ("tasks", "crm", "mail", "meetings"):
            def make(name: str):
                def fetch() -> str:
                    calls[name] = calls.get(name, 0) + 1
                    return f"\n[{name}]"
                return fetch
            sources[key] = make(key)

        with mock.patch.dict(fastpath.DIGEST_SOURCES, sources, clear=True):
            first = fastpath.digest_context(include_tasks=True, include_crm=False,
                                            include_mail=False, include_meetings=False)
            self.assertIn("[tasks]", first)
            self.assertNotIn("[crm]", first)
            self.assertEqual(calls, {"tasks": 1})
            # Second call within the 45 s cache TTL must not refetch.
            fastpath.digest_context(include_tasks=True, include_crm=False,
                                    include_mail=False, include_meetings=False)
            self.assertEqual(calls, {"tasks": 1})
            # All-False means "user named no source": every source is used.
            every = fastpath.digest_context(False, False, False, False)
            for key in ("tasks", "crm", "mail", "meetings"):
                self.assertIn(f"[{key}]", every)
            self.assertNotIn("Таймаут", every)
        self.assertLessEqual(fastpath.DIGEST_CACHE_TTL_SECS, 60.0)


# ------------------------------------------------------------------------ status


class _FakeAdapter:
    async def send_or_update_status(self, *args: object, **kwargs: object) -> object:
        return mock.Mock(success=True, message_id="42")

    async def send_typing(self, *args: object, **kwargs: object) -> None:
        return None

    async def delete_message(self, *args: object, **kwargs: object) -> None:
        return None


class _FakeLoop:
    def is_closed(self) -> bool:
        return False


class _BurstTimer:
    def __init__(self, delay: float, fn: object, args: tuple) -> None:
        self.delay = delay
        self.fn = fn
        self.args = args
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def run(self) -> None:
        if not self.cancelled:
            self.fn(*self.args)


class _BurstLoop:
    """Minimal loop: records ``call_later`` timers instead of scheduling them."""

    def __init__(self) -> None:
        self.timers: list[_BurstTimer] = []

    def call_later(self, delay: float, fn: object, *args: object) -> _BurstTimer:
        timer = _BurstTimer(delay, fn, args)
        self.timers.append(timer)
        return timer


class _FakeCtx:
    def __init__(self) -> None:
        self.messages: list[str] = []
        self.origins: list[object] = []

    def inject_message(self, text: str, origin: object = None) -> bool:
        self.messages.append(text)
        self.origins.append(origin)
        return True


class StatusTests(unittest.TestCase):
    def setUp(self) -> None:
        status._states.clear()
        self.scheduled: list[object] = []

    def tearDown(self) -> None:
        for coro in self.scheduled:
            close = getattr(coro, "close", None)
            if close is not None:
                close()

    def _capture(self, coro: object, loop: object = None) -> bool:
        self.scheduled.append(coro)
        return True

    def _bind(self, session_id: str = "s1") -> None:
        with status._states_lock:
            state = status._State(sender="u1", chat_id="1")
            status._states[session_id] = state

    def test_single_line_markdown_and_clip(self) -> None:
        line = status._latest_line("**Шаг 1**\n- Ищу задачи в Bitrix24\n")
        self.assertEqual(line, "Ищу задачи в Bitrix24")
        clipped = status._latest_line("я" * 200)
        self.assertLessEqual(len(clipped), status.MAX_LINE + 1)

    def test_reasoning_throttled(self) -> None:
        self._bind()
        adapter = _FakeAdapter()
        with mock.patch.object(status.buttons, "get_adapter", return_value=adapter), \
                mock.patch.object(status.buttons, "get_loop", return_value=_FakeLoop()), \
                mock.patch.object(status, "_schedule", side_effect=self._capture):
            status.on_stream_delta("s1", "Ищу задачи в Bitrix24", "reasoning")
            status.on_stream_delta("s1", "Проверяю сделки CRM", "reasoning")
        self.assertEqual(len(self.scheduled), 1)
        self.assertTrue(status._states["s1"].last_text.startswith("💭 "))
        # Text (non-reasoning) deltas never touch the bubble.
        with mock.patch.object(status, "_schedule", side_effect=self._capture):
            status.on_stream_delta("s1", "ответ", "text")
        self.assertEqual(len(self.scheduled), 1)

    def test_tool_label_mapping(self) -> None:
        self.assertEqual(status._tool_label("mcp__bitrix24__bx24_tasks"), "⚙️ Bitrix24: задачи…")
        self.assertEqual(status._tool_label("mcp__bitrix24__bx24_crm_deals"), "⚙️ Bitrix24: CRM…")
        self.assertEqual(status._tool_label("terminal", {"command": "himalaya envelope list"}),
                         "⚙️ Gmail…")
        self.assertEqual(status._tool_label("terminal", {"command": "ls"}), "⚙️ Выполняю команду…")

    def test_clear_race_cleanup(self) -> None:
        self._bind()
        with mock.patch.object(status.buttons, "get_adapter", return_value=_FakeAdapter()), \
                mock.patch.object(status.buttons, "get_loop", return_value=_FakeLoop()), \
                mock.patch.object(status, "_schedule", side_effect=self._capture):
            status.clear("s1")
        state = status._states["s1"]
        self.assertTrue(state.closed)
        self.assertEqual(state.reasoning, "")
        self.assertEqual(len(self.scheduled), 1)

    def test_typing_context_manager(self) -> None:
        with mock.patch.object(status.buttons, "chat_info", return_value=("1", None)), \
                mock.patch.object(status.buttons, "get_adapter", return_value=_FakeAdapter()), \
                mock.patch.object(status.buttons, "get_loop", return_value=_FakeLoop()), \
                mock.patch.object(status, "_schedule", side_effect=self._capture):
            with status.typing("u1"):
                time.sleep(0.05)
        self.assertGreaterEqual(len(self.scheduled), 1)

    def test_typing_noops_without_chat(self) -> None:
        with mock.patch.object(status.buttons, "chat_info", return_value=(None, None)), \
                mock.patch.object(status, "_schedule", side_effect=self._capture):
            with status.typing("u1"):
                pass
        self.assertEqual(self.scheduled, [])


# -------------------------------------------------------------------- __init__


class InitTests(unittest.TestCase):
    def setUp(self) -> None:
        plugin._decisions.clear()
        gate._turns.clear()

    def test_cache_key_respects_recent(self) -> None:
        calls: list[tuple[str, object]] = []

        def fake_decide(message: str, pending: object, recent: list[str]) -> jev.Decision:
            calls.append((message, tuple(recent)))
            return jev.Decision(domain="chat")

        with mock.patch.object(plugin.jev, "decide", side_effect=fake_decide):
            plugin._decide("u1", "привет", None, [])
            plugin._decide("u1", "привет", None, [])            # cached
            plugin._decide("u1", "привет", None, ["новый контекст"])  # cache miss
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1], ("новый контекст",))

    def test_empty_reply_fallback(self) -> None:
        reply = plugin.on_transform_llm_output(response_text="   ", session_id="s1")
        self.assertEqual(reply, plugin.EMPTY_REPLY)

    def test_empty_reply_kept_when_history_present(self) -> None:
        self.assertIsNone(plugin.on_transform_llm_output(response_text="ok", session_id="s1"))

    def test_post_llm_call_clears_status_and_turn(self) -> None:
        gate.start_turn("s1", "u1", "chat", False)
        with mock.patch.object(plugin.status, "clear") as clear:
            plugin.on_post_llm_call(session_id="s1")
        clear.assert_called_once_with("s1")
        self.assertNotIn("s1", gate._turns)

    def test_register_wires_hooks_and_handler(self) -> None:
        ctx = _Ctx()
        plugin.register(ctx)
        self.assertIn(("telegram", buttons._wire_telegram_handler), ctx.platform_handlers)
        expected = {
            "pre_gateway_dispatch", "post_gateway_admission", "pre_llm_call",
            "transform_llm_output", "post_llm_call", "pre_tool_call", "post_tool_call",
            "on_stream_start", "on_stream_delta", "on_stream_end", "on_tool_start",
        }
        self.assertEqual(set(ctx.hooks), expected)
        self.assertIs(ctx.hooks["on_stream_delta"], plugin.on_stream_delta)
        self.assertIs(ctx.hooks["on_tool_start"], plugin.on_tool_start)

    def test_stream_end_is_quiet_observer(self) -> None:
        self.assertIsNone(plugin.on_stream_end(session_id="s1"))

    def test_recent_messages_fail_open(self) -> None:
        self.assertEqual(history.recent_messages(""), [])
        self.assertEqual(history.recent_messages("missing:session"), [])

    def test_recent_messages_filters_tool_rows(self) -> None:
        class FakeDB:
            def get_messages(self, session_id: str, limit: int = 6, latest: bool = False) -> list:
                return [
                    {"role": "user", "content": "привет"},
                    {"role": "tool", "content": "irrelevant"},
                    {"role": "user", "content": "\u200b"},
                    {"role": "user", "content": "<untrusted_tool_result source='x'>y"},
                    {"role": "assistant", "content": "  ответ  "},
                ]

            def close(self) -> None:
                pass

        fake_module = type(sys)("hermes_state")
        fake_module.SessionDB = FakeDB
        with mock.patch.object(history, "session_id_for", return_value="sid"), \
                mock.patch.dict(sys.modules, {"hermes_state": fake_module}):
            self.assertEqual(history.recent_messages("k", limit=6), ["привет", "ответ"])


# --------------------------------------------------------------- jev (Batch B)

_BATTERY = {
    "is_prompt_injection": {"noul": 0.10},
    "pending_action": {"choice": "unrelated", "probabilities": {"unrelated": 0.9}},
    "fast_read": {"choice": "none", "probabilities": {"none": 0.8}},
    "has_qualifier": {"noul": 0.9},
    "is_write": {"noul": 0.10},
    "domain": {"choice": "calendar", "probabilities": {"calendar": 0.8}},
    "include_tasks": {"noul": 0.1},
    "include_crm": {"noul": 0.2},
    "include_mail": {"noul": 0.3},
    "include_meetings": {"noul": 0.4},
    "entity": {"choice": "tasks",
               "probabilities": {"tasks": 0.50, "deals": 0.30, "leads": 0.10}},
    "has_entity": {"noul": 0.9},
    "scope": {"choice": "overdue", "probabilities": {"overdue": 0.8}},
    "has_scope": {"noul": 0.9},
    "names_limit": {"noul": 0.8},
    "names_record_id": {"noul": 0.1},
    "names_person": {"noul": 0.7},
    "meta_command": {"choice": "help", "probabilities": {"help": 0.2}},
    "is_meta_command": {"noul": 0.1},
    "pref_change": {"choice": "terse", "probabilities": {"terse": 0.2}},
    "is_pref_change": {"noul": 0.1},
    "shape": {"choice": "table", "probabilities": {"table": 0.6}},
    "relation": {"choice": "refinement", "probabilities": {"refinement": 0.77}},
    "message_complete": {"noul": 0.9},
    "forwarded_intent": {"choice": "summarize", "probabilities": {"summarize": 0.8}},
    "forwarded_untrusted": {"noul": 0.66},
}


class JevBatchBTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": "test-key"})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()

    def test_question_battery_is_26(self) -> None:
        questions = jev._questions()
        self.assertEqual(len(questions), 26)
        for name, question in questions.items():
            self.assertIn(question["type"], ("noul", "choice", "score"), name)
            self.assertTrue(str(question.get("instructions") or "").strip(), name)
        for name in ("meta_command", "pref_change", "shape", "relation", "forwarded_intent"):
            self.assertEqual(questions[name]["type"], "choice", name)
        self.assertEqual(questions["forwarded_untrusted"]["type"], "noul")

    def test_parses_every_new_answer(self) -> None:
        with mock.patch.object(jev, "_post", return_value={"answers": _BATTERY}):
            decision = jev.decide("просроченные задачи по Иванову", None, [], forwarded=True)
        self.assertEqual(decision.entity, "tasks")
        self.assertAlmostEqual(decision.entity_p, 0.5)
        self.assertEqual(decision.runner_up_entity, "deals")
        self.assertAlmostEqual(decision.runner_up_entity_p, 0.3)
        self.assertEqual(decision.scope, "overdue")
        self.assertAlmostEqual(decision.scope_p, 0.8)
        self.assertAlmostEqual(decision.has_scope_p, 0.9)
        self.assertAlmostEqual(decision.names_limit_p, 0.8)
        self.assertAlmostEqual(decision.names_person_p, 0.7)
        self.assertEqual(decision.meta_command, "help")
        self.assertAlmostEqual(decision.meta_command_p, 0.2)
        self.assertEqual(decision.pref_change, "terse")
        self.assertEqual(decision.shape, "table")
        self.assertAlmostEqual(decision.shape_p, 0.6)
        self.assertEqual(decision.relation, "refinement")
        self.assertAlmostEqual(decision.relation_p, 0.77)
        self.assertAlmostEqual(decision.message_complete_p, 0.9)
        self.assertEqual(decision.forwarded_intent, "summarize")
        self.assertAlmostEqual(decision.forwarded_untrusted_p, 0.66)

    def test_message_complete_defaults_open_when_missing(self) -> None:
        with mock.patch.object(jev, "_post", return_value={"answers": {}}):
            decision = jev.decide("привет", None, [])
        self.assertEqual(decision.message_complete_p, 1.0)

    def test_forwarded_state_flag_sent_to_api(self) -> None:
        bodies: list[dict] = []

        def fake_post(body: dict, _key: str) -> dict:
            bodies.append(body)
            return {"answers": {}}

        with mock.patch.object(jev, "_post", side_effect=fake_post):
            jev.decide("текст", None, [], forwarded=True)
            jev.decide("текст", None, [])
        self.assertTrue(bodies[0]["state"]["forwarded"])
        self.assertFalse(bodies[1]["state"]["forwarded"])

    def test_rank_mail_candidates_sorts_by_score(self) -> None:
        candidates = [
            {"id": "1", "subject": "Бюджет Q4"},
            {"id": "2", "subject": "Обед"},
            {"id": "3", "subject": "Бюджет: правки"},
        ]
        answers = {
            "q_0": {"score": 0.9},
            "q_1": {"score": 0.1},
            "q_2": {"score": 0.7},
        }
        with mock.patch.object(jev, "_post", return_value={"answers": answers}):
            ranked = jev.rank_mail_candidates("бюджет", candidates)
        self.assertEqual([item[0]["id"] for item in ranked], ["1", "3", "2"])

    def test_rank_mail_candidates_fail_open(self) -> None:
        candidates = [{"id": "1"}, {"id": "2"}]
        with mock.patch.dict(os.environ, {"OPENCODE_GO_API_KEY": ""}):
            ranked = jev.rank_mail_candidates("x", candidates)
        self.assertEqual([(item[0]["id"], item[1]) for item in ranked],
                         [("1", 0.5), ("2", 0.5)])
        with mock.patch.object(jev, "_post", side_effect=OSError("down")):
            degraded = jev.rank_mail_candidates("x", candidates)
        self.assertEqual([item[1] for item in degraded], [0.5, 0.5])
        single = [{"id": "9"}]
        self.assertEqual(jev.rank_mail_candidates("x", single), [(single[0], 0.5)])

    def test_classify_error_every_class(self) -> None:
        cases = {
            "HTTP 401 Unauthorized": "auth",
            "403 Forbidden": "auth",
            "429 rate limit": "rate_limit",
            "404 not found": "not_found",
            "400 bad request": "validation",
            "connection timeout": "network",
            "503 unavailable": "network",
            "странная ошибка": "unknown",
        }
        for raw, expected in cases.items():
            error_class, friendly = jev.classify_error(raw)
            self.assertEqual(error_class, expected, raw)
            self.assertTrue(friendly.strip(), raw)


# ----------------------------------------------------------------- prefs (Batch B)


class PrefsBatchBTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="jev-prefs-")
        self._patches = [
            mock.patch.object(prefs, "PREFS_DIR", Path(self._tmp)),
            mock.patch.object(prefs, "PREFS_FILE", Path(self._tmp) / "prefs.json"),
        ]
        for patcher in self._patches:
            patcher.start()
        prefs._queries.clear()
        prefs._dedupe.clear()

    def tearDown(self) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_set_pref_persists_to_disk(self) -> None:
        reply = prefs.set_pref("u-pref", "terse")
        self.assertIn("кратко", reply)
        self.assertEqual(prefs.get_prefs("u-pref")["verbosity"], "terse")
        on_disk = json.loads((Path(self._tmp) / "prefs.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["u-pref"]["verbosity"], "terse")
        prefs.set_pref("u-pref", "table")
        self.assertEqual(prefs.get_prefs("u-pref")["format"], "table")
        self.assertIn("Не понял настройку", prefs.set_pref("u-pref", "bogus"))

    def test_directive_combines_prefs_and_shape(self) -> None:
        self.assertEqual(prefs.directive("nobody", ""), "")
        prefs.set_pref("u-dir", "ru")
        prefs.set_pref("u-dir", "terse")
        text = prefs.directive("u-dir", "table")
        self.assertIn("по-русски", text)
        self.assertIn("таблиц", text)
        self.assertLessEqual(len(text.splitlines()), 2)
        # A turn shape wins a slot even with no persistent prefs.
        self.assertEqual(prefs.directive("nobody", "steps"), "Ответ нумерованными шагами.")

    def test_refinement_memory_ttl_and_copy(self) -> None:
        prefs.save_query("u-q", {"entity": "tasks", "scope": "all"})
        remembered = prefs.get_query("u-q")
        self.assertEqual(remembered, {"entity": "tasks", "scope": "all"})
        remembered["entity"] = "deals"  # returned copy, never the stored dict
        self.assertEqual(prefs.get_query("u-q")["entity"], "tasks")
        later = time.time() + prefs.QUERY_TTL_SECS + 5
        with mock.patch.object(prefs.time, "time", return_value=later):
            self.assertIsNone(prefs.get_query("u-q"))
            self.assertIsNone(prefs.get_query("u-q"))
        prefs.save_query("u-q", {"entity": "mail"})
        prefs.clear_query("u-q")
        self.assertIsNone(prefs.get_query("u-q"))

    def test_reply_dedupe_cache(self) -> None:
        prefs.cache_reply("u-d", "Покажи   задачи", "📋 Задачи (1–1 из 1)")
        self.assertEqual(prefs.get_cached_reply("u-d", "покажи задачи"), "📋 Задачи (1–1 из 1)")
        self.assertIsNone(prefs.get_cached_reply("u-d", "другой текст"))
        later = time.time() + prefs.DEDUPE_TTL_SECS + 5
        with mock.patch.object(prefs.time, "time", return_value=later):
            self.assertIsNone(prefs.get_cached_reply("u-d", "покажи задачи"))
        prefs.cache_reply("", "x", "y")  # no sender: no-op
        self.assertIsNone(prefs.get_cached_reply("", "x"))


# --------------------------------------------------------------- queries (Batch B)


def _tasks_payload(count: int = 15, total: int | None = None) -> dict:
    tasks = [
        {
            "id": str(100 + index),
            "title": f"Задача {index}",
            "deadline": "2026-12-01T12:00:00+03:00",
            "status": "2",
            "responsible": {"name": "Иван Петров"},
        }
        for index in range(count)
    ]
    return {"result": {"tasks": tasks, "total": count if total is None else total}}


class QueriesExtractTests(unittest.TestCase):
    def test_extract_limit(self) -> None:
        self.assertEqual(queries.extract_limit("покажи 30 задач"), 30)
        self.assertEqual(queries.extract_limit("топ 5 сделок"), 5)
        self.assertEqual(queries.extract_limit("последние 15"), 15)
        self.assertEqual(queries.extract_limit("покажи 500 задач"), 100)
        self.assertIsNone(queries.extract_limit("задача 114"))
        self.assertIsNone(queries.extract_limit("на 15.03"))
        self.assertIsNone(queries.extract_limit(""))
        self.assertIsNone(queries.extract_limit(None))

    def test_extract_record_id(self) -> None:
        self.assertEqual(queries.extract_record_id("#114"), "114")
        self.assertEqual(queries.extract_record_id("№ 42"), "42")
        self.assertEqual(queries.extract_record_id("задача 114"), "114")
        self.assertEqual(queries.extract_record_id("сделка №2"), "2")
        self.assertEqual(queries.extract_record_id("лид 7"), "7")
        self.assertIsNone(queries.extract_record_id("просто текст"))

    def test_resolve_person_zero_one_many(self) -> None:
        roster = [
            {"id": "1", "name": "Иванов Пётр"},
            {"id": "2", "name": "Сидоров Максим"},
        ]
        with mock.patch.object(queries, "_roster_employees", return_value=roster):
            self.assertEqual(queries.resolve_person("задачи Иванова"), [{"id": "1", "name": "Иванов Пётр"}])
            self.assertEqual(queries.resolve_person("Петров"), [])
            many = roster + [{"id": "3", "name": "Иванова Мария"}]
        with mock.patch.object(queries, "_roster_employees", return_value=many):
            matches = queries.resolve_person("Иванова")
        self.assertEqual({match["id"] for match in matches}, {"1", "3"})
        with mock.patch.object(queries, "_roster_employees", return_value=[]):
            self.assertEqual(queries.resolve_person("Иванов"), [])


class QueriesExecuteTests(unittest.TestCase):
    def setUp(self) -> None:
        queries._queries.clear()
        queries._roster = None
        queries._roster_ts = 0.0

    def test_tasks_overdue_filter(self) -> None:
        calls: list[dict] = []

        def fake_dispatch(args: dict, tool: str = fastpath.TOOL) -> dict:
            calls.append(args)
            return _tasks_payload(3, total=3)

        with mock.patch.object(queries.fastpath, "_dispatch", side_effect=fake_dispatch):
            result = queries.execute({"entity": "tasks", "scope": "overdue"})
        self.assertIsNotNone(result)
        self.assertIn("просроченные", result.text)
        params = calls[0]["params"]
        self.assertEqual(params["filter"]["!STATUS"], 5)
        self.assertIn("<DEADLINE", params["filter"])

    def test_tasks_person_filter_and_limit(self) -> None:
        calls: list[dict] = []

        def fake_dispatch(args: dict, tool: str = fastpath.TOOL) -> dict:
            calls.append(args)
            return _tasks_payload(4, total=4)

        with mock.patch.object(queries.fastpath, "_dispatch", side_effect=fake_dispatch):
            result = queries.execute({"entity": "tasks", "person_id": "7", "limit": 4})
        self.assertIsNotNone(result)
        self.assertEqual(calls[0]["params"]["filter"]["RESPONSIBLE_ID"], "7")
        self.assertEqual(result.total, 4)
        self.assertEqual(result.rows_count, 4)

    def test_task_record_id_detail(self) -> None:
        calls: list[dict] = []
        payload = {"result": {"task": {
            "id": "114", "title": "Позвонить клиенту", "status": "2",
            "deadline": "2026-12-20T18:00:00+03:00", "description": "Обсудить счёт",
        }}}

        def fake_dispatch(args: dict, tool: str = fastpath.TOOL) -> dict:
            calls.append(args)
            return payload

        with mock.patch.object(queries.fastpath, "_dispatch", side_effect=fake_dispatch):
            result = queries.execute({"entity": "tasks", "record_id": "114"})
        self.assertIsNotNone(result)
        self.assertEqual(calls[0], {"action": "get", "taskId": "114"})
        self.assertIn("Задача #114", result.text)
        self.assertIn("Позвонить клиенту", result.text)

    def test_calendar_rows(self) -> None:
        payload = {"result": {"rows": [{
            "NAME": "Планёрка", "DATE_FROM": "2026-12-12T10:00:00+03:00",
            "ATTENDEES": [{"id": "1"}, {"id": "2"}],
        }]}}
        with mock.patch.object(queries.fastpath, "_dispatch", return_value=payload):
            result = queries.execute({"entity": "calendar", "scope": "today"})
        self.assertIsNotNone(result)
        self.assertIn("Планёрка", result.text)
        self.assertIn("2 уч.", result.text)

    def test_mail_reranks_candidates(self) -> None:
        envelopes = [
            {"id": "1", "subject": "Обед", "from": [{"name": "Аня"}], "date": "2026-12-01T10:00:00Z"},
            {"id": "2", "subject": "Бюджет Q4", "from": [{"name": "Босс"}], "date": "2026-12-02T10:00:00Z"},
        ]
        ranked = [(envelopes[1], 0.9), (envelopes[0], 0.1)]
        with mock.patch.object(queries.fastpath, "_himalaya", return_value=list(envelopes)), \
                mock.patch.object(jev, "rank_mail_candidates", return_value=ranked):
            result = queries.execute({"entity": "mail"}, "найди письма про бюджет")
        self.assertIsNotNone(result)
        self.assertEqual(result.total, 2)
        self.assertLess(result.text.index("Бюджет Q4"), result.text.index("Обед"))

    def test_page_round_trip(self) -> None:
        with mock.patch.object(queries.fastpath, "_dispatch", return_value=_tasks_payload(23, total=23)):
            page = queries.execute({"entity": "tasks"})
        qid = page.qid
        for action, span, prev, more in [
            (None, "1–10", False, True),
            ("next", "11–20", True, True),
            ("next", "21–23", True, False),
            ("prev", "11–20", True, True),
            ("prev", "1–10", False, True),
        ]:
            if action:
                page, _ = queries.page_action(qid, action)
            self.assertIn(f"({span} из 23)", page.text)
            self.assertEqual((page.has_prev, page.has_more), (prev, more))

    def test_page_action_next_overdue_file_and_expired(self) -> None:
        calls: list[dict] = []

        def fake_dispatch(args: dict, tool: str = fastpath.TOOL) -> dict:
            calls.append(args)
            return _tasks_payload(15, total=15)

        with mock.patch.object(queries.fastpath, "_dispatch", side_effect=fake_dispatch):
            result = queries.execute({"entity": "tasks"})
            self.assertIsNotNone(result)
            self.assertTrue(result.has_more)
            nxt, _ = queries.page_action(result.qid, "next")
            self.assertIsNotNone(nxt)
            self.assertIn("(11–15 из 15)", nxt.text)
            nxt_again, _ = queries.page_action(result.qid, "next")
            self.assertFalse(nxt_again.has_more)

            before = len(calls)
            refreshed, _ = queries.page_action(result.qid, "overdue")
            self.assertIsNotNone(refreshed)
            self.assertIn("<DEADLINE", calls[before]["params"]["filter"])

            again, _ = queries.page_action(result.qid, "overdue")
            self.assertIn("Задачи", again.text)

            plain, payload = queries.page_action(result.qid, "file")
            self.assertIsNone(plain)
            self.assertIsNotNone(payload)
            filename, content = payload
            self.assertTrue(filename.endswith(".csv"), filename)
            self.assertTrue(content.startswith(b"\xef\xbb\xbf"))

        entry = queries._queries[result.qid]
        entry["ts"] -= queries.QUERY_TTL_SECS + 1
        self.assertEqual(queries.page_action(result.qid, "next"), (None, None))
        self.assertEqual(queries.page_action("nope", "file"), (None, None))


# ------------------------------------------------------- gate/buttons (Batch B)


class _FakeBtn:
    def __init__(self, text: str, callback_data: str = "") -> None:
        self.text = text
        self.callback_data = callback_data


class _FakeMarkup:
    def __init__(self, rows: list) -> None:
        self.inline_keyboard = rows


def _fake_telegram():
    fake = type(sys)("telegram")
    fake.InlineKeyboardButton = _FakeBtn
    fake.InlineKeyboardMarkup = _FakeMarkup
    return mock.patch.dict(sys.modules, {"telegram": fake})


class GateBatchBTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_gate()

    def _op(self, fields: dict) -> dict:
        return {
            "tool": "mcp__bitrix24__bx24_tasks",
            "args": {"action": "add", "fields": fields},
            "label": "tasks.add",
            "create": True,
        }

    def test_update_pending_field_title(self) -> None:
        gate.save_pending("u1", "c1", "old card", self._op({"TITLE": "Старое"}), "sess")
        updated = gate.update_pending_field("u1", "c1", "title", "Новое название")
        self.assertIsNotNone(updated)
        card = gate.get_pending("u1")
        self.assertEqual(card["op"]["args"]["fields"]["TITLE"], "Новое название")
        self.assertIn("Новое название", card["text"])
        self.assertIsNone(gate.update_pending_field("u1", "missing", "title", "x"))

    def test_update_pending_field_quick_deadlines(self) -> None:
        gate.save_pending("u1", "c1", "old card",
                          self._op({"TITLE": "Задача", "DEADLINE": ""}), "sess")
        gate.update_pending_field("u1", "c1", "deadline", "tomorrow")
        fields = gate.get_pending("u1")["op"]["args"]["fields"]
        deadline = fields["DEADLINE"]
        self.assertTrue(deadline)
        from datetime import date, datetime, timedelta

        self.assertEqual(datetime.fromisoformat(deadline).date(),
                         date.today() + timedelta(days=1))
        gate.update_pending_field("u1", "c1", "deadline", "none")
        self.assertEqual(gate.get_pending("u1")["op"]["args"]["fields"]["DEADLINE"], "")

    def test_update_pending_field_responsible_uses_assignee_key(self) -> None:
        op = {"tool": "mcp__bitrix24__bx24_crm_deals",
              "args": {"action": "update", "id": "5", "fields": {"ASSIGNED_BY_ID": "1"}},
              "label": "crm.deal.update"}
        gate.save_pending("u1", "c1", "old", op, "sess")
        gate.update_pending_field("u1", "c1", "responsible", "9")
        self.assertEqual(gate.get_pending("u1")["op"]["args"]["fields"]["ASSIGNED_BY_ID"], "9")

    def test_restore_pending(self) -> None:
        gate.save_pending("u1", "c1", "card", self._op({"TITLE": "x"}), "sess")
        card, reason = gate.claim_by_card("c1", "u1")
        self.assertIsNone(reason)
        self.assertIsNone(gate.get_pending("u1"))
        gate.restore_pending("u1", card)
        restored = gate.get_pending("u1")
        self.assertEqual(restored["card_id"], "c1")
        self.assertNotIn("sender", restored)

    def test_build_undo_op_create_and_complete(self) -> None:
        undo = gate.build_undo_op(self._op({"TITLE": "x"}), {"result": {"task": {"id": "55"}}})
        self.assertIsNotNone(undo)
        undo_op, summary = undo
        self.assertEqual(undo_op["args"], {"action": "delete", "taskId": "55"})
        self.assertIn("#55", summary)

        complete = {"tool": "mcp__bitrix24__bx24_tasks",
                    "args": {"action": "complete", "taskId": "9"}, "label": "tasks.complete"}
        undo_complete = gate.build_undo_op(complete, {"ok": True})
        self.assertIsNotNone(undo_complete)
        self.assertEqual(undo_complete[0]["args"], {"action": "renew", "taskId": "9"})
        self.assertIn("#9", undo_complete[1])
        self.assertIsNone(gate.build_undo_op({"tool": "terminal", "args": {}}, {}))

    def test_save_and_claim_undo(self) -> None:
        gate.save_undo("u1", "abc", {"tool": "x", "args": {}}, "summary", "sess")
        entry, reason = gate.claim_undo("abc", "u1")
        self.assertIsNone(reason)
        self.assertEqual(entry["summary"], "summary")
        again, reason = gate.claim_undo("abc", "u1")
        self.assertIsNone(again)
        self.assertEqual(reason, "missing")
        gate.save_undo("u1", "def", {}, "s", "k")
        wrong, reason = gate.claim_undo("def", "u2")
        self.assertIsNone(wrong)
        self.assertEqual(reason, "wrong_user")

    def test_send_paged_result_schedules_card(self) -> None:
        result = queries.QueryResult(text="📋 Задачи (1–1 из 1):\n• #1 Тест", qid="q1",
                                     has_more=True, entity="tasks", exportable=True)
        scheduled: list[object] = []

        def capture(coro, loop=None):
            scheduled.append(coro)
            return True

        with _fake_telegram(), \
                mock.patch.object(buttons, "get_adapter", return_value=object()), \
                mock.patch.object(buttons, "get_loop", return_value=_FakeLoop()), \
                mock.patch.object(buttons, "chat_info", return_value=("1", None)), \
                mock.patch.object(buttons, "_schedule", side_effect=capture):
            self.assertTrue(buttons.send_paged_result("u1", result))
        self.assertEqual(len(scheduled), 1)
        scheduled[0].close()
        # No adapter / chat means the caller falls back to plain text.
        with mock.patch.object(buttons, "get_adapter", return_value=None):
            self.assertFalse(buttons.send_paged_result("u1", result))

    def test_send_ambiguity_and_callback_sizes(self) -> None:
        scheduled: list[object] = []

        def capture(coro, loop=None):
            scheduled.append(coro)
            return True

        options = [
            {"label": "📋 Задачи", "kind": "query", "spec": {"entity": "tasks"}},
            {"label": "💼 Сделки", "kind": "query", "spec": {"entity": "deals"}},
            {"label": "💬 Просто ответ", "kind": "llm", "prompt": "x"},
        ]
        with _fake_telegram(), \
                mock.patch.object(buttons, "get_adapter", return_value=object()), \
                mock.patch.object(buttons, "get_loop", return_value=_FakeLoop()), \
                mock.patch.object(buttons, "chat_info", return_value=("1", "7")), \
                mock.patch.object(buttons, "_schedule", side_effect=capture):
            self.assertTrue(buttons.send_ambiguity("u1", "🤔 Уточните", options, "текст", "sess"))
        self.assertEqual(len(scheduled), 1)
        scheduled[0].close()
        aid = next(iter(gate._ambiguities))
        entry, reason = gate.claim_ambiguity(aid, "u1")
        self.assertIsNone(reason)
        self.assertEqual(entry["raw_text"], "текст")
        self.assertEqual(len(entry["options"]), 3)

        with _fake_telegram():
            markups = [
                buttons._keyboard("abcdefgh", self._op({"TITLE": "x"})),
                buttons._field_keyboard("abcdefgh"),
                buttons._deadline_keyboard("abcdefgh"),
                buttons._retry_keyboard("abcdefgh"),
                buttons._undo_keyboard("abcdefgh"),
                buttons._ambiguity_keyboard("abcdefgh", options),
            ]
            paged = queries.QueryResult(text="x", qid="0123456789", has_more=True,
                                        entity="tasks", exportable=True)
            markups.append(buttons._paged_keyboard(paged))
        callbacks = [button.callback_data for markup in markups
                     for row in markup.inline_keyboard for button in row]
        self.assertTrue(callbacks)
        for data in callbacks:
            self.assertLessEqual(len(data.encode("utf-8")), 64, data)


class PaginationButtonTests(unittest.TestCase):
    def test_navigation_rows(self) -> None:
        back, more, overdue = "⬅️ Назад", "➡️ Ещё", "⏰ Просроченные"
        for prev, nxt, expected in [
            (False, True, [[more, overdue]]),
            (True, True, [[back, more], [overdue]]),
            (True, False, [[back, overdue]]),
            (False, False, [[overdue]]),
        ]:
            result = queries.QueryResult(text="x", qid="0123456789", entity="tasks",
                                         has_prev=prev, has_more=nxt)
            with _fake_telegram():
                rows = buttons._paged_keyboard(result).inline_keyboard
            labels = []
            for row in rows:
                for button in row:
                    self.assertLessEqual(len(button.callback_data.encode()), 64)
                labels.append([b.text for b in row if b.text in (back, more, overdue)])
            self.assertEqual(list(filter(None, labels)), expected)

    def test_handle_prev(self) -> None:
        query = mock.AsyncMock()
        page = queries.QueryResult(text="first", qid="0123456789", has_more=True)
        with _fake_telegram(), mock.patch.object(queries, "page_action", return_value=(page, None)) as move, \
                mock.patch.object(buttons, "_edit_query") as edit:
            asyncio.run(buttons._handle_paged(query, page.qid, "prev"))
        move.assert_called_once_with(page.qid, "prev")
        edit.assert_awaited_once()
        self.assertIn("first", edit.await_args.args[1])


# ------------------------------------------------- overdue toggle (prev_scope)


def _overdue_button(result: object) -> _FakeBtn:
    with _fake_telegram():
        markup = buttons._paged_keyboard(result)
    for row in markup.inline_keyboard:
        for button in row:
            if button.callback_data.endswith(":overdue"):
                return button
    raise AssertionError("paged keyboard has no overdue button")


class OverdueToggleTests(unittest.TestCase):
    def setUp(self) -> None:
        queries._queries.clear()
        queries._roster = None
        queries._roster_ts = 0.0
        self.calls: list[dict] = []

    def _dispatch(self, args: dict, tool: str = fastpath.TOOL) -> dict:
        self.calls.append(args)
        return _tasks_payload(3, total=3)

    def _run(self, spec: dict) -> queries.QueryResult:
        with mock.patch.object(queries.fastpath, "_dispatch", side_effect=self._dispatch):
            result = queries.execute(spec)
        self.assertIsNotNone(result)
        return result

    def _toggle(self, qid: str) -> queries.QueryResult:
        with mock.patch.object(queries.fastpath, "_dispatch", side_effect=self._dispatch):
            result, _ = queries.page_action(qid, "overdue")
        self.assertIsNotNone(result)
        return result

    def _refresh(self, qid: str) -> queries.QueryResult:
        with mock.patch.object(queries.fastpath, "_dispatch", side_effect=self._dispatch):
            result, _ = queries.page_action(qid, "refresh")
        self.assertIsNotNone(result)
        return result

    def test_all_to_overdue_and_back(self) -> None:
        start = self._run({"entity": "tasks"})
        self.assertEqual((start.scope, start.prev_scope), ("all", ""))
        self.assertEqual(_overdue_button(start).text, "⏰ Просроченные")

        overdue = self._toggle(start.qid)
        self.assertEqual((overdue.scope, overdue.prev_scope), ("overdue", "all"))
        self.assertIn("просроченные", overdue.text)
        self.assertEqual(_overdue_button(overdue).text, "📋 Все задачи")
        self.assertEqual(_overdue_button(overdue).callback_data,
                         f"jev:pg:{overdue.qid}:overdue")
        # prev_scope lives on the entry only; the stored spec and the API stay clean.
        self.assertNotIn("prev_scope", queries._queries[overdue.qid]["spec"])
        self.assertNotIn("prev_scope", self.calls[-1]["params"]["filter"])

        back = self._toggle(overdue.qid)
        self.assertEqual((back.scope, back.prev_scope), ("all", ""))
        self.assertEqual(_overdue_button(back).text, "⏰ Просроченные")

    def test_filtered_scope_returns_to_previous_scope(self) -> None:
        start = self._run({"entity": "tasks", "scope": "today"})
        self.assertEqual(_overdue_button(start).text, "⏰ Просроченные")

        overdue = self._toggle(start.qid)
        self.assertEqual((overdue.scope, overdue.prev_scope), ("overdue", "today"))
        self.assertEqual(_overdue_button(overdue).text, "📋 На сегодня")
        self.assertIn("просроченные", overdue.text)

        back = self._toggle(overdue.qid)
        self.assertEqual((back.scope, back.prev_scope), ("today", ""))
        self.assertEqual(_overdue_button(back).text, "⏰ Просроченные")
        self.assertIn(">=DEADLINE", self.calls[-1]["params"]["filter"])
        self.assertIn("на сегодня", back.text)

    def test_direct_overdue_defaults_to_all(self) -> None:
        overdue = self._run({"entity": "tasks", "scope": "overdue"})
        self.assertEqual((overdue.scope, overdue.prev_scope), ("overdue", ""))
        self.assertEqual(_overdue_button(overdue).text, "📋 Все задачи")

        back = self._toggle(overdue.qid)
        self.assertEqual((back.scope, back.prev_scope), ("all", ""))
        self.assertEqual(_overdue_button(back).text, "⏰ Просроченные")

    def test_refresh_preserves_prev_scope(self) -> None:
        start = self._run({"entity": "tasks", "scope": "open"})
        overdue = self._toggle(start.qid)
        self.assertEqual((overdue.scope, overdue.prev_scope), ("overdue", "open"))

        refreshed = self._refresh(overdue.qid)
        self.assertEqual((refreshed.scope, refreshed.prev_scope), ("overdue", "open"))
        self.assertEqual(_overdue_button(refreshed).text, "📋 Открытые")

        back = self._toggle(refreshed.qid)
        self.assertEqual((back.scope, back.prev_scope), ("open", ""))
        self.assertEqual(_overdue_button(back).text, "⏰ Просроченные")

    def test_overdue_button_labels_for_each_return_scope(self) -> None:
        expected = {
            "all": "📋 Все задачи",
            "open": "📋 Открытые",
            "today": "📋 На сегодня",
            "this_week": "📋 На неделю",
            "completed": "📋 Завершённые",
            "mine": "📋 Мои задачи",
        }
        for prev_scope, label in expected.items():
            result = queries.QueryResult(text="x", qid="q1", entity="tasks",
                                         scope="overdue", prev_scope=prev_scope)
            self.assertEqual(_overdue_button(result).text, label, prev_scope)


# --------------------------------------------------------------- __init__ (Batch B)


class InitBatchBTests(unittest.TestCase):
    def setUp(self) -> None:
        plugin._decisions.clear()
        plugin._recent_decisions.clear()
        plugin._forwarded_msgs.clear()
        plugin._burst_buf.clear()
        plugin._burst_origins.clear()
        plugin._burst_timers.clear()
        plugin._burst_flushed.clear()
        prefs._queries.clear()
        prefs._dedupe.clear()
        _reset_gate()
        self.record = mock.patch.object(plugin.history, "record_turn")
        self.record.start()

    def tearDown(self) -> None:
        self.record.stop()

    def _event(self, text: str, sender: str = "u1", message_id: str = "m1",
               forwarded: bool = False) -> object:
        source = mock.Mock()
        source.to_dict.return_value = {"platform": "telegram", "user_id": sender, "chat_id": "1"}
        return type("Event", (), {
            "text": text,
            "user_id": sender,
            "message_id": message_id,
            "source": source,
            "raw_message": type("Raw", (), {"forward_origin": object()})() if forwarded else None,
        })()

    def _admission(self, text: str, decision: jev.Decision, sender: str = "u1",
                   message_id: str = "m1"):
        with mock.patch.object(plugin, "_decision_for", return_value=decision), \
                mock.patch.object(plugin.status, "typing", _noop_typing):
            return plugin.on_post_gateway_admission(
                text=text, source={"user_id": sender}, session_key="k1",
                message_id=message_id,
            )

    def test_nl_command_rewrite(self) -> None:
        decision = jev.Decision(is_meta_command_p=0.95, meta_command_p=0.95, meta_command="stop")
        with mock.patch.object(plugin, "_decision_for", return_value=decision):
            result = plugin.on_pre_gateway_dispatch(event=self._event("стоп"))
        self.assertEqual(result, {"action": "rewrite", "text": "/stop"})

    def test_forwarded_flag_remembered_before_admission(self) -> None:
        with mock.patch.object(plugin, "_decision_for", return_value=jev.Decision()):
            plugin.on_pre_gateway_dispatch(event=self._event("текст", forwarded=True))
        self.assertTrue(plugin._is_forwarded("u1", "m1"))
        self.assertFalse(plugin._is_forwarded("u1", "m2"))
        with mock.patch.object(plugin, "_decision_for", return_value=jev.Decision()):
            plugin.on_pre_gateway_dispatch(event=self._event("обычный", message_id="m2"))
        self.assertFalse(plugin._is_forwarded("u1"))

    def test_one_jev_call_per_turn(self) -> None:
        calls: list[str] = []

        def fake_decide(message: str, pending: object, recent: list[str], **_kw: object) -> jev.Decision:
            calls.append(message)
            return jev.Decision(domain="chat")

        with mock.patch.object(plugin.jev, "decide", side_effect=fake_decide), \
                mock.patch.object(plugin.history, "recent_messages", return_value=[]):
            plugin.on_pre_gateway_dispatch(event=self._event("привет, как дела?"))
            plugin.on_post_gateway_admission(
                text="привет, как дела?", source={"user_id": "u1"}, session_key="k1",
                message_id="m1",
            )
        self.assertEqual(calls, ["привет, как дела?"])

    def test_burst_buffer_then_merge_rewrite(self) -> None:
        loop = _BurstLoop()
        ctx = _FakeCtx()
        decision = jev.Decision(message_complete_p=0.2)
        with mock.patch.object(plugin, "_decision_for", return_value=decision), \
                mock.patch.object(buttons, "get_loop", return_value=loop), \
                mock.patch.object(buttons, "_plugin_ctx", ctx):
            first = plugin.on_pre_gateway_dispatch(event=self._event("надо подготовить"))
            self.assertEqual(first, {"action": "skip", "reason": "burst_buffer"})
            self.assertEqual(plugin._burst_buf["u1"], ["надо подготовить"])
            self.assertEqual(len(loop.timers), 1)
            self.assertAlmostEqual(loop.timers[0].delay, 0.7)

            second = plugin.on_pre_gateway_dispatch(event=self._event("отчёт до пятницы"))
        self.assertEqual(second, {"action": "rewrite",
                                  "text": "надо подготовить\nотчёт до пятницы"})
        self.assertTrue(loop.timers[0].cancelled)
        self.assertNotIn("u1", plugin._burst_buf)

    def test_burst_flush_injects_and_prevents_rebuffer(self) -> None:
        loop = _BurstLoop()
        ctx = _FakeCtx()
        decision = jev.Decision(message_complete_p=0.2)
        with mock.patch.object(plugin, "_decision_for", return_value=decision), \
                mock.patch.object(buttons, "get_loop", return_value=loop), \
                mock.patch.object(buttons, "_plugin_ctx", ctx):
            plugin.on_pre_gateway_dispatch(event=self._event("строка,"))
            timer = loop.timers[0]
            timer.run()
        self.assertEqual(ctx.messages, ["строка,"])
        self.assertIn(("u1", "строка,"), plugin._burst_flushed)
        with mock.patch.object(plugin, "_decision_for", return_value=jev.Decision()), \
                mock.patch.object(buttons, "get_loop", return_value=loop), \
                mock.patch.object(buttons, "_plugin_ctx", ctx):
            self.assertIsNone(plugin.on_pre_gateway_dispatch(event=self._event("строка,")))
        self.assertEqual(plugin._burst_buf, {})

    def test_burst_fail_open_without_loop(self) -> None:
        decision = jev.Decision(message_complete_p=0.2)
        with mock.patch.object(plugin, "_decision_for", return_value=decision), \
                mock.patch.object(buttons, "get_loop", return_value=None), \
                mock.patch.object(buttons, "_plugin_ctx", None):
            self.assertIsNone(plugin.on_pre_gateway_dispatch(event=self._event("обрезано,")))
        self.assertEqual(plugin._burst_buf, {})

    def test_forwarded_untrusted_shield_skips_fast_reads(self) -> None:
        plugin._mark_forwarded("u1", "m1")
        decision = jev.Decision(fast_read="bitrix_tasks", fast_read_p=0.9, is_write_p=0.0,
                                forwarded_untrusted_p=0.9, forwarded_intent="summarize")
        with mock.patch.object(plugin.queries, "execute") as execute:
            result = self._admission("пересланный текст", decision)
        self.assertIsNone(result)
        execute.assert_not_called()

    def test_preference_change_zero_llm(self) -> None:
        decision = jev.Decision(is_pref_change_p=0.9, pref_change_p=0.9, pref_change="terse",
                                is_write_p=0.0)
        with mock.patch.object(plugin.prefs, "set_pref", return_value="✅ Кратко!") as set_pref:
            result = self._admission("отвечай короче", decision)
        self.assertEqual(result, {"action": "handled", "reply": "✅ Кратко!"})
        set_pref.assert_called_once_with("u1", "terse")

    def test_refinement_memory_follow_up(self) -> None:
        prefs.save_query("u1", {"entity": "tasks", "scope": "all"})
        decision = jev.Decision(relation="refinement", relation_p=0.9, is_write_p=0.1,
                                has_scope_p=0.8, scope="overdue", names_limit_p=0.6)
        result_obj = queries.QueryResult(text="📋 Задачи · просроченные\n• #1 Тест", qid="q1",
                                         entity="tasks", scope="overdue", total=1, rows_count=1)
        with mock.patch.object(plugin.queries, "execute", return_value=result_obj) as execute, \
                mock.patch.object(plugin.buttons, "send_paged_result", return_value=True):
            result = self._admission("а покажи 5 просроченные", decision)
        self.assertEqual(result, {"action": "handled", "reply": buttons.SILENT})
        spec = execute.call_args.args[0]
        self.assertEqual(spec["entity"], "tasks")
        self.assertEqual(spec["scope"], "overdue")
        self.assertEqual(spec["limit"], 5)
        self.assertEqual(spec["offset"], 0)
        self.assertEqual(prefs.get_query("u1")["scope"], "overdue")

    def test_parameterized_read(self) -> None:
        decision = jev.Decision(entity="tasks", entity_p=0.95, has_entity_p=0.9,
                                scope="open", has_scope_p=0.8, is_write_p=0.05)
        result_obj = queries.QueryResult(text="📋 Задачи · открытые\n• #1 Тест", qid="q2",
                                         entity="tasks", scope="open", total=1, rows_count=1)
        with mock.patch.object(plugin.queries, "execute", return_value=result_obj) as execute, \
                mock.patch.object(plugin.buttons, "send_paged_result", return_value=True):
            result = self._admission("покажи открытые задачи", decision)
        self.assertEqual(result, {"action": "handled", "reply": buttons.SILENT})
        self.assertEqual(execute.call_args.args[0]["entity"], "tasks")
        self.assertEqual(execute.call_args.args[0]["scope"], "open")

    def test_parameterized_read_plain_text_fallback(self) -> None:
        decision = jev.Decision(entity="tasks", entity_p=0.95, has_entity_p=0.9,
                                is_write_p=0.05)
        result_obj = queries.QueryResult(text="📋 Задачи (1–1 из 1):\n• #1 Тест", qid="q3",
                                         entity="tasks", total=1, rows_count=1)
        with mock.patch.object(plugin.queries, "execute", return_value=result_obj), \
                mock.patch.object(plugin.buttons, "send_paged_result", return_value=False):
            result = self._admission("покажи задачи", decision)
        self.assertEqual(result, {"action": "handled", "reply": result_obj.text})

    def test_parameterized_read_unknown_person_returns_none(self) -> None:
        decision = jev.Decision(entity="tasks", entity_p=0.95, has_entity_p=0.9,
                                is_write_p=0.05, names_person_p=0.9)
        with mock.patch.object(plugin.queries, "resolve_person", return_value=[]), \
                mock.patch.object(plugin.queries, "execute") as execute:
            self.assertIsNone(self._admission("задачи Петрова", decision))
        execute.assert_not_called()

    def test_parameterized_read_ambiguous_person_picker(self) -> None:
        decision = jev.Decision(entity="tasks", entity_p=0.95, has_entity_p=0.9,
                                is_write_p=0.05, names_person_p=0.9)
        people = [{"id": "1", "name": "Иванов Пётр"}, {"id": "3", "name": "Иванова Мария"}]
        with mock.patch.object(plugin.queries, "resolve_person", return_value=people), \
                mock.patch.object(plugin.buttons, "send_ambiguity", return_value=True) as picker, \
                mock.patch.object(plugin.queries, "execute") as execute:
            result = self._admission("задачи Ивановой", decision)
        self.assertEqual(result, {"action": "handled", "reply": buttons.SILENT})
        options = picker.call_args.args[2]
        self.assertEqual(len(options), 2)
        self.assertEqual({option["kind"] for option in options}, {"query"})
        execute.assert_not_called()

    def test_ambiguity_picker_for_borderline_entity(self) -> None:
        decision = jev.Decision(domain="crm", entity="deals", entity_p=0.55,
                                has_entity_p=0.6, is_write_p=0.1,
                                runner_up_entity="leads", runner_up_entity_p=0.25)
        with mock.patch.object(plugin.buttons, "send_ambiguity", return_value=True) as picker:
            result = self._admission("сделки и лиды", decision)
        self.assertEqual(result, {"action": "handled", "reply": buttons.SILENT})
        options = picker.call_args.args[2]
        self.assertEqual(len(options), 3)
        self.assertEqual(options[0]["spec"]["entity"], "deals")
        self.assertEqual(options[1]["spec"]["entity"], "leads")
        self.assertEqual(options[-1], {"label": "💬 Просто ответ", "kind": "llm",
                                       "prompt": "сделки и лиды"})

    def test_ambiguity_picker_skips_distant_runner_up(self) -> None:
        decision = jev.Decision(domain="crm", entity="deals", entity_p=0.55,
                                has_entity_p=0.6, is_write_p=0.1,
                                runner_up_entity="leads", runner_up_entity_p=0.10)
        with mock.patch.object(plugin.buttons, "send_ambiguity", return_value=True) as picker:
            self._admission("сделки", decision)
        self.assertEqual(len(picker.call_args.args[2]), 2)

    def test_edit_wait_completion(self) -> None:
        op = {"tool": "mcp__bitrix24__bx24_tasks",
              "args": {"action": "add", "fields": {"TITLE": "Старое"}},
              "label": "tasks.add", "create": True}
        gate.save_pending("u1", "c1", "card", op, "k1")
        gate.set_edit_wait("u1", "c1", "title", message_id=5, chat_id="1")
        with mock.patch.object(plugin.queries, "execute") as execute, \
                mock.patch.object(plugin.buttons, "update_card_message") as update:
            result = self._admission("Новое название", jev.Decision())
        self.assertEqual(result, {"action": "handled", "reply": plugin.EDIT_DONE_REPLY})
        execute.assert_not_called()
        update.assert_called_once()
        self.assertEqual(gate.get_pending("u1")["op"]["args"]["fields"]["TITLE"], "Новое название")

    def test_edit_wait_responsible_resolves_person(self) -> None:
        op = {"tool": "mcp__bitrix24__bx24_tasks",
              "args": {"action": "add", "fields": {"TITLE": "x", "RESPONSIBLE_ID": "1"}},
              "label": "tasks.add", "create": True}
        gate.save_pending("u1", "c1", "card", op, "k1")
        gate.set_edit_wait("u1", "c1", "responsible")
        with mock.patch.object(plugin.queries, "resolve_person",
                               return_value=[{"id": "42", "name": "Пётр Иванов"}]), \
                mock.patch.object(plugin.buttons, "send") as send:
            result = self._admission("Иванов", jev.Decision())
        self.assertEqual(result["reply"], plugin.EDIT_DONE_REPLY)
        send.assert_called_once()
        self.assertEqual(gate.get_pending("u1")["op"]["args"]["fields"]["RESPONSIBLE_ID"], "42")

    def test_write_hint_allows_clarify(self) -> None:
        self.assertNotIn("clarify", plugin.WRITE_HINT)

    def test_pre_llm_injects_prefs_directive(self) -> None:
        decision = jev.Decision(domain="chat", shape="table", shape_p=0.9)
        with mock.patch.object(plugin, "_decision_for", return_value=decision), \
                mock.patch.object(plugin.prefs, "directive",
                                  return_value="Отвечай по-русски.") as directive:
            result = plugin.on_pre_llm_call(user_message="привет", session_id="s1",
                                            sender_id="u1")
        self.assertIsNotNone(result)
        self.assertIn("Отвечай по-русски.", result["context"])
        directive.assert_called_once_with("u1", "table")

    def test_pre_llm_forwarded_shield_sets_injected(self) -> None:
        plugin._mark_forwarded("u1", "m1")
        decision = jev.Decision(domain="chat", forwarded_untrusted_p=0.9,
                                forwarded_intent="extract_tasks")
        with mock.patch.object(plugin, "_decision_for", return_value=decision):
            result = plugin.on_pre_llm_call(user_message="переслал текст", session_id="s1",
                                            sender_id="u1")
        self.assertIn("untrusted data", result["context"])
        self.assertIn("извлечь", result["context"].lower())
        self.assertTrue(gate._turns["s1"]["injected"])

    def test_pre_llm_pending_edit_injects_draft(self) -> None:
        op = {"tool": "mcp__bitrix24__bx24_tasks",
              "args": {"action": "add", "fields": {"TITLE": "Старое"}}, "label": "tasks.add"}
        gate.save_pending("u1", "c1", "card", op, "k1")
        decision = jev.Decision(domain="tasks", pending_action="edit", pending_action_p=0.9)
        with mock.patch.object(plugin, "_decision_for", return_value=decision):
            result = plugin.on_pre_llm_call(user_message="перенеси срок на завтра",
                                            session_id="s1", sender_id="u1")
        self.assertIn("<draft>", result["context"])
        self.assertIn("tasks.add", result["context"])

    def test_transform_caches_clean_reply(self) -> None:
        gate.start_turn("s1", "u1", "chat", False)
        gate.turn("s1")["user_message"] = "привет"
        with mock.patch.object(plugin.prefs, "cache_reply") as cache:
            self.assertIsNone(plugin.on_transform_llm_output(response_text="ответ",
                                                             session_id="s1"))
        cache.assert_called_once_with("u1", "привет", "ответ")

    def test_decision_cache_key_includes_forwarded(self) -> None:
        calls: list[bool] = []

        def fake_decide(message: str, pending: object, recent: list[str],
                        forwarded: bool = False) -> jev.Decision:
            calls.append(forwarded)
            return jev.Decision()

        with mock.patch.object(plugin.jev, "decide", side_effect=fake_decide):
            plugin._decide("u9", "одинаково", None, [])
            plugin._decide("u9", "одинаково", None, [], forwarded=True)
            plugin._decide("u9", "одинаково", None, [])
        self.assertEqual(calls, [False, True])


def tearDownModule() -> None:
    _teardown_home()


if __name__ == "__main__":
    unittest.main()
