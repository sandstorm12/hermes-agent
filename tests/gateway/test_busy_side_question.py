"""Tests for gateway/busy_side_question.py — a plain mid-turn question is answered from the
running conversation without interrupting the turn (display.busy_side_question)."""

import asyncio
from unittest.mock import patch

from gateway.busy_side_question import (
    busy_side_question_enabled,
    classify_busy_message,
    maybe_handle_busy_side_question,
)
from gateway.platforms.event import MessageType

HISTORY = [
    {"role": "user", "content": "build the thing"},
    {"role": "assistant", "content": "Looking at the files."},
    {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "read_file"}}]},
    {"role": "tool", "content": "the file body"},
]


class FakeEvent:
    def __init__(self, text, message_type=MessageType.TEXT, internal=False, media_urls=None):
        self.text = text
        self.message_type = message_type
        self.internal = internal
        self.media_urls = media_urls or []

    def get_command(self):
        return None


class FakeSource:
    def __init__(self):
        self.chat_id = "chat-1"
        self.user_id = "user-1"
        self.session_id = "sess-1"


class FakeAdapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append((chat_id, text, metadata))


class FakeAgent:
    def __init__(self):
        self._session_messages = list(HISTORY)
        self.interrupted = []
        self.redirected = []

    def interrupt(self, text=None):
        self.interrupted.append(text)

    def redirect(self, text=None):
        self.redirected.append(text)


class FakeRunner:
    def __init__(self, enabled=True):
        self.adapter = FakeAdapter()
        self.config = {"display": {"busy_side_question": enabled}}
        self.tasks = []

    def _resolve_session_agent_runtime(self, source=None):
        return "model-x", {"provider": "p", "api_key": "***"}

    def _delivery_adapter_for(self, source):
        return self.adapter

    def _reply_metadata(self, event):
        return {"reply_to": 7}

    def _track_background_task(self, coro):
        self.tasks.append(coro)


def _drain(runner):
    tasks = runner.tasks
    runner.tasks = []

    async def _go():
        for task in tasks:
            await task

    asyncio.run(_go())
    return tasks


def _run(runner, event, agent, mode="interrupt"):
    source = FakeSource()
    return asyncio.run(maybe_handle_busy_side_question(
        runner, event, source, "sess-1", agent, mode=mode))


def _with_fake_answer(answer="17:30 in Tehran"):
    calls = []

    def fake(question, history, parent_agent=None, main_runtime=None):
        calls.append({"question": question, "history": history,
                      "parent_agent": parent_agent, "main_runtime": main_runtime})
        return answer

    return calls, patch("agent.side_question.answer_side_question", fake)


class TestClassify:
    def test_plain_questions_are_side(self):
        assert classify_busy_message("what time is it in Tehran?") == ("side", "what time is it in Tehran?")
        assert classify_busy_message("How does the scoring work?") == ("side", "How does the scoring work?")
        assert classify_busy_message("which port does it use?") == ("side", "which port does it use?")
        assert classify_busy_message("why is the run slow") == ("side", "why is the run slow")

    def test_explicit_prefix_is_side(self):
        assert classify_busy_message("/btw what's the score?") == ("side", "what's the score?")
        assert classify_busy_message("/ask how many rows?") == ("side", "how many rows?")

    def test_corrections_are_not_side(self):
        assert classify_busy_message("no, use the other file instead") == ("interrupt", "")
        assert classify_busy_message("stop") == ("interrupt", "")
        assert classify_busy_message("why did you pick that? change it to X") == ("interrupt", "")
        assert classify_busy_message("actually don't run it yet") == ("interrupt", "")
        assert classify_busy_message("wait, revert that") == ("interrupt", "")

    def test_other_messages_are_not_side(self):
        assert classify_busy_message("") == ("interrupt", "")
        assert classify_busy_message("   ") == ("interrupt", "")
        assert classify_busy_message("run the tests") == ("interrupt", "")
        assert classify_busy_message("x" * 300) == ("interrupt", "")
        assert classify_busy_message("x" * 300 + "?") == ("interrupt", "")
        assert classify_busy_message("/btw ") == ("interrupt", "")


