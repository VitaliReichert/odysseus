"""An unexecutable tool call must not silently end the run.

Every native call in a round can fail to convert for two very different
reasons, and the loop used to assume the first one for both:

* the arguments JSON was CUT OFF by max_tokens — retry in smaller pieces, and
* the tool is NOT REGISTERED at all — no retry can ever fix that.

Telling a model its ticket_lookup call was "cut off before its arguments were
complete" makes it re-emit the identical call. After the two retries the round
— which has zero tool blocks — passed as a "final answer", so the run ended on
its opening sentence: the Reviewer produced 48 characters ("I'll start by
orienting myself in the workspace."), no MET/NOT MET lines and no VERDICT, and
the ticket was parked.

Pinned here: the note names the real cause and lists the tools that DO exist,
and once the retries are gone the model is forced to write a final answer with
tools switched off instead of the run ending on a preamble.
"""
import asyncio
import json

import src.agent_tools  # noqa: F401  (import first: tool_schemas circular import)

import src.agent_loop as al

# A name that is not — and should never become — a registered tool. Using a
# real one would make this test silently stop testing anything the day that
# tool is wired up, which is exactly what happened to ticket_lookup.
_UNKNOWN = [{"name": "board_lookup_v2", "arguments": "{}"}]
_TRUNCATED = [{"name": "bash", "arguments": '{"command": "echo hello'}]  # cut mid-string


def _collect(gen):
    async def _run():
        return [c async for c in gen]
    return asyncio.run(_run())


def _run_loop(monkeypatch, rounds, max_rounds=8, relevant_tools=None):
    """Drive stream_agent_loop; `rounds` maps round number -> native calls
    (None = plain-text answer). Returns (per-round messages, round count, chunks)."""
    seen_messages = []
    calls = {"n": 0}

    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    # owner=None reads as an anonymous/public caller, which blocks the shell and
    # file tools before they ever reach the schema list. A pipeline stage runs
    # as a real owner, so keep the schemas the run is actually given.
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda _owner: set(), raising=False)

    async def _fake_exec(block, *a, **k):
        return ("bash", {"output": "ok", "exit_code": 0})
    monkeypatch.setattr(al, "execute_tool_block", _fake_exec, raising=False)

    async def _fake_stream(_candidates, messages, **kwargs):
        calls["n"] += 1
        seen_messages.append([dict(m) for m in messages])
        native = rounds.get(calls["n"])
        if native is not None:
            yield f'data: {json.dumps({"delta": "I will start by orienting myself."})}\n\n'
            yield f'data: {json.dumps({"type": "tool_calls", "calls": native})}\n\n'
        else:
            yield f'data: {json.dumps({"delta": "MET: the button exists.\\nVERDICT: PASS"})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "stream_llm_with_fallback", _fake_stream, raising=False)
    chunks = _collect(al.stream_agent_loop(
        "https://api.openai.com/v1", "gpt-4o",
        [{"role": "user", "content": "Review the change."}],
        max_rounds=max_rounds,
        relevant_tools=relevant_tools or {"bash", "read_file"},
    ))
    return seen_messages, calls["n"], chunks


def _texts(messages):
    return " ".join(str(m.get("content")) for m in messages)


def test_unknown_tool_is_reported_as_unavailable_not_as_truncated(monkeypatch):
    """The corrective note must state the real cause and name real tools."""
    seen, _n, _chunks = _run_loop(monkeypatch, {1: _UNKNOWN})

    round2 = _texts(seen[1])
    assert "NOT available in this run" in round2, round2
    assert "board_lookup_v2" in round2
    # The misdiagnosis that made the model repeat the same impossible call.
    assert "CUT OFF" not in round2
    # It is told what it CAN call, so it has somewhere to go.
    assert "bash" in round2 and "read_file" in round2


def test_model_recovers_after_being_told_the_tool_does_not_exist(monkeypatch):
    """One bad call must not cost the run — round 2 answers normally."""
    seen, n_calls, chunks = _run_loop(monkeypatch, {1: _UNKNOWN})

    assert n_calls == 2
    body = "".join(chunks)
    assert "VERDICT: PASS" in body


def test_run_is_forced_to_a_final_answer_instead_of_ending_on_a_preamble(monkeypatch):
    """When every retry is spent, the model answers with tools switched off."""
    always = {i: _UNKNOWN for i in range(1, 12)}
    seen, n_calls, _chunks = _run_loop(monkeypatch, always, max_rounds=8)

    # 1 initial + 2 unknown-tool retries + 1 forced tool-less answer round,
    # NOT all 8 rounds and NOT a silent stop after 3.
    assert n_calls == 4, f"expected a forced final round, got {n_calls} rounds"
    final = _texts(seen[3])
    assert "no further tool calls" in final
    assert "final answer" in final
    # The forced round must actually go out without tools, or the model just
    # emits the same impossible call again.
    assert not seen[3][-1].get("tool_calls")


def test_truncated_call_still_gets_the_truncation_note(monkeypatch):
    """The original max_tokens path keeps its own (correct) diagnosis."""
    seen, _n, _chunks = _run_loop(monkeypatch, {1: _TRUNCATED})

    round2 = _texts(seen[1])
    assert "CUT OFF" in round2 and "bash" in round2
    assert "NOT available in this run" not in round2


def test_missing_required_argument_is_not_reported_as_truncation(monkeypatch):
    """An empty `path` is complete JSON — there is nothing to split up."""
    empty_path = [{"name": "read_file", "arguments": '{"path": ""}'}]
    seen, _n, _chunks = _run_loop(monkeypatch, {1: empty_path})

    round2 = _texts(seen[1])
    assert "WITHOUT the argument it cannot run without" in round2
    assert "read_file" in round2
    assert "CUT OFF" not in round2
