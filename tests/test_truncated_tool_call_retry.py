"""A native tool call truncated by max_tokens must not end the run silently.

The ticket coder streamed one write_file call carrying a whole HTML page; the
round hit the 4096-token output default, the arguments JSON was cut off
mid-string, `function_call_to_tool_block` returned None, and the round —
having zero converted tool blocks — passed as a "final answer". The coder
"completed" three times while nothing was ever written to disk.

Two fixes pinned here:
* stream_agent_loop feeds the truncation back (SYSTEM NOTE) and lets the
  model redo the action in smaller pieces, capped at _MAX_TRUNCATED_RETRIES.
* the ticket pipeline passes an explicit per-round output budget
  (_STAGE_MAX_TOKENS) instead of inheriting the 4096 default.
"""
import asyncio
import json

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import src.agent_loop as al
import src.ticket_pipeline as tp

_TRUNCATED = [{"name": "bash", "arguments": '{"command": "echo hello'}]  # cut mid-string
_VALID = [{"name": "bash", "arguments": json.dumps({"command": "echo hello"})}]


def _collect(gen):
    async def _run():
        return [c async for c in gen]
    return asyncio.run(_run())


def _patch_common(monkeypatch, exec_calls):
    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)

    async def _fake_exec(block, *a, **k):
        exec_calls.append(block)
        return ("bash", {"output": "ok", "exit_code": 0})
    monkeypatch.setattr(al, "execute_tool_block", _fake_exec, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda *_a, **_k: set(), raising=False)


def _run_loop(monkeypatch, rounds, max_rounds=6):
    """Drive stream_agent_loop; `rounds` maps round number -> native calls
    (None = plain-text answer). Returns (round_messages, llm_calls)."""
    seen_messages = []
    calls = {"n": 0}

    async def _fake_stream(_candidates, messages, **kwargs):
        calls["n"] += 1
        seen_messages.append([dict(m) for m in messages])
        native = rounds.get(calls["n"])
        if native is not None:
            yield f'data: {json.dumps({"type": "tool_calls", "calls": native})}\n\n'
        else:
            yield f'data: {json.dumps({"delta": "All done."})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
    gen = al.stream_agent_loop(
        "https://api.openai.com/v1", "gpt-4o",
        [{"role": "user", "content": "Create the page."}],
        max_rounds=max_rounds,
        relevant_tools={"bash"},
    )
    _collect(gen)
    return seen_messages, calls["n"]


def test_truncated_call_feeds_error_back_and_model_recovers(monkeypatch):
    exec_calls = []
    _patch_common(monkeypatch, exec_calls)
    # Round 1: truncated call. Round 2: the model splits/retries fine. Round 3: answer.
    seen, n_calls = _run_loop(monkeypatch, {1: _TRUNCATED, 2: _VALID})

    # The loop continued past the truncation and the retried call executed.
    assert len(exec_calls) == 1
    assert exec_calls[0].tool_type == "bash"
    # Round 2's request contained the corrective note about the cut-off call.
    round2_texts = " ".join(str(m.get("content")) for m in seen[1])
    assert "CUT OFF" in round2_texts and "bash" in round2_texts


def test_truncated_retries_are_capped(monkeypatch):
    exec_calls = []
    _patch_common(monkeypatch, exec_calls)
    # Every round truncates: 1 initial + _MAX_TRUNCATED_RETRIES retries, then
    # ONE tool-less round to make the model state its conclusion, instead of
    # burning all max_rounds on identical failures. The run must not simply
    # stop after the retries either — a round whose only content is a call
    # that never ran is a preamble, and accepting it as the final answer is
    # how a stage ends up with no usable output at all.
    always = {i: _TRUNCATED for i in range(1, 10)}
    seen, n_calls = _run_loop(monkeypatch, always, max_rounds=8)
    assert exec_calls == []
    assert n_calls == 4  # 1 + 2 retries + 1 forced answer, NOT 8
    final_round = " ".join(str(m.get("content")) for m in seen[3])
    assert "no further tool calls" in final_round


def test_pipeline_passes_output_budget(monkeypatch):
    captured = {}

    async def fake_loop(**kwargs):
        captured.update(kwargs)
        yield f'data: {json.dumps({"delta": "spec text"})}\n\n'
        yield "data: [DONE]\n\n"
    monkeypatch.setattr(al, "stream_agent_loop", fake_loop)

    # (text, usage, exhausted) — the third element arrived with the
    # rounds_exhausted flag; a stage that ran out of rounds is not "done".
    text, _usage, _exhausted = asyncio.run(tp._run_agent(
        system="s", user="u", chat_url="http://x", model="m", headers={},
        owner=None, workspace=None, relevant={"bash"}, disabled=set(),
        max_rounds=5,
    ))
    assert text == "spec text"
    assert captured["max_tokens"] == tp._STAGE_MAX_TOKENS
    assert captured["max_tokens"] > 4096  # the default that truncated write_file