class TestDispatch:
    def test_side_question_answers_without_interrupting(self):
        runner, agent = FakeRunner(), FakeAgent()
        calls, fake = _with_fake_answer()
        with fake:
            handled = _run(runner, FakeEvent("what time is it in Tehran?"), agent)
            _drain(runner)
        assert handled is True
        assert len(calls) == 1
        assert calls[0]["question"] == "what time is it in Tehran?"
        assert calls[0]["history"] == HISTORY  # the running conversation, mid-turn tail included
        assert calls[0]["parent_agent"] is agent
        assert calls[0]["main_runtime"]["model"] == "model-x"
        assert len(runner.adapter.sent) == 1
        chat_id, text, metadata = runner.adapter.sent[0]
        assert chat_id == "chat-1"
        assert "17:30 in Tehran" in text
        assert metadata == {"reply_to": 7}
        assert agent.interrupted == [] and agent.redirected == []

    def test_two_side_questions_in_a_row(self):
        runner, agent = FakeRunner(), FakeAgent()
        calls, fake = _with_fake_answer()
        with fake:
            assert _run(runner, FakeEvent("what is the score?"), agent) is True
            assert _run(runner, FakeEvent("and when is the next run?"), agent) is True
            _drain(runner)
        assert [c["question"] for c in calls] == ["what is the score?", "and when is the next run?"]
        assert len(runner.adapter.sent) == 2
        assert agent.interrupted == []

    def test_flag_off_keeps_todays_behaviour(self):
        runner, agent = FakeRunner(enabled=False), FakeAgent()
        calls, fake = _with_fake_answer()
        with fake:
            handled = _run(runner, FakeEvent("what time is it in Tehran?"), agent)
        assert handled is False
        assert calls == []
        assert runner.adapter.sent == []

    def test_flag_reads_display_busy_side_question(self):
        assert busy_side_question_enabled(FakeRunner(enabled=True)) is True
        assert busy_side_question_enabled(FakeRunner(enabled=False)) is False

    def test_correction_still_interrupts(self):
        runner, agent = FakeRunner(), FakeAgent()
        calls, fake = _with_fake_answer()
        with fake:
            handled = _run(runner, FakeEvent("no, use the other file instead"), agent)
        assert handled is False
        assert calls == []

    def test_steer_or_queue_mode_is_not_hijacked(self):
        runner, agent = FakeRunner(), FakeAgent()
        calls, fake = _with_fake_answer()
        with fake:
            assert _run(runner, FakeEvent("what time is it?"), agent, mode="steer") is False
            assert _run(runner, FakeEvent("what time is it?"), agent, mode="queue") is False
        assert calls == []

    def test_attachments_and_non_text_are_not_side(self):
        runner, agent = FakeRunner(), FakeAgent()
        calls, fake = _with_fake_answer()
        with fake:
            assert _run(runner, FakeEvent("what is this?", media_urls=["/tmp/a.png"]), agent) is False
            assert _run(runner, FakeEvent("what is this?", message_type=MessageType.VOICE), agent) is False
            assert _run(runner, FakeEvent("what is this?", internal=True), agent) is False
        assert calls == []


class TestWiring:
    """The two gateway busy handlers call the side-question hook BEFORE their interrupt path."""

    def test_run_inbound_hook_precedes_interrupt(self):
        from pathlib import Path
        text = Path("gateway/run_inbound.py").read_text()
        hook = text.index("maybe_handle_busy_side_question(\n            self, event, source, _quick_key")
        interrupt = text.index("await self._hm_busy_interrupt(event, source, running_agent, _quick_key)")
        assert hook < interrupt

    def test_run_busy_hook_precedes_steer_resolution(self):
        from pathlib import Path
        text = Path("gateway/run_busy.py").read_text()
        hook = text.index("maybe_handle_busy_side_question(\n            self, event, event.source, session_key")
        steer = text.index("_resolve_busy_steer_or_redirect(event, session_key, effective_mode, running_agent)")
        assert hook < steer
