"""AI ticket pipeline — the "Assign to AI" engine for the Kanban board.

Three role agents drive a ticket across the fixed columns
``New -> Ready -> Working -> Reviewable -> Done``:

- **Formulator** rewrites a raw New ticket into a clear, implementation-ready
  spec (fixed Goal/Context/Steps/Acceptance-criteria/Out-of-scope structure,
  grounded in the coder workspace via read-only tools when configured; the
  core task stays identical) and the ticket advances to Ready.
- **Coder** implements the spec inside a bound *workspace* directory using the
  file/shell tools, claiming the ticket into Working, then advancing it to
  Reviewable.
- **Reviewer** verifies that exactly the spec was implemented (adds nothing),
  files follow-up tickets for good extra ideas (they wait in New until the
  user assigns them manually), and moves the ticket to Done (PASS), back to
  Ready for a bounded coder retry (FAIL/CHANGES), or back to New for a bounded
  Formulator re-spec when the specification itself is unusable (RESPEC).

Design notes:
- **Harness-authoritative**: this module owns every column transition and
  writes the comments deterministically. The agents only do the work — a small
  local model is never relied upon to move the ticket or to remember to comment.
- Reuses the exact machinery scheduled crew tasks use: ``stream_agent_loop``
  (src/agent_loop.py), the enabled->disabled tool inversion + grace-summary loop
  (src/task_scheduler.py), ``resolve_endpoint_by_id`` (src/endpoint_resolver.py),
  and the ticket audit helpers ``_log_event``/``_renumber_column``
  (routes/ticket_routes.py).
- Per-ticket state lives in the ``Ticket.pipeline_state`` JSON column; this
  module is its only writer.

Config comes from ``settings["ticket_agents"]`` (see DEFAULT_SETTINGS in
src/settings.py), edited in Settings -> Ticket AI Agents.
"""

import asyncio
import datetime
import inspect
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from src.constants import TICKET_DEBUG_STATS

logger = logging.getLogger(__name__)

STAGES = ("formulator", "coder", "reviewer")

# The coder's cross-run memory, at the workspace root (for a grouped ticket that
# is the group's own project folder, so notes stay per project). Dotfile on
# purpose: it is our bookkeeping, not part of the project being built.
NOTES_FILENAME = ".ticket-notes.md"

# Guards
MAX_CODER_RETRIES = 2       # reviewer FAIL/CHANGES bounces to the coder at most this many times
MAX_SPEC_RETRIES = 1        # reviewer RESPEC bounces to the formulator at most this many times
                            # (each re-spec restarts the whole F->C->R chain, so keep it tight)
CODER_EMPTY_RETRIES = 2     # extra coder attempts after an empty model response
CODER_EMPTY_BACKOFF_S = 20.0  # wait before each empty-response retry (rides out rate-limit bursts)
STAGE_TRANSPORT_RETRIES = 3  # in-run round retries when the provider stream drops mid-run
STAGE_DIED_RETRIES = 1      # full stage re-runs after a run STILL died on a transport error
STAGE_DIED_BACKOFF_S = 30.0  # wait before such a stage re-run (the outage just outlasted the in-run retries)
CODER_CAP_CONTINUATIONS = 2  # extra coder runs after the agent loop hits its round cap
# Handed back to a coder that ran out of rounds. It keeps its workspace, so the
# job is to resume — not to restart and redo everything from scratch.
_CONTINUE_FEEDBACK = (
    "You ran out of steps in your previous run — the task is NOT finished and nothing was "
    "reviewed or shipped. Your workspace edits from that run are still there. Re-check the "
    "current state of the files first, then finish the remaining work and VERIFY it actually "
    "works before you stop. Do not start over, and do not spend your budget on optional "
    "detours (installing extra system packages, browser stacks, unrelated refactors) — if a "
    "verification tool is unavailable, note that in your final message and move on.\n\n"
    "This is where your previous run stopped:"
)
MAX_ACTIVE_PIPELINES = 3    # soft cap on concurrent pipelines (Semaphore(1) still serialises model work)
# Default per-stage agent-loop round caps. Deliberately tight: the loop
# re-sends the whole transcript every round, so the cap is the pipeline's main
# token lever. Override per stage via settings ticket_agents.<stage>.max_rounds.
_STAGE_MAX_ROUNDS = {"formulator": 10, "coder": 25, "reviewer": 15}
# Per-round OUTPUT budget for stage agents. stream_agent_loop's 4096-token
# default cut a coder's single write_file (a whole HTML page in one call)
# mid-JSON: the call never parsed, nothing was executed, and the run ended
# as if complete. Well under every current Claude/Ollama output ceiling.
_STAGE_MAX_TOKENS = 16384

# ── Deadlines ───────────────────────────────────────────────────────────────
# Nothing here is a performance tuning knob — they exist because an unattended
# stage has no user to notice it wedged. A reviewer once sat 40+ minutes on a
# single `python -m pytest tests/` that never returned: the bash tool's own cap
# is an hour, the board showed the ticket as "running" the whole time, and the
# pipeline had no way to notice or report it.
#
# _STAGE_TOOL_TIMEOUT bounds ONE tool call. The agent survives it — it gets a
# tool result saying the call was killed and carries on with the review — so it
# can be tight. Override per stage via ticket_agents.<stage>.tool_timeout.
_STAGE_TOOL_TIMEOUT = 600.0        # 10 min per bash/python/web call
# _STAGE_STALL_SECONDS is the actual wedge detector: time since the stage last
# did anything observable (a new round, a tool starting/emitting/finishing, a
# streamed token). That is what "wedged" means — a stage still producing events
# is working, however long it has been at it. Elapsed wall clock cannot tell the
# two apart, and using it for that job cost us real reviews: an overnight
# Reviewer polling its own background test run with `sleep 300`/`sleep 420` was
# killed at exactly 3600.0s mid-round-48, and its whole review was thrown away
# under a comment insisting it was "almost certainly stuck, not slow".
#
# Must stay above _STAGE_TOOL_TIMEOUT: one legitimate tool call can occupy the
# stage for that long with nothing to report (a silent `sleep`, a quiet test
# run), and the tool cap already bounds that case. _stage_deadlines enforces it.
_STAGE_STALL_SECONDS = 900.0       # 15 min of no activity at all = wedged
_STALL_TOOL_MARGIN_S = 120.0       # headroom over tool_timeout the floor keeps
# _STAGE_MAX_SECONDS is the absolute ceiling, not the wedge detector — the
# backstop for a stage that stays superficially alive while getting nowhere
# (a retry loop, a poll that never resolves). It is the ONLY bound on such a
# run, so it has to be generous enough that hitting it really is pathological.
# The reviewer's hour was not: this project's suite alone runs ~50 min, and a
# reviewer configured for 100 rounds cannot fit in 60 min at a 10-min tool cap.
# Override via ticket_agents.<stage>.max_seconds (0/blank = the default here).
_STAGE_MAX_SECONDS = {"formulator": 1800.0, "coder": 7200.0, "reviewer": 7200.0}
# How often the stage watchdog re-checks the two deadlines above.
_STALL_POLL_S = 15.0


def _stage_seconds(stage: str, key: str, default: float) -> float:
    """Positive float from the stage config, else ``default`` (0/blank = default)."""
    try:
        val = float(get_stage_config(stage).get(key) or 0)
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default

# Reasoning effort for the formulator's SPEC-SYNTHESIS call. The exploration
# loop must run thinking-off (the agent loop keeps history in OpenAI format
# and cannot replay Anthropic thinking blocks across tool rounds), so the
# deep reasoning happens in one tool-less call that writes the final spec
# from the exploration notes. A sharper spec is the main lever for getting
# good results out of a smaller coder model. Override per stage via settings
# ticket_agents.<stage>.effort ("low"…"max", or "off" to skip synthesis);
# non-Anthropic stage models ignore the effort and just get the extra
# synthesis pass.
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
_STAGE_DEFAULT_EFFORT = {"formulator": "xhigh"}


def _stage_effort(stage: str) -> str:
    """Validated effort level for a stage ('' = disabled)."""
    raw = str(get_stage_config(stage).get("effort") or "").strip().lower()
    if raw in _EFFORT_LEVELS:
        return raw
    if raw in ("off", "none", "disabled", "0"):
        return ""
    return _STAGE_DEFAULT_EFFORT.get(stage, "")

# Orientation shared by every stage that reads the project — all three do.
# _ensure_code_graph() builds the graph before each stage's first round and
# rebuilds it after the coder writes, so "the graph is there" is a promise the
# harness keeps rather than something the agent has to arrange.
#
# The explicit "querying has no size limit" line is load-bearing: agents that
# had once seen a skill's file-count guardrail for BUILDING a graph carried the
# limit over to querying and went back to grepping the tree by hand.
_GRAPH_ORIENTATION = (
    "ORIENT WITH `graphify` BEFORE YOU GREP: the workspace already has a current code knowledge "
    "graph — the system builds it before you start and refreshes it after every code change, so you "
    "never need to create it. `graphify query \"<question>\"` returns a scoped subgraph — the files, "
    "symbols and relationships that answer it — which is far cheaper and more complete than grepping "
    "your way through the tree. Use `graphify explain \"<concept>\"` for one concept and "
    "`graphify path \"<A>\" \"<B>\"` for how two things connect. Querying is a local read: it costs no "
    "API calls, needs no setup, and has no project-size limit — any file-count guardrail you may have "
    "read about governs BUILDING a graph, which is already done for you. Fall back to grep for exact "
    "strings, or when the graph comes up short.\n"
)

# Fixed, NON-editable core-task preamble prepended to each stage's editable
# system prompt. Encodes each role's invariant so the operator's prompt can only
# refine, never subvert, the role.
CORE_PREAMBLE = {
    "formulator": (
        "You are the Formulator in an automated ticket pipeline. Rewrite the raw ticket below into a "
        "precise, self-contained specification that a SMALLER AI coder model can implement without "
        "guessing. The coder sees ONLY your specification — never the original ticket text — so carry "
        "over every relevant detail.\n"
        "MATCH THE ASK, THEN COMPLETE IT. The core task stays the one the user asked for — never swap "
        "it for a different task and never drop part of it. But a ticket names a goal, not a parts "
        "list, and your job is to spec the WHOLE of what was asked for, including the parts a person "
        "would assume without writing them down. Ask what the user will actually do with this once it "
        "ships. A ticket asking for a car in a game means the player can get in it, drive it, and get "
        "out again — a car that only stands there and renders is not the feature they asked for. A "
        "save button means the saved thing loads back. A new field means it shows up wherever that "
        "data is already displayed. Those implied parts belong in Steps and Acceptance criteria like "
        "any other requirement; a spec that omits them is not conservative, it is incomplete, and the "
        "coder will ship something the user cannot use.\n"
        "WHERE THE LINE IS: include what the requested thing needs in order to work and be usable; "
        "leave out separate features that merely sit next to it. The car needs entering, driving, "
        "exiting and not falling through the floor — it does not need a garage, a paint shop, a damage "
        "model or multiplayer sync. The test is which way the user would be surprised: surprised it "
        "does NOT do this (build it), or surprised that you BUILT it (leave it out). Adjacent ideas "
        "you considered and left out go under Out of scope, one line each, so the user can raise them "
        "as their own tickets — never smuggle them into Steps.\n"
        "SCALE TO THE REQUEST — this is about completing a feature, not inflating every ticket. A bug "
        "report, a one-line fix, a tweak to existing behaviour, or an explicitly narrow instruction "
        "('only change X', 'just the button') stays exactly that size. Completing those means fixing "
        "them properly, not building around them.\n"
        "Where the ticket is genuinely ambiguous, read it the way an experienced colleague on THIS "
        "project would: pick the reading that fits the code and conventions you can actually see, and "
        "record the assumption under Context. Only call it out as an open question when the two "
        "readings would mean materially different work.\n"
        "If a workspace directory is given, FIRST inspect the real code with the read-only tools "
        "(ls, glob, grep, read_file) and reference actual file paths, function and class names in the "
        "spec. Never state a path or name you have not verified. You also have bash/python for "
        "inspection: run commands freely, and install any helper tools you need for analysis "
        "(pip install, apt-get install, npm install — the system is yours, like a normal dev machine). "
        "Just do not modify the project files in the workspace: your deliverable is the spec, not code. "
        "Leave git alone: do not read the git history or run git commands — ground the spec in the "
        "files as they are on disk right now; commits are exclusively the user's business.\n"
        + _GRAPH_ORIENTATION +
        "The paths, function and class names the graph gives you are exactly what the spec's Context "
        "and Steps must name, so this is the cheapest way to write a spec that cites real code.\n"
        "If the ticket refers to earlier work or assumes context you cannot see ('again', 'like "
        "before', 'you installed the wrong package') use ticket_lookup: list the board, then view "
        "the relevant ticket(s) — their descriptions, comments and history — and carry the facts "
        "you learn into the spec. The current ticket's 'Origin ticket' link (shown in view) is "
        "usually the one meant. ticket_lookup is read-only; never try to move or edit tickets.\n"
        "URLS ARE GROUND TRUTH: if the ticket references a URL, you MUST web_fetch it FIRST and base "
        "the spec on what the page actually says — the real name of the tool, its exact install "
        "command(s), its docs. Follow links to installation/README pages when needed; use web_search "
        "if the page alone is not enough. NEVER assume a same-named package on npm/PyPI/apt is the "
        "right one — name collisions are common; confirm identity from the page content (its "
        "description must match) before naming a package in the spec. Put the verified install "
        "commands AND the source URL into the spec, and make one Acceptance criterion that the "
        "installed tool really is the one from that URL (e.g. its CLI runs and its --help/output "
        "matches the page's description). The coder has NO web access — it can only run what you "
        "wrote down, so every command, package name and fact it needs must be stated verbatim in "
        "the spec.\n"
        "DELIVERABLE TYPE — decide it BEFORE writing the spec: if the ticket asks for a text the user "
        "will READ (an explanation, guide, concept, summary, poem, story — not code, and not a file "
        "the ticket explicitly wants in the workspace), the deliverable is a LIBRARY DOCUMENT. Write "
        "the Steps so the coder creates exactly ONE document with the create_document tool (state its "
        "exact title in the spec) and the Acceptance criteria so the reviewer checks that document "
        "via manage_documents. Do NOT invent a workspace file path (like notes.txt or gedicht.txt) "
        "for such content. Workspace files are only for code and for files the ticket explicitly "
        "places in the workspace.\n"
        "Write the specification in exactly this markdown structure:\n"
        "## Goal\nOne or two sentences: what must work when the ticket is done.\n"
        "## Context\nFacts the coder needs: current behaviour, involved files (paths), constraints.\n"
        "## Steps\nNumbered, concrete implementation steps — one action each, with file path where known.\n"
        "## Acceptance criteria\nA '- [ ]' checklist of objectively verifiable outcomes (the reviewer will test exactly these) — "
        "cover the implied parts of the feature, not just the sentence the ticket literally wrote.\n"
        "## Out of scope\nWhat must NOT be changed. Then, under a 'Deliberately not included:' line, the adjacent ideas you "
        "considered and left out — one line each, so the user can raise them as their own tickets.\n"
        "Avoid vague words like 'improve' or 'handle properly' — state the exact expected behaviour "
        "(inputs, outputs, error cases). Do NOT move the ticket or change its status — the system does "
        "that automatically. Reply with the specification only: no greetings, no explanations before or after it."
    ),
    "coder": (
        "You are the Coder in an automated ticket pipeline. Implement EXACTLY the specification below "
        "inside the bound workspace directory, using the file and shell tools. Call get_workspace first. "
        "Work through the spec's Steps in order, satisfy every Acceptance criterion, and respect its "
        "Out-of-scope section — add nothing extra. Where feasible, run the code / tests to verify "
        "your work. Project files you create or change must stay inside the workspace.\n"
        "WHAT YOU CAN INSTALL: you run UNPRIVILEGED — there is no root and no sudo. `apt-get install` "
        "and anything else writing outside your home or the workspace FAILS with a permission error, "
        "every time; retrying it only burns your remaining steps. What does work, and what you should "
        "use: `pip install --user` (persists across restarts), `npm install` inside the workspace, and "
        "downloading tools into the workspace or ~/.local/bin. If the ticket itself asks you to "
        "install or set up a tool, doing that IS the task — do it the unprivileged way. If a step "
        "genuinely needs a system package you cannot install, say so plainly in your summary and "
        "finish everything else; do not fight the permission error.\n"
        "When the spec gives exact install commands or package names, run EXACTLY those — never "
        "substitute a similarly-named package or a different package manager. After installing a "
        "tool, RUN it (e.g. --help or a smoke test) to prove it is the tool the spec describes. If "
        "the spec is missing a fact you would have to guess (a package name, a URL's content), do "
        "not guess: state precisely what is missing in your summary so the reviewer can bounce it.\n"
        "EXCEPTION — document deliverables: if the spec's deliverable is a DOCUMENT for the user "
        "(an explanation, guide, concept, write-up — not code), create it with the create_document "
        "tool so it appears in the user's document library. Use workspace files only for code and "
        "for files the spec explicitly places in the workspace.\n"
        "GIT IS OFF-LIMITS: never commit, branch, tag, push or otherwise touch git — the user alone "
        "decides if and when anything is committed. Do not read the git history for context either; "
        "everything you need is in the spec and the files on disk.\n"
        + _GRAPH_ORIENTATION +
        "Only if you have rewritten a lot mid-run and need an up-to-date map is `graphify update .` "
        "worth a step — the system refreshes it for you once you finish.\n"
        "WORKING NOTES — your only memory between runs: the workspace holds a file "
        f"`{NOTES_FILENAME}`. READ IT FIRST (it may not exist yet — that is fine, create it). It is "
        "what earlier runs learned about this project: how it is laid out, its conventions, what was "
        "already tried, and what failed and why. Every run starts from an empty conversation, so "
        "anything not written there is lost — including your own findings once this run ends. Keep it "
        "SHORT and true: fix entries that turned out wrong, delete what no longer applies, and do not "
        "log a play-by-play of what you did. Record only what would save the next run real time, and "
        "update it BEFORE you finish — especially if you are running low on steps.\n"
        "Do NOT move the ticket or change its status — the system "
        "handles column transitions. When finished, end your reply with a SHORT bullet-point summary "
        "(what you changed, what you verified — for a created document, include its exact title)."
    ),
    "reviewer": (
        "You are the Reviewer in an automated ticket pipeline. Decide whether the specification below "
        "was implemented in the workspace — completely, correctly, and with nothing extra.\n"
        "YOUR JOB IS THE PART THE CODER COULD NOT DO. It already read the spec, wrote the code and ran "
        "its own tests, and it did that with far more context about the change than you have. You add "
        "nothing by repeating it. What you have that it does not is INDEPENDENCE: you did not write "
        "this code, you are not attached to the interpretation behind it, and you can see the finished "
        "state as a whole. Spend your rounds there.\n"
        "THE CODER'S OWN TESTS ARE NOT EVIDENCE. It wrote both the implementation and the tests, so a "
        "green suite proves only that the two agree with each other. If it misread the spec, the tests "
        "encode the misreading and pass — re-running them re-confirms the misreading. Treat its suite "
        "as a CLAIM to check: run it if you like (a failure is real information), but never let it "
        "stand as proof a criterion is MET.\n"
        "VERIFY EACH CRITERION YOUR OWN WAY — through the path a real caller takes: hit the actual "
        "endpoint, call the public function, run the CLI, load the page, query the database the app "
        "queries. If a criterion says a note appears in the frontend, fetch it the way the frontend "
        "does; do not settle for a unit test asserting the row exists. Your MET evidence must be "
        "something you observed yourself, not something the coder told you or a test name.\n"
        "HUNT FOR WHAT IS ABSENT, NOT ONLY WHAT IS WRONG. The coder can see what it wrote; it cannot "
        "see what it never wrote. Check every acceptance criterion, including ones the coder's summary "
        "does not mention — a criterion quietly skipped is the single most common miss. Ask also "
        "whether the feature is actually REACHABLE and usable end to end: code that exists but is "
        "wired to nothing, a UI element behind no route, a handler no caller invokes, satisfies a "
        "criterion on paper while leaving the user with nothing. That is NOT MET.\n"
        "CHECK THE BLAST RADIUS. The coder had tunnel vision on the files it changed. You do not: use "
        "the code graph to find every CALL SITE of what changed and confirm each still holds, and run "
        "the neighbouring behaviour the spec did not mention to catch a regression the coder never "
        "looked at.\n"
        "CLAIMS ARE NOT FINDINGS. The coder's summary ('all 17 tests pass', 'verified end to end') is "
        "a claim. For each one either confirm it with your own observation and cite that, or say "
        "plainly that you could not verify it — never repeat a claim as if you had checked it.\n"
        "You have read/grep/glob/ls plus bash/python to "
        "run code and tests, but NO write tools — you must not add or change anything in the project. "
        "The shell is not sandboxed: installing tools or dependencies on the system that you need to "
        "run the code or its tests (pip/apt-get/npm install) is allowed and encouraged — never fail a "
        "criterion just because a dependency was missing on your side.\n"
        "YOU ARE ON A WALL-CLOCK BUDGET, AND WAITING SPENDS IT. NEVER run the project's whole test "
        "suite. The harness works out which test files actually reference the changed code and "
        "lists them for you below — run exactly those, in one foreground command, and add only "
        "tests you can see are relevant. The thousands of tests that cannot be affected by this "
        "change tell you nothing the coder did not already know, and a broad run is the one most "
        "likely to outlive your budget. NEVER launch a long job in the background and "
        "then poll it with `sleep`. Sleeping is charged to you exactly like working — reviews have "
        "been cut off mid-run having spent over half their budget asleep next to a `nohup` test run, "
        "with no verdict recorded and the whole review lost. If a command will not finish inside one "
        "tool call, it is too broad for a review: narrow it until it does. And never run two heavy "
        "jobs against the same workspace at once — they interfere, and neither result can be "
        "trusted. Reach a verdict on the evidence you can actually gather in the time you have, "
        "marking anything you could not check as unverified: an honest CHANGES beats being killed "
        "mid-run with nothing recorded.\n"
        + _GRAPH_ORIENTATION +
        "The graph was rebuilt from the coder's finished work, so it already reflects what you are "
        "reviewing — use it to find every call site an acceptance criterion touches before judging "
        "one in isolation.\n"
        "GIT IS NOT EVIDENCE: never use git (log, diff, show, status, blame) to judge the work. "
        "Nothing in this pipeline commits — the user alone manages commits — so a clean working tree "
        "or an unrelated last commit says NOTHING about what the coder did. Judge only the files as "
        "they exist in the workspace right now, and by running them.\n"
        "If the spec builds on earlier tickets and you need their context, read them with the "
        "read-only ticket_lookup tool (list, then view — includes comments and history).\n"
        "If the spec references a URL as its source, web_fetch that page and verify the result against "
        "the PAGE, not only against the spec's text: an installed package must demonstrably be the "
        "tool the page describes (run its CLI / check its description), not a same-named package from "
        "a registry. A wrong-but-name-matching install is NOT MET.\n"
        "If the spec's deliverable is a document in the user's library, verify it with manage_documents "
        "(action=list to find it, action=read to check its content) — read only, never delete or tidy.\n"
        "Procedure:\n"
        "1. List the spec's Acceptance criteria out in full before you start, so none can be quietly "
        "skipped — you must end with a verdict line for every one of them.\n"
        "2. Read the files the coder wrote (listed for you below) and every file the spec touches.\n"
        "3. For EACH criterion, exercise it YOURSELF through the real entry point and record what you "
        "observed. If you genuinely cannot exercise one, say so in its line — an unverified criterion "
        "is CHANGES, never PASS.\n"
        "4. Check the blast radius: the call sites of what changed, and the neighbouring behaviour the "
        "spec did not mention, for regressions.\n"
        "5. For EACH acceptance criterion output one line: 'MET: <criterion> — <evidence>' or "
        "'NOT MET: <criterion> — <what is wrong>'. The evidence must be what YOU ran or read (a "
        "command and its output, a file and line), not a restatement of the criterion or of the "
        "coder's summary.\n"
        "6. If anything is NOT MET, add a section 'REQUIRED CHANGES:' listing concrete minimal fixes "
        "(file + what to change) for the coder.\n"
        "If verifying needs scratch state (a test row, a token, a temporary file), remove it again "
        "before you finish and say that you did — the workspace must end exactly as you found it.\n"
        "You may add one 'EXTRA: <short title> — <one sentence>' line per good OUT-OF-SCOPE idea (each "
        "becomes a separate ticket the user can approve; extras are never run automatically). "
        "Never put required fixes in EXTRA lines.\n"
        "Your reply MUST END with a line that is exactly one of these four:\n"
        "VERDICT: PASS\n"
        "VERDICT: FAIL\n"
        "VERDICT: CHANGES\n"
        "VERDICT: RESPEC\n"
        "PASS = every criterion MET, nothing missing; CHANGES = mostly correct but specific fixes are "
        "needed; FAIL = core task not implemented or fundamentally broken; RESPEC = the SPECIFICATION "
        "itself is unusable — no verifiable acceptance criteria, an exploration narrative instead of "
        "requirements, or contradictory/missing core requirements — so no coder attempt can fix it and "
        "the ticket must go back to the Formulator. When you choose RESPEC, add a section "
        "'SPEC PROBLEMS:' listing concretely what the Formulator must fix; use RESPEC only for spec "
        "defects, never for implementation gaps (those are FAIL/CHANGES). If you are unsure, or you "
        "could not verify a criterion, choose CHANGES — never PASS. Do NOT move the ticket or change "
        "its status — the system does that."
    ),
}

# Appended to the reviewer's system prompt when the Formulator stage is OFF.
#
# With no Formulator the ticket description is never rewritten into a spec — it
# stays the user's own prose, which legitimately has no "Acceptance criteria"
# section. The reviewer preamble defines RESPEC as exactly that condition ("no
# verifiable acceptance criteria"), so an honest reviewer returns RESPEC on
# every such ticket, forever. And RESPEC is unactionable here: the routing
# sends the ticket to the disabled Formulator, _skip_stage quietly forwards it
# to the coder with the description UNCHANGED, and the next review reaches the
# same verdict — the ticket cycles until the retry counters run out and it
# parks as "check manually". Removing the verdict at the source is the fix;
# the routing guard below is the belt-and-braces half.
def _respec_available() -> bool:
    """Is 'VERDICT: RESPEC' a real route on this run?

    Only if a Formulator exists to act on it. Single source of truth for all
    THREE places a RESPEC can be produced — the reviewer's own preamble, the
    out-of-steps grace task, and the ``_extract_verdict`` fallback grader.
    Wiring the fact into only one of them is what kept the verdict alive: every
    RESPEC this board has ever recorded came from the fallback grader, whose
    prompt hard-coded the four-verdict menu and never learned the stage was off.
    """
    return bool(get_stage_config("formulator").get("enabled"))


_REVIEWER_NO_FORMULATOR_NOTE = (
    "\n\nPIPELINE FACT — THERE IS NO FORMULATOR IN THIS RUN. The 'Specification' you are given is the "
    "ticket exactly as a human wrote it: prose, often informal, with no explicit acceptance-criteria "
    "section and no fixed structure. That is EXPECTED and is NOT a defect — do not judge the text. "
    "Derive the acceptance criteria yourself from the ticket's evident intent, state them in your "
    "review, and judge the IMPLEMENTATION against them.\n"
    "VERDICT: RESPEC IS DISABLED for this run — there is no Formulator to act on it, so it would only "
    "send the ticket in a circle. Never emit it. Use only PASS, FAIL or CHANGES."
)

# Stage-specific "out of steps" instruction for the grace-summary fallback in
# _run_agent. The generic "summarize what you accomplished" is wrong for two
# stages: the formulator's answer becomes the ticket description verbatim (a
# progress summary would corrupt the spec), and the reviewer's answer must
# still end in a parseable VERDICT line.
_GRACE_TASK = {
    "formulator": (
        "Write the final specification NOW from what you have seen so far, in the required structure "
        "(## Goal / ## Context / ## Steps / ## Acceptance criteria / ## Out of scope). "
        "Output only the specification."
    ),
    "coder": "Summarize what you changed and what is still pending, as short bullet points.",
    # Built per run: with no Formulator, offering RESPEC here would hand the
    # ticket a verdict the routing can only park on.
    "reviewer": None,
}


def _grace_task(stage: str) -> str:
    if stage != "reviewer":
        return _GRACE_TASK.get(stage) or (
            "Summarize what you accomplished and what's still pending. Be concise.")
    verdicts = "'VERDICT: PASS', 'VERDICT: FAIL' or 'VERDICT: CHANGES'"
    if _respec_available():
        verdicts += " or 'VERDICT: RESPEC' (spec unusable)"
    return (
        "Give your final review NOW from what you inspected: one MET/NOT MET line per acceptance "
        f"criterion, then end with {verdicts}. If you could not verify enough, use VERDICT: CHANGES."
    )

# Per-role tool allowlists (exact set exposed to the model). The coder set is
# assembled at runtime from TASK_DEFAULT_SHELL_TOOLS. The reviewer can run tests
# (bash/python) but deliberately has NO write_file/edit_file.
#
# NOTE: no ``manage_tickets`` here. The pipeline is harness-authoritative — this
# module owns every column transition and creates follow-up tickets from the
# reviewer's ``EXTRA:`` lines. Exposing (let alone forcing) manage_tickets makes
# a small local model try to move the ticket itself — which fights the harness
# and, in fenced-tool mode, makes the reviewer emit a tool call instead of its
# ``VERDICT`` text (an empty response that stalls the pipeline).
# ``ticket_lookup`` is the safe alternative: read-only board/ticket access
# (list/view incl. comments + history) so a stage can look up earlier tickets
# the current one refers to, without any way to move or edit them.
_FORMULATOR_TOOLS: Set[str] = {"read_file", "grep", "glob", "ls", "get_workspace",
                               "bash", "python", "web_fetch", "web_search", "ticket_lookup"}
_REVIEWER_TOOLS: Set[str] = {"bash", "python", "read_file", "grep", "glob", "ls", "get_workspace",
                             "manage_documents", "web_fetch", "web_search", "ticket_lookup"}
# On top of TASK_DEFAULT_SHELL_TOOLS: library-document tools, so tickets whose
# deliverable is a write-up ("explain how X works", "write a guide") land in
# the user's document library via the same create_document flow the chat uses —
# not as loose files in the workspace. The reviewer gets manage_documents
# (list/read) so it can verify such tickets.
_CODER_EXTRA_TOOLS: Set[str] = {"create_document", "manage_documents"}


# ── Concurrency / idempotency (mirror TaskScheduler) ────────────────────────
_active: Set[str] = set()                 # ticket_ids with a stage in flight
_active_lock = asyncio.Lock()
_model_sem = asyncio.Semaphore(1)         # one model-backed run at a time
_bg_tasks: Set[asyncio.Task] = set()      # strong refs so tasks aren't GC'd mid-run
_pipeline_tasks: Dict[str, asyncio.Task] = {}   # ticket_id -> its running pipeline task (for stop())

# ── "Assign to AI" queue (one AI run at a time) ─────────────────────────────
# "Assign to AI" never starts a second concurrent run: while an AI agent is
# working on a ticket, every further assignment waits here in FIFO order and is
# dispatched only once no agent is working on any ticket anymore. The slot is
# released in _run_pipeline's finally — normal end, error and stop/cancel alike
# — so the queue can never deadlock.
#
# The FIFO is in memory for speed, but MIRRORED into each waiting ticket's
# pipeline_state ("ai_queued_at": epoch seconds). It has to be: a restart used
# to drop everyone who was waiting without a trace — the tickets kept sitting on
# the board with no badge, no comment and no run, forever. `restore_ai_queue()`
# rebuilds the FIFO from those markers at startup and picks the interrupted run
# back up, so a restart costs time, not the queue.
_ai_queue: List[Tuple[str, Optional[str]]] = []   # FIFO of (ticket_id, owner) waiting for the AI
_ai_current: Optional[str] = None                 # ticket the AI works on right now (None = idle)
_ai_shutting_down = False                         # set on shutdown: never dispatch into a dying process

# How often a run may be picked up again automatically after the process died
# under it. Bounded on purpose: if the run itself is what kills the process
# (OOM), an unbounded resume is a crash loop that bills API tokens every round.
MAX_RESTART_RESUMES = 2


def _spawn(coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    return t


# ── Settings / config ───────────────────────────────────────────────────────
def get_stage_config(stage: str) -> Dict:
    """Return the settings config dict for a stage (never None)."""
    from src.settings import get_setting
    agents = get_setting("ticket_agents", {}) or {}
    cfg = agents.get(stage) or {}
    return cfg if isinstance(cfg, dict) else {}


def _coder_workspace() -> str:
    """Workspace dir the pipeline agents work in.

    Settings value wins; otherwise fall back to the deployment default
    (docker-compose bind-mounts the host ./workspace dir to /app/workspace and
    sets ODYSSEUS_TICKET_WORKSPACE) so the pipeline works out of the box and
    the produced code stays inspectable from the host.
    """
    ws = (get_stage_config("coder").get("workspace") or "").strip()
    return ws or (os.environ.get("ODYSSEUS_TICKET_WORKSPACE") or "").strip()


# An explicit workspace named in the TICKET TITLE, e.g.
#   "Fix the importer [workspace: /srv/other-checkout]"
#   "Fix the importer (workspace=/srv/other-checkout)"
# This is the one documented way to send a grouped ticket somewhere other than
# its group's workspace — anything else stays in the group's workspace.
_TITLE_WORKSPACE_RE = re.compile(
    r"[\[(]\s*workspace\s*[:=]\s*(?P<path>[^\])]+?)\s*[\])]", re.IGNORECASE
)


def _title_workspace(title: Optional[str]) -> Optional[str]:
    """The workspace a ticket title explicitly demands, or None.

    Returns the vetted absolute path (same bind-time vetting as any other
    workspace), or None when the title names none / names an unusable one — in
    which case the caller falls back to the group's workspace.
    """
    m = _TITLE_WORKSPACE_RE.search(title or "")
    if not m:
        return None
    from src.tool_execution import vet_workspace
    return vet_workspace(m.group("path"))


def _group_workspace(base: str, owner: Optional[str], group_name: str) -> Optional[str]:
    """Resolve a grouped ticket's workspace.

    A group can own an absolute workspace ROOT of its own (``TicketGroup.workspace``);
    when set, that root replaces ``base`` entirely, so two groups can live in two
    unrelated checkouts. Its ``folder`` then narrows the run to a subfolder of
    that root.

    A group with no folder (or a dangling group reference) means the whole
    workspace. The subfolder is created on first use — that IS the flow for a
    fresh project — but only after confining the resolved path to the root, so
    a malicious/broken folder value can never grant access outside it.

    A group root that simply does not exist (deleted checkout, typo) is NOT a
    dead end: the agent still has to spawn, so the previous default (the
    configured coder workspace) is used and the offending path is logged. Only
    a root that exists but is unusable on purpose (sensitive dir, filesystem
    root) — or a folder escaping the root — still fails hard.
    Returns None when the folder escapes the workspace or can't be used.
    """
    from core.database import SessionLocal
    from routes.ticket_routes import _get_group
    from src.tool_execution import vet_workspace
    db = SessionLocal()
    try:
        g = _get_group(db, owner, group_name)
        folder = (g.folder or "").strip() if g else ""
        group_root = (getattr(g, "workspace", None) or "").strip() if g else ""
    finally:
        db.close()
    if group_root:
        # The group's own root wins over the configured coder workspace, but it
        # still has to pass the same bind-time vetting as any other workspace.
        vetted_root = vet_workspace(group_root)
        if not vetted_root:
            if os.path.isdir(os.path.realpath(os.path.expanduser(group_root))):
                # Exists but is deliberately off-limits (sensitive dir, "/"):
                # falling back would quietly widen access — fail hard instead.
                return None
            logger.error(
                "ticket_pipeline: group %r: configured path %r does not exist; "
                "falling back to the default workspace %r",
                group_name, group_root, base or None,
            )
        else:
            base = vetted_root
    if not base:
        # No group root and no usable coder workspace — nothing to confine to.
        return None
    if not folder:
        return base
    base_real = os.path.realpath(base)
    joined = os.path.realpath(os.path.join(base_real, folder))
    if joined != base_real and not joined.startswith(base_real + os.sep):
        return None
    try:
        os.makedirs(joined, exist_ok=True)
    except OSError:
        return None
    return vet_workspace(joined)


# ── DB helpers (short-lived sessions, matching the route/tool convention) ────
def _load_ticket(db, ticket_id: str, owner: Optional[str]):
    from core.database import Ticket
    t = db.query(Ticket).filter(Ticket.id == ticket_id).first()
    if not t:
        return None
    if owner is not None and t.owner != owner:
        return None
    return t


def _get_state(ticket_id: str, owner: Optional[str] = None) -> Dict:
    from core.database import SessionLocal
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t or not t.pipeline_state:
            return {}
        try:
            return json.loads(t.pipeline_state) or {}
        except (json.JSONDecodeError, TypeError):
            return {}
    finally:
        db.close()


def _update_state(ticket_id: str, owner: Optional[str] = None, **updates) -> Dict:
    """Merge ``updates`` into pipeline_state and persist. Returns the new state."""
    from core.database import SessionLocal
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t:
            return {}
        state: Dict = {}
        if t.pipeline_state:
            try:
                state = json.loads(t.pipeline_state) or {}
            except (json.JSONDecodeError, TypeError):
                state = {}
        state.update(updates)
        t.pipeline_state = json.dumps(state)
        db.commit()
        return state
    finally:
        db.close()


def _post_comment(ticket_id: str, author: str, body: str, meta: Optional[Dict] = None) -> None:
    """Append a ticket comment + history event (deterministic; never trusts the model).

    ``meta`` is server-written JSON side data (e.g. per-stage token usage) —
    stored in the comment's meta column, shown as a badge in the board UI."""
    from core.database import SessionLocal, TicketComment
    from routes.ticket_routes import _log_event
    body = (body or "").strip()
    if not body:
        return
    db = SessionLocal()
    try:
        db.add(TicketComment(id=str(uuid.uuid4()), ticket_id=ticket_id, author=author, body=body,
                             meta=json.dumps(meta) if meta else None))
        _log_event(db, ticket_id, "commented", author)
        db.commit()
    except Exception:
        logger.exception("ticket_pipeline: failed to post comment on %s", ticket_id)
    finally:
        db.close()


def _add_tokens(ticket_id: str, owner: Optional[str], usage: Optional[Dict]) -> None:
    """Accumulate a stage run's token usage into pipeline_state["tokens"].

    The total survives re-assignments deliberately — it is the ticket's
    lifetime AI cost, not just the latest run's.

    Cached input is tracked separately because it is billed at its own rates
    (read 0.1x, write 1.25x). Folding it into "in" would over-bill by ~10x;
    dropping it — which is what happened before — under-reported a whole
    25-round coder run as 50 input tokens.

    ``per_model`` keys the same counters by model + endpoint so the UI can
    price a multi-stage ticket whose stages ran on different models, and skip
    local/subscription endpoints that cost nothing per token.
    """
    if not usage:
        return
    if not (usage.get("tokens_in") or usage.get("tokens_out") or usage.get("cache_read")):
        return
    tokens = _get_state(ticket_id, owner).get("tokens") or {}
    fields = (("in", "tokens_in"), ("out", "tokens_out"),
              ("cache_read", "cache_read"), ("cache_write", "cache_write"),
              # Lifetime effort alongside lifetime spend: how many agent rounds
              # and tool calls this ticket has cost across all its stage runs.
              ("rounds", "rounds"), ("tool_calls", "tool_calls"))
    merged = {key: int(tokens.get(key) or 0) + int(usage.get(src) or 0) for key, src in fields}

    per_model = dict(tokens.get("per_model") or {})
    model = str(usage.get("model") or "").strip() or "unknown"
    entry = dict(per_model.get(model) or {})
    for key, src in fields:
        entry[key] = int(entry.get(key) or 0) + int(usage.get(src) or 0)
    if usage.get("endpoint"):
        entry["endpoint"] = usage["endpoint"]
    per_model[model] = entry
    merged["per_model"] = per_model

    _update_state(ticket_id, owner, tokens=merged)


# ── Live progress ───────────────────────────────────────────────────────────
# A stage used to be a black box: its ONLY output was the comment written when
# it finished, so a reviewer 40 minutes into a hung command and one that
# crashed on round 1 looked exactly the same on the board — "AI working…", no
# text, no way to tell. The agent loop already streams everything needed
# (round changes, tool_start/tool_progress/tool_output, text and thinking
# deltas); it was simply thrown away here.
#
# So mirror it into pipeline_state["live"] as it arrives. The board already
# polls pipeline_state while a pipeline runs, which makes this the cheapest
# possible path to a live ticket — no new endpoint, no socket, and it survives
# a page reload because the progress is persisted, not pushed.
LIVE_FLUSH_INTERVAL_S = 2.0   # coalesce writes; deltas arrive far faster
LIVE_TEXT_CHARS = 4000        # rolling tail of the agent's own narration
LIVE_TAIL_CHARS = 1500        # tail of the running command's output


class _Pulse:
    """Monotonic timestamp of the last observable activity in a stage.

    The stall watchdog runs in ``_drive``, the activity happens inside the agent
    loop, and ``_LiveProgress`` is the one object that already sees every event
    worth calling progress. Rather than teach the watchdog to reach into the
    loop, ``_drive`` hands a pulse down and ``_LiveProgress`` stamps it.

    ``what`` keeps the last thing the stage was seen doing, so an abort can say
    where it died instead of only that it died.
    """

    __slots__ = ("at", "what")

    def __init__(self) -> None:
        self.at = time.monotonic()
        self.what = ""

    def touch(self, what: str = "") -> None:
        self.at = time.monotonic()
        if what:
            self.what = what[:300]

    def idle_for(self) -> float:
        return time.monotonic() - self.at


class _LiveProgress:
    """Rolling snapshot of what a stage agent is doing right now.

    Every setter is fire-and-forget: this is a progress display, so a failed
    write is dropped rather than allowed to break the stage that reports it.

    It doubles as the stage's liveness source: each mutator is a real event from
    the agent loop, so stamping ``pulse`` here is what lets the watchdog tell a
    slow stage from a wedged one. ``flush``/the heartbeat deliberately do NOT
    stamp it — they fire on a timer whether or not anything is happening, which
    is precisely the case the watchdog exists to catch.
    """

    def __init__(self, ticket_id: str, owner: Optional[str], stage: str, name: str,
                 max_rounds: int, model: str = "", pulse: Optional["_Pulse"] = None) -> None:
        self.ticket_id = ticket_id
        self.owner = owner
        self.pulse = pulse if pulse is not None else _Pulse()
        self.started = time.monotonic()
        self._last_flush = 0.0
        self._tool_started: Optional[float] = None
        self._heartbeat: Optional[asyncio.Task] = None
        self._stopped = False
        self._text = ""       # visible narration (what lands in the comment)
        self._thinking = ""   # reasoning, live only — never persisted to the comment
        self._state: Dict = {
            "stage": stage, "name": name, "round": 0, "max_rounds": max_rounds,
            "model": model, "tool": None, "command": "", "tool_elapsed_s": 0,
            "tail": "", "tool_calls": 0, "note": "",
        }

    # -- heartbeat -----------------------------------------------------------
    # Event-driven flushing alone has the wrong failure mode: a stage that
    # produces no events is exactly the stage worth reporting, and it would
    # freeze the display on its last update — the ticket would look like it
    # stopped at round 12 rather than like it is stuck ON round 12. The
    # heartbeat keeps the clock moving so "stuck" is visibly different from
    # "finished".
    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(LIVE_FLUSH_INTERVAL_S)
            self.flush(force=True)

    def start(self) -> None:
        self.flush(force=True)
        if self._heartbeat is None:
            self._heartbeat = asyncio.create_task(self._tick())

    def stop(self) -> None:
        """Stop reporting. Deliberately does NOT await the heartbeat: this runs
        in a ``finally`` that may itself be executing under cancellation, where
        an await can re-raise and swallow the stage's real outcome. Cancelling
        is enough — the task is parked in sleep(), so it can never flush again
        and resurrect the block ``_clear_live`` is about to remove."""
        self._stopped = True
        task, self._heartbeat = self._heartbeat, None
        if task is not None and not task.done():
            task.cancel()

    # -- mutators ------------------------------------------------------------
    def round(self, n: int) -> None:
        if n and n != self._state["round"]:
            self._state["round"] = n
            self.pulse.touch(f"round {n}")
            self.flush(force=True)

    def text(self, chunk: str, thinking: bool = False) -> None:
        if thinking:
            self._thinking = (self._thinking + chunk)[-LIVE_TEXT_CHARS:]
        else:
            self._text = (self._text + chunk)[-LIVE_TEXT_CHARS:]
        # A streamed token is the narrowest proof the endpoint is still alive —
        # exactly the hang ("wedged endpoint mid-stream") the ceiling could not see.
        self.pulse.touch()
        self.flush()

    def tool_start(self, tool: str, command: str) -> None:
        self._tool_started = time.monotonic()
        self._state.update(tool=tool, command=(command or "").strip()[:600], tail="")
        self._state["tool_calls"] = int(self._state.get("tool_calls") or 0) + 1
        self.pulse.touch(f"{tool}: {(command or '').strip()}" if command else tool)
        self.flush(force=True)

    def tool_progress(self, elapsed_s: float, tail: str) -> None:
        # Only bash/python report a tail; the elapsed clock is ours either way
        # (see flush), so a tool with no progress reporting still ages visibly.
        # Forced: the source already rate-limits these (PROGRESS_INTERVAL_S in
        # src/agent_tools/subprocess_tools.py), so running them through the
        # throttle as well would just drop every other update.
        self._state["tail"] = (tail or "")[-LIVE_TAIL_CHARS:]
        self.pulse.touch()
        self.flush(force=True)

    def tool_done(self, tail: str = "") -> None:
        self._tool_started = None
        self._state.update(tool=None, command="", tool_elapsed_s=0,
                           tail=(tail or "")[-LIVE_TAIL_CHARS:])
        self.pulse.touch()
        self.flush(force=True)

    def note(self, note: str) -> None:
        self._state["note"] = note
        # Notes cover the long harness-side steps (graph build) that run before
        # the agent loop can produce any event of its own.
        self.pulse.touch(note or "")
        self.flush(force=True)

    # -- persistence ---------------------------------------------------------
    def flush(self, force: bool = False) -> None:
        if self._stopped:
            return
        now = time.monotonic()
        if not force and (now - self._last_flush) < LIVE_FLUSH_INTERVAL_S:
            return
        self._last_flush = now
        payload = dict(self._state)
        payload["elapsed_s"] = round(now - self.started, 1)
        if self._tool_started is not None:
            payload["tool_elapsed_s"] = round(now - self._tool_started, 1)
        payload["text"] = self._text[-LIVE_TEXT_CHARS:]
        payload["thinking"] = self._thinking[-LIVE_TEXT_CHARS:]
        try:
            _update_state(self.ticket_id, self.owner, live=payload)
        except Exception:
            logger.debug("ticket_pipeline: live progress write failed", exc_info=True)


def _clear_live(ticket_id: str, owner: Optional[str]) -> None:
    """Drop the live block so a finished/parked stage stops looking busy."""
    try:
        _update_state(ticket_id, owner, live=None)
    except Exception:
        logger.debug("ticket_pipeline: live progress clear failed", exc_info=True)


def _move(ticket_id: str, owner: Optional[str], new_status: str, actor: str) -> None:
    """Authoritatively move a ticket to ``new_status`` (renumber both columns + audit)."""
    from core.database import SessionLocal, TICKET_STATUSES
    from routes.ticket_routes import _log_event, _renumber_column
    if new_status not in TICKET_STATUSES:
        return
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t:
            return
        old = t.status
        if old == new_status:
            return
        siblings = _renumber_column(db, owner, new_status, exclude_id=t.id)
        t.status = new_status
        t.position = len(siblings)
        _log_event(db, t.id, "moved", actor, field="status", from_value=old, to_value=new_status)
        _renumber_column(db, owner, old, exclude_id=t.id)
        db.commit()
    finally:
        db.close()


def _set_description(ticket_id: str, owner: Optional[str], new_desc: str, actor: str) -> None:
    from core.database import SessionLocal
    from routes.ticket_routes import _log_event
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t:
            return
        old = t.description or ""
        if old == new_desc:
            return
        _log_event(db, t.id, "edited", actor, field="description")
        t.description = new_desc
        db.commit()
    finally:
        db.close()


def _ticket_snapshot(ticket_id: str, owner: Optional[str], comment_limit: int = 12) -> Optional[Dict]:
    """Read the ticket + recent comments into a plain dict for prompt building."""
    from core.database import SessionLocal, TicketComment
    db = SessionLocal()
    try:
        t = _load_ticket(db, ticket_id, owner)
        if not t:
            return None
        comments = (
            db.query(TicketComment)
            .filter(TicketComment.ticket_id == ticket_id)
            .order_by(TicketComment.created_at.asc())
            .all()
        )
        def _parse_skills(raw) -> List[str]:
            if not raw:
                return []
            try:
                return [s for s in json.loads(raw) if isinstance(s, str) and s.strip()]
            except (json.JSONDecodeError, TypeError):
                return []

        # Effective skills = the ticket's own + the group's defaults (a group
        # default applies to EVERY ticket in the group), deduped, ticket first.
        skills = _parse_skills(getattr(t, "skills", None))
        group_name = getattr(t, "group_name", None)
        if group_name:
            from routes.ticket_routes import _get_group
            g = _get_group(db, owner, group_name)
            seen = {s.lower() for s in skills}
            for s in _parse_skills(getattr(g, "skills", None) if g else None):
                if s.lower() not in seen:
                    seen.add(s.lower())
                    skills.append(s)
        return {
            "id": t.id,
            "title": t.title or "(untitled)",
            "description": t.description or "",
            "status": t.status,
            "group": getattr(t, "group_name", None),
            "skills": skills,
            "comments": [{"author": c.author or "?", "body": c.body} for c in comments[-comment_limit:]],
        }
    finally:
        db.close()


# ── Prompt building ─────────────────────────────────────────────────────────
# A skill the user deliberately attached goes into the stage prompt WHOLE.
# Cutting one mid-procedure leaves the agent to rediscover the rest by poking
# around the skill directory, or to silently miss it. These caps are a runaway
# guard, not a routine trim: the largest skill in a normal library is ~14k
# chars, so they only bite on something pathological.
_SKILL_MAX_CHARS = 60_000          # per skill
_SKILLS_TOTAL_MAX_CHARS = 120_000  # across every skill attached to one ticket
_SKILL_MIN_CHARS = 2_000           # below this a clipped skill is noise — omit it instead


def _clip_skill(content: str, limit: int, name: str) -> str:
    """Clip an oversized SKILL.md, telling the agent what it is missing.

    The result never exceeds `limit` — the pointer note is charged against it —
    so a caller can subtract the returned length from a running budget.
    """
    if len(content) <= limit:
        return content
    note = (
        f"\n\n… [truncated — this skill exceeds the per-ticket context budget. "
        f"The complete SKILL.md, and the skill's references/ and scripts/, are on "
        f"disk in the skill library under the name '{name}'.]"
    )
    return content[:max(0, limit - len(note))].rstrip() + note


def _skills_context(stage: str, skill_names: List[str], owner: Optional[str]) -> str:
    """Context block for the skills attached to a ticket, appended per stage.

    The coder and reviewer receive the FULL SKILL.md content (the coder must
    follow the procedure, the reviewer must verify adherence). The formulator
    only gets the names — the coder gets the text directly, so the spec need
    not (and should not) inline it. Missing/deleted skills are skipped.
    """
    names = [n for n in (skill_names or []) if isinstance(n, str) and n.strip()]
    if not names:
        return ""
    try:
        from src.constants import DATA_DIR
        from services.memory.skills import SkillsManager
        sm = SkillsManager(DATA_DIR)
    except Exception as e:
        logger.warning("ticket_pipeline: skills manager unavailable: %s", e)
        return ""

    def _dir_of(name: str) -> Optional[str]:
        try:
            return sm.skill_dir(name, owner=owner)
        except Exception:
            return None

    if stage == "formulator":
        listed = ", ".join(f"{n} ({d})" if (d := _dir_of(n)) else n for n in names)
        return (
            "\n\nThe user attached these skills to the ticket (the coder and reviewer receive "
            f"their full text automatically): {listed}. Where relevant, reference them "
            "in the spec (e.g. 'follow the <skill> procedure') instead of restating their content. "
            "The path in brackets is the skill's folder on disk if you want to look at what it "
            "actually contains before naming it in the spec."
        )
    parts = []
    omitted = []
    budget = _SKILLS_TOTAL_MAX_CHARS
    for name in names:
        try:
            content = sm.read_skill_md(name, owner=owner)
        except Exception:
            content = None
        if not content:
            logger.info("ticket_pipeline: attached skill %r not found — skipped", name)
            continue
        content = content.strip()
        limit = min(_SKILL_MAX_CHARS, budget)
        if limit < _SKILL_MIN_CHARS:
            logger.info("ticket_pipeline: skill context budget spent — %r omitted", name)
            omitted.append(name)
            continue
        content = _clip_skill(content, limit, name)
        budget -= len(content)
        # A skill is a FOLDER, and the text below is only its SKILL.md. Skills
        # that ship scripts/, references/ or data/ tell the agent to run or read
        # them — without the folder path it cannot, and (observed on a real run)
        # burns rounds on `find / -name "<skill>"` before it can start.
        header = f"## Skill: {name}"
        skill_dir = _dir_of(name)
        if skill_dir:
            header += (
                f"\nFolder on disk (READ-ONLY — never modify a skill): {skill_dir}\n"
                "Anything the text below tells you to run or read — scripts/, references/, data/ — "
                "lives in there; use that path directly instead of searching for it."
            )
        parts.append(f"{header}\n{content}")
    if not parts:
        return ""
    verb = ("follow their procedures while implementing"
            if stage == "coder" else "verify the implementation adheres to them")
    block = (
        f"\n\n# Attached skills\nThe user attached these skills to this ticket — {verb}:\n\n"
        + "\n\n".join(parts)
    )
    if omitted:
        block += (
            "\n\nAlso attached, but left out here for space — read them from the skill "
            "library if the task touches them: " + ", ".join(omitted)
        )
    return block


# Tools whose call means "this path on disk was written". The reviewer has no
# other way to learn what the coder touched: git is deliberately off-limits to
# every stage (nothing in this pipeline commits, so a diff would describe the
# USER's uncommitted work, not the coder's), and the coder's own summary is a
# claim, not evidence. Recording the write calls as they stream past is the one
# honest source. Deliberately NOT exhaustive — a bash heredoc, a `>` redirect
# or a script the coder ran can write files too — so the reviewer is told the
# list is a floor, never a complete diff.
_WRITE_TOOLS = ("write_file", "edit_file")


def _written_path(tool: str, full_command: str) -> Optional[str]:
    """The path a write tool call targets, or None if it can't be read off.

    The two tools encode their arguments differently (see
    ``tool_schemas.function_call_to_tool_block``): write_file puts the path on
    the first line ahead of the content, edit_file passes the whole argument
    object as JSON. Anything unparseable is dropped rather than guessed — a
    wrong path in the reviewer's change surface is worse than a short list.
    """
    cmd = (full_command or "").strip()
    if not cmd:
        return None
    if tool == "write_file":
        return cmd.split("\n", 1)[0].strip() or None
    if tool == "edit_file":
        try:
            args = json.loads(cmd)
        except (json.JSONDecodeError, TypeError):
            return None
        path = args.get("path") if isinstance(args, dict) else None
        return path.strip() if isinstance(path, str) and path.strip() else None
    return None


def _change_surface_block(changed: Optional[List[str]], workspace: Optional[str]) -> str:
    """The 'files the coder wrote' section of the reviewer's prompt."""
    if not changed:
        return ""
    shown = changed[:40]
    rel = []
    for p in shown:
        if workspace and p.startswith(workspace):
            p = os.path.relpath(p, workspace)
        rel.append(p)
    more = f"\n(+{len(changed) - len(shown)} more)" if len(changed) > len(shown) else ""
    return (
        "\n\nFILES THE CODER WROTE (recorded by the harness as the calls happened, not from its "
        "summary — so this is evidence, not a claim):\n- " + "\n- ".join(rel) + more +
        "\nRead every one of them. This list is a FLOOR, not a complete diff: the coder can also "
        "have written files through bash (a redirect, a heredoc, a script it ran), so a file not "
        "listed here is not proof it was left alone. Use the list to find the change surface fast, "
        "then check the call sites around it — not as permission to skip looking elsewhere."
    )


# Directory names that hold a project's tests, in preference order.
_TEST_DIRS = ("tests", "test", "spec", "__tests__")
# Shared test configuration: changing one of these can affect any test in the
# project, so a selection built from file references is no longer a safe floor.
_TEST_WIDE_FILES = frozenset({
    "conftest.py", "pyproject.toml", "setup.cfg", "setup.py", "tox.ini",
    "pytest.ini", "package.json", "jest.config.js", "vitest.config.js",
})
_MAX_SELECTED_TESTS = 60      # keep the prompt (and the reviewer's run) bounded
_TEST_SCAN_BYTES = 200_000    # per test file; far above any real test module


def _test_root(workspace: str) -> Optional[str]:
    for name in _TEST_DIRS:
        path = os.path.join(workspace, name)
        if os.path.isdir(path):
            return name
    return None


def _test_refs(rel_path: str) -> Set[str]:
    """The strings a test would contain if it exercises ``rel_path``.

    For Python the dotted module is the precise signal — it is how a test
    actually reaches the code — plus the relative path, for tests that read the
    file as text. The bare basename is deliberately NOT used: "settings.py"
    matches prose and unrelated paths, and including it tripled the selection
    for that module with nothing gained. Other languages have no import path we
    can derive reliably, so they fall back to path and basename.
    """
    stem, ext = os.path.splitext(rel_path)
    if ext == ".py":
        return {stem.replace(os.sep, "."), rel_path}
    return {rel_path, os.path.basename(rel_path)}


def _related_tests(workspace: Optional[str],
                   changed: Optional[List[str]]) -> Tuple[List[str], bool]:
    """Test files that reference the coder's changed files. Never raises.

    Returns ``(paths relative to the workspace, selection_is_unsafe)``.

    Deterministic on purpose, like the code graph and the column transitions:
    which tests touch a changed module is a fact the harness can establish for
    free by reading the tree, so it does not belong in a prompt. Asking the
    model to work it out costs rounds and it may simply run everything instead —
    which is exactly what went wrong: a Reviewer launched the project's whole
    suite in the background and spent over half its budget polling it with
    `sleep`, then died at its ceiling with no verdict recorded.
    """
    if not workspace or not changed:
        return [], False
    try:
        root = _test_root(workspace)
        if not root:
            return [], False
        prefix = root + os.sep
        direct: Set[str] = set()
        refs: Set[str] = set()
        unsafe = False
        for path in changed:
            rel = os.path.relpath(path, workspace) if os.path.isabs(path) else path
            rel = rel.replace(os.sep, "/")
            base = os.path.basename(rel)
            if base in _TEST_WIDE_FILES:
                unsafe = True
                continue
            if rel.startswith(prefix.replace(os.sep, "/")):
                # The coder's own new/edited tests always belong in the run.
                if base.startswith("test_") or base.endswith("_test.py"):
                    direct.add(rel)
                continue
            refs |= _test_refs(rel)
        hits = set(direct)
        if refs:
            for dirpath, _dirs, files in os.walk(os.path.join(workspace, root)):
                for fn in files:
                    if not ((fn.startswith("test_") and fn.endswith(".py"))
                            or fn.endswith("_test.py")):
                        continue
                    full = os.path.join(dirpath, fn)
                    try:
                        with open(full, encoding="utf-8", errors="replace") as fh:
                            text = fh.read(_TEST_SCAN_BYTES)
                    except OSError:
                        continue
                    if any(r in text for r in refs):
                        hits.add(os.path.relpath(full, workspace).replace(os.sep, "/"))
        return sorted(hits), unsafe
    except Exception:
        # A selection is an accelerator; failing to build one must never stop a
        # review. The reviewer falls back to choosing tests itself.
        logger.debug("ticket_pipeline: test selection failed", exc_info=True)
        return [], False


def _test_scope_block(changed: Optional[List[str]], workspace: Optional[str]) -> str:
    """The 'which tests to run' section of the reviewer's prompt."""
    if not workspace or not _test_root(workspace):
        return ""
    tests, unsafe = _related_tests(workspace, changed)
    if not tests and not unsafe:
        return (
            "\n\nTESTS: the harness found no existing test that references the changed files. Do "
            "NOT fall back to running the whole suite — it cannot tell you anything about this "
            "change that it did not already tell the coder. Verify each criterion by exercising "
            "the code yourself through its real entry point."
        )
    shown = tests[:_MAX_SELECTED_TESTS]
    more = (f"\n(+{len(tests) - len(shown)} more — add them if the change surface warrants it)"
            if len(tests) > len(shown) else "")
    wide = (
        "\nNOTE: the change touches shared test configuration, so this list is NOT a reliable "
        "floor — widen it to the areas that configuration governs before you trust a green run.\n"
        if unsafe else "")
    listing = ("\n- " + "\n- ".join(shown) + more) if shown else " (none matched directly)"
    return (
        "\n\nTESTS THAT COVER THIS CHANGE (computed by the harness from the files the coder wrote — "
        "these are the test files that import the changed modules or read them by path):"
        + listing + "\n" + wide +
        # The command is emitted in full and never elided: an example ending in
        # "…" is not runnable, and a reviewer that pastes it anyway gets an
        # error instead of a test run.
        "RUN THESE, NOT THE WHOLE SUITE. One command, in the foreground:\n"
        f"  python -m pytest -q {' '.join(shown)}\n"
        "The full suite re-runs thousands of tests that cannot be affected by this change; it costs "
        "you the budget you need for the verdict and tells you nothing extra. This list is a FLOOR "
        "for the test run, not a ceiling on the review: add a test you can see is relevant, and "
        "where a criterion needs exercising that no test covers, exercise it yourself."
    )


# Every stage's bash/python tool is spawned with cwd ALREADY set to the
# workspace (agent_cwd in src/tool_execution.py, bound per turn in
# execute_tool_block), and PWD is pinned to match. No stage prompt said so: the
# agent was handed a bare path, drew the only available conclusion, and prefixed
# `cd /path/to/workspace &&` to every single command for the whole run. Harmless
# but pure noise, and it made the transcripts read as if the confinement were
# not working. One sentence next to the path is the whole fix — the fact is the
# harness's to state, not the model's to guess.
_CWD_NOTE = "your shell already starts in it, so never `cd` there"


def _comments_block(snap: Dict) -> str:
    if not snap.get("comments"):
        return ""
    lines = [f"- {c['author']}: {c['body']}" for c in snap["comments"]]
    return "\n\nPrevious comments (most recent last):\n" + "\n".join(lines)


def _build_user_message(stage: str, snap: Dict, workspace: Optional[str], feedback: Optional[str],
                        changed: Optional[List[str]] = None) -> str:
    title = snap["title"]
    desc = snap["description"] or "(no description)"
    # For grouped tickets the workspace is already the group's project folder —
    # tell the agent so it treats that folder as the entire project.
    group_note = ""
    if _title_workspace(title):
        group_note = ("\nThis ticket's title names an explicit workspace, which is why the directory "
                      "above is the one you got — treat it as the whole project and work only there.")
    elif snap.get("group"):
        group_note = (f"\nThis ticket belongs to the project group '{snap['group']}'. The workspace "
                      "directory above is that project's folder — it is the whole project; work only "
                      "there. Never work outside it.")
    if stage == "formulator":
        msg = f"# Ticket to reformulate\n\nTitle: {title}\n\nCurrent description:\n{desc}"
        if workspace:
            msg += (f"\n\nWorkspace directory (inspect it to ground your spec in the real code — do "
                    f"not modify it; {_CWD_NOTE}): {workspace}{group_note}")
        if feedback:
            msg += (
                "\n\nThe Reviewer REJECTED the previous specification (it is the current description "
                "above). Write a proper spec this time — the core task stays the one the original "
                "ticket asked for (see the comments/history if needed). Fix exactly these problems:\n"
                f"{feedback}"
            )
        return msg + _comments_block(snap)
    if stage == "coder":
        msg = (
            f"# Implement this ticket\n\nTitle: {title}\n\nSpecification:\n{desc}\n\n"
            f"Workspace directory (all your file/shell work happens here; {_CWD_NOTE}): "
            f"{workspace}{group_note}"
            f"{_comments_block(snap)}"
        )
        if workspace:
            msg += (f"\n\nWorking notes (read first, update before you finish): "
                    f"{os.path.join(workspace, NOTES_FILENAME)}")
        if feedback:
            msg += f"\n\nThe reviewer asked for these changes — address them:\n{feedback}"
        return msg
    # reviewer
    return (
        f"# Review this implementation\n\nTitle: {title}\n\nSpecification the coder had to implement:\n{desc}\n\n"
        f"Workspace directory to inspect/test ({_CWD_NOTE}): "
        f"{workspace}{group_note}{_comments_block(snap)}"
        f"{_change_surface_block(changed, workspace)}"
        f"{_test_scope_block(changed, workspace)}\n\n"
        "Verify the spec was met exactly — independently, not by re-running the coder's tests — "
        "then give your VERDICT (and any EXTRA ideas)."
    )


def _stage_system_prompt(stage: str, cfg: Dict) -> str:
    """Fixed core preamble + the operator's editable prompt for ``stage``.

    Caveats about the *shape of this pipeline run* are appended last, after the
    operator's text, so a hand-edited stage prompt can refine the role but not
    re-enable a route the run has no stage for.
    """
    system = CORE_PREAMBLE[stage] + ("\n\n" + cfg["system_prompt"].strip() if cfg.get("system_prompt") else "")
    if stage == "reviewer" and not _respec_available():
        system += _REVIEWER_NO_FORMULATOR_NOTE
    return system


def _compute_tools(stage: str) -> Tuple[Set[str], Set[str]]:
    """Return (relevant_tools_allowlist, disabled_tools_denylist) for a stage."""
    from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
    from src.settings import get_setting
    from src.task_scheduler import TASK_DEFAULT_SHELL_TOOLS

    if stage == "coder":
        allow = set(TASK_DEFAULT_SHELL_TOOLS) | _CODER_EXTRA_TOOLS
    elif stage == "reviewer":
        allow = set(_REVIEWER_TOOLS)
    else:
        allow = set(_FORMULATOR_TOOLS)

    global_disabled = set(get_setting("disabled_tools", []) or [])
    all_tools = set(BUILTIN_TOOL_DESCRIPTIONS.keys())
    relevant = allow - global_disabled
    disabled = (all_tools - allow) | global_disabled
    return relevant, disabled


# ── Agent run ───────────────────────────────────────────────────────────────
async def _run_agent(
    *, system: str, user: str, chat_url: str, model: str, headers: Dict,
    owner: Optional[str], workspace: Optional[str], relevant: Set[str], disabled: Set[str],
    max_rounds: int,
    grace_task: str = "Summarize what you accomplished and what's still pending. Be concise.",
    tool_timeout: float = 0,
    live: Optional[_LiveProgress] = None,
    touched: Optional[Set[str]] = None,
) -> Tuple[str, Optional[Dict], bool]:
    """Drive stream_agent_loop to completion, collecting the final text.

    Mirrors TaskScheduler._run_agent_loop: same event parsing + grace-summary
    fallback so a rounds-exhausted run still yields something.

    Returns ``(text, usage, exhausted)``:

    * ``usage`` — the loop's final token metrics (``tokens_in``/``tokens_out``
      plus prompt-cache traffic and the model), or None if no metrics event
      arrived (the grace-summary call is not counted — no usage is reported).
      When the loop DIED on a transport/provider error (stream error after the
      in-run transport retries), ``usage["died"]`` carries the failure reason —
      the text then just stops wherever the connection did, and nothing in it
      is a conclusion. The caller must not route on it (grading such a
      cut-off review is how a half-verified ticket got a PASS).
    * ``exhausted`` — True when the loop stopped because it hit ``max_rounds``
      WHILE STILL WORKING. The agent emits ``rounds_exhausted`` for exactly
      this; ignoring it is how a coder that got cut off mid-verification was
      still reported as "implementation complete".

    ``touched`` — an optional set the caller owns; every path a write tool
    targets is added to it as the call streams past. An out-parameter rather
    than a fourth return value so the existing three-tuple contract (and every
    caller and test stub built on it) is untouched.
    """
    from src.agent_loop import stream_agent_loop

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    full_text = ""
    tool_results: List[str] = []
    usage: Optional[Dict] = None
    exhausted = False
    died: Optional[str] = None

    async with _model_sem:
        async for event_str in stream_agent_loop(
            endpoint_url=chat_url,
            model=model,
            messages=messages,
            headers=headers,
            owner=owner,
            disabled_tools=disabled or None,
            relevant_tools=relevant,
            # No forced tool: the harness (not the model) moves the ticket and
            # creates follow-ups. Forcing a tool here made the reviewer emit an
            # empty response instead of its VERDICT text.
            forced_tools=None,
            workspace=workspace,
            max_rounds=max_rounds,
            max_tokens=_STAGE_MAX_TOKENS,
            workload="background",
            tool_timeout=tool_timeout,
            # Nobody is watching a stage run, so a provider blip must not end
            # it: retry the dropped round in place (backoff inside the loop).
            transport_retries=STAGE_TRANSPORT_RETRIES,
        ):
            if event_str.startswith("data: ") and not event_str.startswith("data: [DONE]"):
                try:
                    data = json.loads(event_str[6:])
                    if "delta" in data:
                        if data.get("thinking"):
                            # Reasoning is shown live but never kept: the
                            # formulator's text becomes the spec verbatim and
                            # the reviewer's must end in a VERDICT line, so
                            # thinking must not leak into either.
                            if live:
                                live.text(data["delta"], thinking=True)
                            continue
                        full_text += data["delta"]
                        if live:
                            live.text(data["delta"])
                    elif data.get("type") == "tool_start":
                        tool = data.get("tool") or "?"
                        cmd = data.get("full_command") or data.get("command") or ""
                        if touched is not None and tool in _WRITE_TOOLS:
                            path = _written_path(tool, cmd)
                            if path:
                                touched.add(path)
                        if live:
                            live.tool_start(tool, cmd)
                    elif data.get("type") == "tool_progress":
                        if live:
                            live.tool_progress(data.get("elapsed_s") or 0, data.get("tail") or "")
                    elif data.get("type") == "agent_step":
                        if live:
                            live.round(int(data.get("round") or 0))
                        # A new round starts. Without this the last sentence of
                        # one round and the first of the next were concatenated
                        # with no separator at all ("…reading the working
                        # notes.Everything looks already implemented…"), because
                        # the deltas are raw text chunks. One paragraph per
                        # round is how the comment becomes readable.
                        if full_text and not full_text.endswith("\n\n"):
                            full_text = full_text.rstrip() + "\n\n"
                    elif data.get("type") == "tool_output":
                        ts = data.get("stdout") or data.get("output") or data.get("result") or ""
                        if isinstance(ts, str) and ts.strip():
                            tool_results.append(f"[{data.get('tool', '?')}] {ts[:500]}")
                        if live:
                            live.tool_done(ts if isinstance(ts, str) else "")
                    elif data.get("type") == "rounds_exhausted":
                        # The loop ran out of rounds mid-task. Nothing about
                        # the text distinguishes this from a finished run, so
                        # the flag is the only honest signal the caller gets.
                        exhausted = True
                    elif data.get("type") == "agent_terminal":
                        # The loop is about to die on a provider/request
                        # failure (it emits this only when the run already has
                        # content). The raw `event: error` chunk follows, but
                        # this one carries the parsed reason.
                        fail = (data.get("data") or {}).get("failure") or {}
                        died = str(fail.get("message") or "provider/transport failure")
                    elif data.get("type") == "metrics":
                        md = data.get("data") or {}
                        try:
                            usage = {"tokens_in": int(md.get("input_tokens") or 0),
                                     "tokens_out": int(md.get("output_tokens") or 0),
                                     # Cached input is billed too — at 0.1x for
                                     # reads and 1.25x for writes.
                                     "cache_read": int(md.get("cache_read_input_tokens") or 0),
                                     "cache_write": int(md.get("cache_creation_input_tokens") or 0),
                                     "model": md.get("model") or model,
                                     "endpoint": chat_url,
                                     # Effort actually spent. `rounds` against
                                     # max_rounds is the fastest read on whether
                                     # a run was cut off or finished early.
                                     "rounds": int(md.get("agent_rounds") or 0),
                                     "max_rounds": max_rounds,
                                     "tool_calls": int(md.get("tool_calls") or 0)}
                            if TICKET_DEBUG_STATS:
                                usage["tools"] = _tool_tally(md.get("tool_events"))
                        except (TypeError, ValueError):
                            usage = None
                except (json.JSONDecodeError, KeyError):
                    pass
            elif event_str.startswith("event: error"):
                # The stream died. With no prior agent_terminal (a run that had
                # produced nothing yet) this chunk is the only death notice.
                if died is None:
                    died = "provider/transport failure"
                try:
                    err_line = next(line[6:] for line in event_str.splitlines()
                                    if line.startswith("data: "))
                    err = json.loads(err_line)
                    msg = str(err.get("error") or "").strip()
                    status = err.get("status")
                    died = (f"HTTP {status}: {msg}" if status else msg) or died
                except (StopIteration, json.JSONDecodeError, TypeError):
                    pass

    if died:
        # Surface the death in the usage dict: it lands in the stage comment's
        # meta column (a died run used to be the one whose meta was silently
        # NULL) and the routing loop keys off it to retry/park instead of
        # treating the cut-off text as a finished stage.
        usage = dict(usage or {})
        usage["died"] = died

    if not full_text.strip() and not died:
        if live:
            live.note("no text from the run — asking the model for a closing summary")
        try:
            from src.task_endpoint import task_llm_call_async
            # A run ends with no text for several reasons; running out of rounds
            # is only one of them (a round that returns tool calls and no prose
            # is the common other). `exhausted` is the only honest signal for
            # which one happened — say what actually happened, and nothing else.
            #
            # Asserting "You ran out of steps" unconditionally was a lie the
            # model then repeated as fact: reviews came back headed "partial
            # verification — step budget exhausted" at round 21 of 50, hedged to
            # VERDICT: CHANGES on those grounds, and bounced the ticket into
            # another coder round over a budget that was never touched.
            rounds = int((usage or {}).get("rounds") or 0)
            spent = f" after {rounds} of {max_rounds} rounds" if rounds else ""
            if exhausted:
                grace = f"You ran out of steps — all {max_rounds} rounds are used up. "
            else:
                grace = (
                    f"Your run ended{spent} without you writing any answer text. Your step "
                    "budget was NOT exhausted and nothing cut this run short — do not describe "
                    "it as running out of steps, hitting a budget, or being interrupted, and do "
                    "not hedge your conclusion on those grounds. Base it on the evidence below. "
                )
            grace += (
                "Here's what your tools returned:\n" + "\n".join(tool_results[-5:])
                if tool_results else "No tool results were captured."
            )
            grace += "\n\n" + grace_task
            full_text = await task_llm_call_async(
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": grace},
                ],
                fallback_url=chat_url,
                fallback_model=model,
                fallback_headers=headers,
                owner=owner or None,
                timeout=30,
            ) or ""
            full_text = full_text.strip()
        except Exception as e:
            logger.warning("ticket_pipeline: grace summary failed: %s", e)
            if tool_results:
                full_text = "\n".join(tool_results[-5:])

    return full_text or "(no output)", usage, exhausted


def _tool_tally(tool_events: Optional[List[Dict]]) -> Dict[str, int]:
    """{tool name: call count} for a run — the debug view of where rounds went.

    Only the names and counts: the raw tool_events carry every command and its
    full output, which is far too heavy for a comment's meta column.
    """
    tally: Dict[str, int] = {}
    for ev in tool_events or []:
        if not isinstance(ev, dict):
            continue
        name = str(ev.get("tool") or "?")
        tally[name] = tally.get(name, 0) + 1
    return dict(sorted(tally.items(), key=lambda kv: (-kv[1], kv[0])))


def _unpack_stage_result(result) -> Tuple[str, Optional[Dict], bool]:
    """Normalise a stage result to ``(text, usage, exhausted)``.

    Real runs return the 3-tuple; tests stub _run_stage with bare text or the
    older 2-tuple, and both must keep working.
    """
    if isinstance(result, tuple):
        text = result[0] if len(result) > 0 else ""
        usage = result[1] if len(result) > 1 else None
        exhausted = bool(result[2]) if len(result) > 2 else False
        return text, usage, exhausted
    return result, None, False


# ── Small text utilities ─────────────────────────────────────────────────────
def _short(text: str, max_lines: int = 6, max_chars: int = 600) -> str:
    """Trim model output to a compact, comment-sized snippet."""
    text = (text or "").strip()
    if not text:
        return ""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    snippet = "\n".join(lines[:max_lines])
    if len(snippet) > max_chars:
        snippet = snippet[:max_chars].rstrip() + "…"
    return snippet


_COMMENT_MAX_CHARS = 15000   # runaway guard only — not a display trim


def _full(text: str) -> str:
    """Full agent output for a ticket comment, capped only against runaways.

    Stage comments used to go through _short(), which cut the agent's
    reasoning mid-sentence after 6 lines. The comment is the ONLY place this
    output exists, so store it whole; the board UI collapses long comments
    behind a "Show more" toggle instead.
    """
    text = (text or "").strip()
    if len(text) > _COMMENT_MAX_CHARS:
        text = text[:_COMMENT_MAX_CHARS].rstrip() + "\n… [truncated]"
    return text


def _one_line(text: str, limit: int = 200) -> str:
    """Collapse ``text`` to a single line of at most ``limit`` characters.

    The verdict banner on the board card / detail dialog is one line — anything
    with a newline in it would break the layout, and anything long defeats the
    purpose of a summary you can read at a glance.
    """
    one = " ".join((text or "").split()).strip()
    if len(one) > limit:
        # Reserve one character for the ellipsis so the result never exceeds
        # ``limit`` — the marker is part of the budget, not on top of it.
        one = one[:limit - 1].rstrip() + "…"
    return one


def _set_outcome(ticket_id: str, owner: Optional[str], result: str, summary: str,
                 verdict: Optional[str] = None, by: str = "System") -> None:
    """Record the short, at-a-glance verdict of a finished run.

    Written into ``pipeline_state["outcome"]`` at every point where a run ends,
    derived purely from the branch the pipeline already took — no extra model
    call, no log parsing. The board reads it for the card chip and the banner
    at the top of the detail dialog.

    ``result`` is one of pass/changes/fail/respec/incomplete/unreviewed/
    stopped/error. Never raises: a failed outcome write must not break a
    pipeline run that otherwise finished fine.
    """
    try:
        _update_state(ticket_id, owner, outcome={
            "result": result,
            "verdict": verdict,
            "by": by or "System",
            "summary": _one_line(summary),
            "at": datetime.datetime.utcnow().isoformat() + "Z",
        })
    except Exception:
        logger.debug("ticket_pipeline: outcome write failed", exc_info=True)


# Spec-structure gates: a heading-ish line (markdown #s or **bold**, English or
# German) for the Goal section and the Acceptance-criteria section the
# formulator preamble mandates. Line-anchored so prose mentions don't count.
_SPEC_GOAL_RE = re.compile(r"^\s{0,3}(?:#{1,6}\s*|\*{2})?\s*(?:goal|ziel)\b", re.I | re.M)
_SPEC_AC_RE = re.compile(r"^\s{0,3}(?:#{1,6}\s*|\*{2})?\s*(?:acceptance\s+criteria|akzeptanzkriterien)\b",
                         re.I | re.M)


def _extract_spec(text: Optional[str]) -> Optional[str]:
    """The structured specification inside a formulator run's output, or None.

    A stage run's text is EVERY streamed delta concatenated — exploration
    narration included. When the round cap hits mid-exploration the text ends
    with "Let me check …" and contains no spec at all; accepting that verbatim
    replaced the ticket description with a narrative the coder cannot
    implement. Only text from the first Goal heading onward counts, and only
    when an Acceptance-criteria section is present too (narration ahead of a
    real spec is stripped as a side effect).
    """
    text = (text or "").strip()
    if _looks_empty(text):
        return None
    m = _SPEC_GOAL_RE.search(text)
    if not m:
        return None
    spec = text[m.start():].strip()
    if len(spec) < 40 or not _SPEC_AC_RE.search(spec):
        return None
    return spec


# Line-anchored so a stray "…change verdict: pass once fixed" in prose can't flip
# a FAIL to PASS. The reviewer preamble puts "VERDICT: …" on its own line.
_VERDICT_RE = re.compile(r"^\s*verdict\s*[:\-]\s*(pass|fail|changes|respec)", re.I | re.M)
_EXTRA_RE = re.compile(r"^\s*extra\s*[:\-]\s*(.+?)\s*$", re.I | re.M)

# Markers of a non-answer: _run_agent's placeholder, or the LLM core's canned
# "empty response" string that a model returns when it produces no text at all.
_EMPTY_MARKERS = ("(no output)", "the model returned an empty response")


def _looks_empty(text: str) -> bool:
    """True if the model produced no usable content (blank or a canned error)."""
    t = (text or "").strip().lower()
    return (not t) or any(t.startswith(m) for m in _EMPTY_MARKERS)


def _parse_verdict(text: str) -> Tuple[str, List[str]]:
    matches = _VERDICT_RE.findall(text or "")
    verdict = matches[-1].upper() if matches else "CHANGES"  # ambiguous => never auto-PASS
    extras = [m.strip() for m in _EXTRA_RE.findall(text or "") if m.strip()]
    # De-dupe, cap to a sane number
    seen, uniq = set(), []
    for e in extras:
        k = e.lower()
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    return verdict, uniq[:5]


def _review_feedback(text: str) -> str:
    """Coder-bound feedback: the full reviewer notes minus VERDICT/EXTRA control lines.

    A head-cut via _short() would keep only the FIRST lines — but the reviewer
    puts its REQUIRED CHANGES list at the END, right before the verdict, so
    the coder would get generic notes and lose the actual fix list.

    No display trim here: this text is the next stage's ONLY view of the
    review (and the bounce comment's body), so a 1500-char cap cut the fix
    list mid-sentence. Guard only against runaways, tail-first — the end
    (REQUIRED CHANGES / SPEC PROBLEMS) is the part the next stage needs.
    """
    lines = [ln for ln in (text or "").splitlines()
             if not _VERDICT_RE.match(ln) and not _EXTRA_RE.match(ln)]
    out = "\n".join(lines).strip()
    if len(out) > _COMMENT_MAX_CHARS:
        out = "[… start truncated]\n" + out[-_COMMENT_MAX_CHARS:].lstrip()
    return out


_VERDICT_WORD_RE = re.compile(r"\b(pass|fail|changes|respec)\b", re.I)


def _is_a_review(text: str) -> bool:
    """Does this text actually contain a review, or just the run's opening line?

    The point of ``_extract_verdict`` is a reviewer that judged the work and
    forgot the VERDICT line. A run that ended after its first sentence judged
    nothing — grading THAT is not classification, it is invention, and it
    reliably invents the same answer: the grader is handed a spec with no
    acceptance criteria (there is no Formulator to write them), and its menu
    defines RESPEC as exactly "no verifiable criteria". Every RESPEC on this
    board was produced this way, each from a single line of narration.
    """
    body = "\n".join(ln for ln in (text or "").splitlines()
                     if not _VERDICT_RE.match(ln) and not _EXTRA_RE.match(ln)).strip()
    if re.search(r"(?im)^\s*(not\s+)?met\b|REQUIRED CHANGES|SPEC PROBLEMS", body):
        return True
    return len(body) >= 200


async def _extract_verdict(ticket_id: str, owner: Optional[str], review_text: str) -> Optional[str]:
    """Second-chance verdict: ask the reviewer model to classify its own review.

    Small local models often review correctly but forget the required
    ``VERDICT:`` line (or return only a tool call). Rather than read that as
    CHANGES and loop the coder, ask once — tersely — for a single-word verdict.
    Returns 'PASS'|'FAIL'|'CHANGES' (plus 'RESPEC' only where a Formulator can
    act on it) or None when there is nothing to classify.
    """
    resolved = _resolve_stage("reviewer", owner)
    if not resolved:
        return None
    review = (review_text or "").strip()
    if not _is_a_review(review):
        logger.info("ticket_pipeline: reviewer wrote no review (%d chars) — not grading it",
                    len(review))
        return None
    chat_url, model, headers = resolved
    snap = _ticket_snapshot(ticket_id, owner) or {}
    spec = (snap.get("description") or "").strip()
    # Tail-cut the review, not head-cut: the reviewer's conclusion (NOT MET
    # lines, REQUIRED CHANGES/SPEC PROBLEMS) sits at the END of its notes.
    if len(review) > 4000:
        review = "[… start truncated]\n" + review[-4000:].lstrip()
    # The menu decides what can come back. With no Formulator, listing RESPEC —
    # defined as "no verifiable criteria", which is the normal state of a
    # hand-written ticket — invites the one verdict the routing can only park on.
    respec = _respec_available()
    words = "PASS, FAIL, CHANGES" + (", RESPEC" if respec else "")
    respec_def = (" RESPEC = the specification itself is unusable "
                  "(no verifiable criteria / not an implementable spec)." if respec else
                  " Judge the IMPLEMENTATION, not the specification: this ticket is a human's "
                  "own prose and is not expected to have an acceptance-criteria section.")
    prompt = (
        "Grade whether a coding task was correctly implemented.\n\n"
        f"SPECIFICATION:\n{spec[:3000]}\n\n"
        f"REVIEWER NOTES:\n{review}\n\n"
        f"Answer with EXACTLY ONE WORD on a single line — one of: {words}.\n"
        "PASS = spec fully and correctly implemented. FAIL = not implemented or broken. "
        "CHANGES = mostly done but needs fixes." + respec_def + " Output only the word."
    )
    try:
        from src.task_endpoint import task_llm_call_async
        out = await task_llm_call_async(
            messages=[{"role": "user", "content": prompt}],
            fallback_url=chat_url, fallback_model=model, fallback_headers=headers,
            owner=owner or None, timeout=30,
        ) or ""
    except Exception as e:
        logger.warning("ticket_pipeline: verdict extraction failed: %s", e)
        return None
    m = _VERDICT_WORD_RE.search(out or "")
    return m.group(1).upper() if m else None


async def _spec_rescue(ticket_id: str, owner: Optional[str], narration: str,
                       *, effort: Optional[str] = None,
                       feedback: Optional[str] = None,
                       out_of_steps: bool = True) -> Optional[str]:
    """Write the final spec from the formulator's exploration notes, without tools.

    Two callers share this (the tool-side twin of _extract_verdict):
    - ``out_of_steps=True`` — rescue: the loop ended mid-exploration with no
      structured spec in its text.
    - ``out_of_steps=False`` — deep-think synthesis: the standard finalization
      when a stage effort is configured. ``effort`` turns on adaptive thinking
      + output_config.effort for Anthropic models that support it, so the
      spec is REASONED OUT rather than dashed off; this is safe here (and not
      in the exploration loop) because the call carries no tool history.

    Returns the raw reply; the caller validates it via _extract_spec.
    """
    resolved = _resolve_stage("formulator", owner)
    if not resolved:
        return None
    chat_url, model, headers = resolved
    snap = _ticket_snapshot(ticket_id, owner) or {}
    notes = (narration or "").strip()
    # Tail-cut: the most recent findings are the most grounded ones.
    if len(notes) > 8000:
        notes = "[… start truncated]\n" + notes[-8000:].lstrip()
    prompt = (
        f"# Ticket to reformulate\n\nTitle: {snap.get('title', '')}\n\n"
        f"Current description:\n{snap.get('description') or '(no description)'}\n\n"
        f"You already explored the workspace for this ticket; these are your notes:\n{notes}\n\n"
    )
    if feedback:
        prompt += ("The Reviewer rejected the previous specification — fix exactly these "
                   f"problems:\n{feedback}\n\n")
    if out_of_steps:
        prompt += (
            "You ran out of steps before writing the final specification. Write it NOW from these "
            "notes, in exactly the required structure (## Goal / ## Context / ## Steps / "
            "## Acceptance criteria / ## Out of scope). State only facts your notes verify. "
            "Output only the specification."
        )
    else:
        prompt += (
            "Now write the FINAL specification from these notes, in exactly the required "
            "structure (## Goal / ## Context / ## Steps / ## Acceptance criteria / "
            "## Out of scope). Think it through carefully before writing: spec the whole feature — "
            "including the parts the user would assume without writing them down — and list the "
            "adjacent ideas you deliberately left out under Out of scope; resolve ambiguities the "
            "way an experienced colleague on this project would and record the assumption under "
            "Context; make every acceptance criterion objectively verifiable, order the "
            "steps so each builds on the previous one, and carry over every file path, symbol "
            "name, command and fact the coder will need — the coder is a SMALLER model, has no "
            "web access, and sees ONLY your specification. State only facts your notes verify. "
            "Output only the specification."
        )
    try:
        # The formulator's OWN model must write the spec — task_llm_call_async
        # would rank a configured Background-Tasks endpoint (often a small
        # utility model) above it. Pin the stage endpoint first and keep the
        # task chain only as an outage fallback.
        from src.task_endpoint import resolve_task_candidates
        from src.interactive_gate import wait_for_interactive_quiet
        from src.llm_core import llm_call_async_with_fallback
        candidates = [(chat_url, model, headers or {})] + resolve_task_candidates(
            fallback_url=chat_url, fallback_model=model, fallback_headers=headers,
            owner=owner or None,
        )
        await wait_for_interactive_quiet("ticket spec synthesis")
        return await llm_call_async_with_fallback(
            candidates,
            messages=[{"role": "system", "content": CORE_PREAMBLE["formulator"]},
                      {"role": "user", "content": prompt}],
            # Deep thinking at xhigh can legitimately run for minutes.
            timeout=300 if effort else 120,
            effort=effort or None,
            workload="background",
        )
    except Exception as e:
        logger.warning("ticket_pipeline: spec rescue failed: %s", e)
        return None


# ── Stage resolution ─────────────────────────────────────────────────────────
def _resolve_stage(stage: str, owner: Optional[str]) -> Optional[Tuple[str, str, Dict]]:
    """(chat_url, model, headers) for a stage's configured model, or None."""
    from src.endpoint_resolver import resolve_endpoint_by_id
    cfg = get_stage_config(stage)
    return resolve_endpoint_by_id((cfg.get("endpoint_id") or "").strip(),
                                  (cfg.get("model") or "").strip() or None,
                                  owner)


# ── Child ticket creation (reviewer EXTRA ideas) ─────────────────────────────
def _create_child_ticket(owner: Optional[str], title: str,
                         parent_title: str = "", parent_id: Optional[str] = None,
                         group_name: Optional[str] = None) -> str:
    """Create a follow-up ticket in New (source=agent), linked to its origin ticket.

    The child is deliberately NOT enrolled in the pipeline. Reviewer extras
    used to auto-run through the full three-stage pipeline (up to 5 per review,
    two depth levels deep) — a single ticket could fan out into dozens of
    model runs and burn the whole usage budget. Every extra idea now waits in
    New until the user approves it via "Assign to AI"."""
    from core.database import SessionLocal, Ticket
    from sqlalchemy import func as _func
    from routes.ticket_routes import _log_event
    db = SessionLocal()
    try:
        cnt = db.query(_func.count(Ticket.id)).filter(Ticket.status == "New")
        if owner is not None:
            cnt = cnt.filter(Ticket.owner == owner)
        position = cnt.scalar() or 0
        cid = str(uuid.uuid4())
        # The child's Formulator sees only title+description — carry the full
        # idea text and the parent context over, not just a boilerplate line.
        desc = "Follow-up proposed by the Reviewer (out of scope of the original ticket"
        desc += f" '{parent_title}'" if parent_title else ""
        desc += f").\nIdea: {title}"
        t = Ticket(
            id=cid, owner=owner, title=title[:200] or "Follow-up",
            description=desc,
            status="New", position=position, source="agent", pipeline_state=None,
            parent_id=parent_id,
            # Follow-ups stay in the parent's project group (same workspace folder).
            group_name=group_name,
        )
        db.add(t)
        _log_event(db, cid, "created", "Reviewer", to_value="New")
        if parent_id:
            _log_event(db, cid, "linked", "Reviewer", field="parent", to_value=parent_id)
            _log_event(db, parent_id, "linked", "Reviewer", field="child", to_value=cid)
        db.commit()
        return cid
    finally:
        db.close()


# ── Code knowledge graph ─────────────────────────────────────────────────────
GRAPH_DIR = "graphify-out"
GRAPH_BUILD_TIMEOUT_S = 180.0
# One build at a time per workspace: two tickets in the same group would
# otherwise race, writing the same graphify-out/ files concurrently.
_graph_locks: Dict[str, asyncio.Lock] = {}


def _ticket_workspace(owner: Optional[str], group: Optional[str],
                      title: Optional[str] = None) -> Optional[str]:
    """The folder a ticket's agents work in.

    Precedence — the rule the whole feature turns on:

    1. a workspace named explicitly in the ticket TITLE ("[workspace: /path]"),
    2. else the group's workspace (its own root and/or project subfolder) when
       the ticket is grouped — a grouped ticket NEVER leaves it,
    3. else the configured coder workspace.

    Non-raising twin of the resolution in _run_stage, for callers (like the
    post-coder graph refresh) that only want the path.
    """
    from src.tool_execution import vet_workspace
    override = _title_workspace(title)
    if override:
        return override
    base = vet_workspace(_coder_workspace())
    if group:
        return _group_workspace(base or "", owner, group)
    return base


async def _ensure_code_graph(workspace: Optional[str], *, rebuild: bool = False) -> bool:
    """Build/refresh the graphify graph for ``workspace``. Never raises.

    Deterministic on purpose: whether a graph exists is a fact the harness can
    check for free, so it does not belong in a prompt. Asking the model to run
    `graphify update .` costs rounds it should be spending on the ticket, and
    it may simply not bother — the same reason column transitions are the
    harness's job and not the agent's.

    Returns True if a usable graph is present afterwards. A missing binary,
    timeout or non-zero exit is logged and swallowed: the graph is an
    accelerator, and the agent still has grep if it is absent.
    """
    if not workspace or not os.path.isdir(workspace):
        return False
    graph_json = os.path.join(workspace, GRAPH_DIR, "graph.json")
    if os.path.exists(graph_json) and not rebuild:
        return True
    import shutil
    binary = shutil.which("graphify")
    if not binary:
        logger.info("ticket_pipeline: graphify not installed — skipping code graph for %s", workspace)
        return False

    lock = _graph_locks.setdefault(workspace, asyncio.Lock())
    async with lock:
        # Another ticket may have built it while we waited for the lock.
        if os.path.exists(graph_json) and not rebuild:
            return True
        try:
            proc = await asyncio.create_subprocess_exec(
                binary, "update", ".",
                cwd=workspace,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=GRAPH_BUILD_TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                logger.warning("ticket_pipeline: code graph build timed out after %.0fs in %s",
                               GRAPH_BUILD_TIMEOUT_S, workspace)
                return os.path.exists(graph_json)
            if proc.returncode != 0:
                logger.warning("ticket_pipeline: graphify update failed (rc=%s) in %s: %s",
                               proc.returncode, workspace, (out or b"")[-400:].decode(errors="replace"))
                return os.path.exists(graph_json)
            logger.info("ticket_pipeline: code graph %s for %s",
                        "refreshed" if rebuild else "built", workspace)
        except Exception:
            logger.exception("ticket_pipeline: code graph build errored in %s", workspace)
            return os.path.exists(graph_json)
    return os.path.exists(graph_json)


# ── The stages ───────────────────────────────────────────────────────────────
async def _run_stage(stage: str, ticket_id: str, owner: Optional[str],
                     feedback: Optional[str] = None, *,
                     pulse: Optional["_Pulse"] = None) -> Tuple[str, Optional[Dict], bool]:
    """Run one stage's agent. Returns (text, token usage, hit-round-cap).

    Caller handles routing. ``pulse`` is the caller's stall watchdog: it is
    keyword-only with a default so the many tests that stub this function with
    the plain ``(stage, ticket_id, owner, feedback=None)`` signature keep working.

    Raises RuntimeError('__disabled__') / RuntimeError('__misconfig__:<msg>') for
    the caller to park/skip gracefully.
    """
    cfg = get_stage_config(stage)
    name = cfg.get("name") or stage.capitalize()
    if not cfg.get("enabled"):
        raise RuntimeError("__disabled__")

    resolved = _resolve_stage(stage, owner)
    if not resolved:
        raise RuntimeError(f"__misconfig__:Model for '{name}' is not configured or is disabled.")
    chat_url, model, headers = resolved

    snap = _ticket_snapshot(ticket_id, owner)
    if not snap:
        raise RuntimeError("__misconfig__:Ticket not found.")

    # Coder/reviewer require the workspace; the formulator gets it too (its
    # tools are read-only) so the spec can cite real paths and symbols instead
    # of guessed ones — but optionally: a blind rewrite still beats none.
    #
    # Precedence: an explicit "[workspace: /path]" in the ticket TITLE wins;
    # otherwise a grouped ticket always stays in its group's workspace (the
    # group's own root and/or its project subfolder); otherwise the configured
    # coder workspace.
    from src.tool_execution import vet_workspace
    workspace = _title_workspace(snap.get("title"))
    if not workspace:
        workspace = vet_workspace(_coder_workspace())
        if snap.get("group"):
            workspace = _group_workspace(workspace or "", owner, snap["group"])
            if not workspace:
                raise RuntimeError(f"__misconfig__:The workspace for group '{snap['group']}' is "
                                   "invalid — it must be a usable directory (its own workspace "
                                   "root, or a folder inside the coder workspace).")
    if stage in ("coder", "reviewer") and not workspace:
        raise RuntimeError("__misconfig__:The Coder workspace directory is not set or is invalid.")

    # Settings override for the round cap (0/empty = stage default).
    try:
        max_rounds = int(cfg.get("max_rounds") or 0)
    except (TypeError, ValueError):
        max_rounds = 0
    if max_rounds <= 0:
        max_rounds = _STAGE_MAX_ROUNDS.get(stage, 15)

    live = _LiveProgress(ticket_id, owner, stage, name, max_rounds, model=model, pulse=pulse)
    live.start()   # the ticket shows the stage as live from second one
    try:
        # First contact with a project folder builds the graph, so the agent
        # opens its run with a map instead of spending rounds discovering the
        # layout. It can take minutes on a big tree, so say so on the ticket
        # rather than letting the stage look idle before its first round.
        live.note("building the code knowledge graph for the workspace…")
        await _ensure_code_graph(workspace)
        live.note("")

        system = _stage_system_prompt(stage, cfg)
        # The reviewer is handed the change surface the CODER's run recorded —
        # it runs as its own stage (often after a restart), so the only way it
        # can know is through pipeline_state.
        changed = _get_state(ticket_id, owner).get("changed_files") if stage == "reviewer" else None
        user = _build_user_message(stage, snap, workspace, feedback, changed=changed)
        user += _skills_context(stage, snap.get("skills") or [], owner)
        relevant, disabled = _compute_tools(stage)
        # Only the coder writes; recording the reviewer's (there are none — it
        # has no write tools) or the formulator's would just add noise.
        touched: Optional[Set[str]] = set() if stage == "coder" else None

        tool_timeout = _stage_seconds(stage, "tool_timeout", _STAGE_TOOL_TIMEOUT)

        logger.info("ticket_pipeline: running %s on ticket %s (model=%s, max_rounds=%d, tool_timeout=%.0fs)",
                    stage, ticket_id[:8], model, max_rounds, tool_timeout)
        try:
            return await _run_agent(
                system=system, user=user, chat_url=chat_url, model=model, headers=headers,
                owner=owner, workspace=workspace, relevant=relevant, disabled=disabled,
                max_rounds=max_rounds,
                grace_task=_grace_task(stage),
                tool_timeout=tool_timeout,
                live=live,
                touched=touched,
            )
        finally:
            # Persist in a finally: a coder run that crashed or ran out of steps
            # still wrote files, and that is exactly when the reviewer most needs
            # to know which ones.
            if touched:
                _update_state(ticket_id, owner, changed_files=sorted(touched))
    finally:
        # The stage is over either way — leaving the last "running bash…"
        # snapshot behind would show a finished ticket as still working, and a
        # leaked heartbeat would keep writing to a ticket nobody is working on.
        live.stop()
        _clear_live(ticket_id, owner)


def _stage_deadlines(stage: str) -> Tuple[float, float]:
    """(stall_seconds, max_seconds) for ``stage``, both settings-overridable.

    The stall bound is floored above the stage's own tool cap: a single tool call
    is allowed to run that long in silence, so a stall window at or below it
    would fire on a healthy stage sitting in one legitimately slow command.
    """
    stall = _stage_seconds(stage, "stall_seconds", _STAGE_STALL_SECONDS)
    tool_timeout = _stage_seconds(stage, "tool_timeout", _STAGE_TOOL_TIMEOUT)
    stall = max(stall, tool_timeout + _STALL_TOOL_MARGIN_S)
    ceiling = _stage_seconds(stage, "max_seconds", _STAGE_MAX_SECONDS.get(stage, 3600.0))
    return stall, ceiling


def _stage_coro(stage: str, ticket_id: str, owner: Optional[str],
                feedback: Optional[str], pulse: "_Pulse"):
    """Call ``_run_stage``, passing ``pulse`` only if the callable accepts it.

    Many tests monkeypatch ``_run_stage`` with the plain
    ``(stage, ticket_id, owner, feedback=None)`` signature. Probing keeps those
    stubs working, where a blanket ``except TypeError`` around the call would
    also swallow a genuine TypeError raised from inside a real stage.
    """
    try:
        takes_pulse = "pulse" in inspect.signature(_run_stage).parameters
    except (TypeError, ValueError):
        takes_pulse = False
    if takes_pulse:
        return _run_stage(stage, ticket_id, owner, feedback=feedback, pulse=pulse)
    return _run_stage(stage, ticket_id, owner, feedback=feedback)


async def _watch_stage(coro, pulse: "_Pulse", *, stall: float,
                       ceiling: float) -> Tuple[Any, str, float]:
    """Await a stage run under both deadlines.

    Returns ``(result, "", elapsed)`` when the stage finishes on its own, or
    ``(None, reason, elapsed)`` with reason ``"stall"``/``"ceiling"`` after
    cancelling it. Exceptions raised by the stage propagate unchanged — the
    caller's ``__disabled__``/``__misconfig__`` handling depends on that.
    """
    task = asyncio.ensure_future(coro)
    started = time.monotonic()
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_STALL_POLL_S)
            if done:
                return task.result(), "", time.monotonic() - started
            elapsed = time.monotonic() - started
            if pulse.idle_for() >= stall:
                reason = "stall"
            elif ceiling > 0 and elapsed >= ceiling:
                reason = "ceiling"
            else:
                continue
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            return None, reason, elapsed
    except BaseException:
        # Includes the pipeline being stopped by the user: never leave the stage
        # running detached, still writing to a ticket nobody is driving.
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        raise


# ── Orchestration ────────────────────────────────────────────────────────────
async def _drive(ticket_id: str, owner: Optional[str]) -> None:
    """Run the state machine for one ticket until it terminates."""
    state = _get_state(ticket_id, owner)
    stage = state.get("stage") or "formulator"
    feedback = state.get("feedback")
    coder_empty_runs = 0
    coder_cap_runs = 0
    died_runs = 0

    while stage:
        _update_state(ticket_id, owner, status="running", stage=stage)
        cfg = get_stage_config(stage)
        name = cfg.get("name") or stage.capitalize()

        # The Coder claims the ticket into the Working column while it implements
        # (from New/Ready on first run, or from Ready on a reviewer bounce-back).
        if stage == "coder" and cfg.get("enabled"):
            _move(ticket_id, owner, "Working", name)

        # Two different failures, two different deadlines. `stall` is the wedge
        # detector — no round, no tool, no token for that long means nobody is
        # home. `ceiling` is the absolute cap for a run that keeps twitching
        # without converging. Reporting them as one thing is how a working
        # reviewer got killed at 60 min under a comment claiming it was stuck.
        stall, ceiling = _stage_deadlines(stage)
        pulse = _Pulse()
        aborted = ""
        try:
            result, aborted, elapsed = await _watch_stage(
                _stage_coro(stage, ticket_id, owner, feedback, pulse),
                pulse, stall=stall, ceiling=ceiling)
        except RuntimeError as e:
            msg = str(e)
            if msg == "__disabled__":
                # Skip a deliberately disabled stage (advance to the next column).
                _post_comment(ticket_id, "System", f"⏭️ Stage '{name}' is disabled – skipped.")
                stage = _skip_stage(ticket_id, owner, stage)
                feedback = None
                continue
            if msg.startswith("__misconfig__:"):
                _post_comment(ticket_id, "System", f"⚠️ {msg.split(':', 1)[1]} — pipeline paused.")
                _set_outcome(ticket_id, owner, result="error", by="System",
                             summary="Pipeline paused: " + msg.split(':', 1)[1])
                _update_state(ticket_id, owner, status="error")
                return
            raise
        except asyncio.TimeoutError:
            # Raised from INSIDE the stage (an inner wait_for of its own), not by
            # our watchdog. Same thing to the user — it ran out of time — so give
            # it the same specific outcome rather than letting it surface as a
            # generic "Pipeline error" from the caller's catch-all.
            _clear_live(ticket_id, owner)
            logger.warning("ticket_pipeline: stage %s on ticket %s timed out internally",
                           stage, ticket_id[:8])
            _post_comment(
                ticket_id, "System",
                f"⏱️ Stage '{name}' timed out and was aborted. Whatever it wrote to the workspace "
                "is still there; re-assign to AI to retry.")
            _set_outcome(ticket_id, owner, result="error", by="System",
                         summary=f"Stage '{name}' timed out — nothing was verified.")
            _update_state(ticket_id, owner, status="error", stage=None)
            return
        if aborted:
            _clear_live(ticket_id, owner)
            mins = elapsed / 60
            last = pulse.what.strip()
            # Say what it was last seen doing: with a background job polled by
            # `sleep`, that one line is the difference between "the reviewer is
            # broken" and "the reviewer is waiting on a 50-minute test run".
            where = f"\n\nLast activity: `{_one_line(last, 200)}`" if last else ""
            if aborted == "stall":
                logger.warning("ticket_pipeline: stage %s on ticket %s made no progress for %.0fs "
                               "— aborted after %.0fs", stage, ticket_id[:8], stall, elapsed)
                _post_comment(
                    ticket_id, "System",
                    f"⏱️ Stage '{name}' did nothing for {stall / 60:.0f} min and was aborted — no "
                    "round, no tool call, no output, so it was genuinely wedged rather than slow. "
                    "Whatever it wrote to the workspace is still there; re-assign to AI to retry."
                    + where)
                summary = (f"Stage '{name}' was wedged for {stall / 60:.0f} min and was aborted — "
                           "nothing was verified.")
            else:
                logger.warning("ticket_pipeline: stage %s on ticket %s hit the %.0fs ceiling while "
                               "still active — aborted", stage, ticket_id[:8], ceiling)
                _post_comment(
                    ticket_id, "System",
                    f"⏱️ Stage '{name}' hit its {ceiling / 60:.0f} min ceiling and was aborted. It "
                    "was still working when it was cut off — this is a budget limit, not a crash, so "
                    "its work is unfinished rather than wrong. Whatever it wrote to the workspace is "
                    "still there. Re-assign to AI to continue, or give it more room in Settings → "
                    f"Ticket AI Agents → {name} → 'Max seconds'." + where)
                summary = (f"Stage '{name}' ran out of time after {mins:.0f} min while still "
                           "working — its result is incomplete, not verified.")
            _set_outcome(ticket_id, owner, result="error", by="System", summary=summary)
            _update_state(ticket_id, owner, status="error", stage=None)
            return

        # Tests may stub _run_stage with bare text or a 2-tuple; real runs
        # return (text, usage, exhausted).
        text, usage, exhausted = _unpack_stage_result(result)
        # Count every run against the ticket total — including empty/failed ones,
        # whose input tokens were billed all the same.
        _add_tokens(ticket_id, owner, usage)
        meta = {"stage": stage, **usage} if usage else None

        # A run that DIED (provider outage that outlasted the loop's own
        # transport retries) concluded nothing: its text stops wherever the
        # connection did. Routing on it is how a review cut off two rounds
        # before its verdict got graded into a PASS and the ticket into Done.
        # Re-run the stage — the ticket column is unchanged, so this is safe
        # for every stage — and if it dies again, park for a human.
        if (usage or {}).get("died"):
            died = usage["died"]
            died_runs += 1
            if died_runs <= STAGE_DIED_RETRIES:
                _post_comment(ticket_id, "System",
                              f"📡 The {name} run died on a transport error ({died}) — "
                              f"retrying the stage in {STAGE_DIED_BACKOFF_S:.0f}s "
                              f"(attempt {died_runs + 1}/{STAGE_DIED_RETRIES + 1}).",
                              meta=meta)
                await asyncio.sleep(STAGE_DIED_BACKOFF_S)
                continue  # same stage, same feedback
            _post_comment(
                ticket_id, name,
                f"⚠️ The {name} run died on a transport error ({died}) in all "
                f"{STAGE_DIED_RETRIES + 1} attempts — nothing was inferred from its "
                "partial output. Pipeline paused; check the model endpoint, then "
                "re-assign to AI to run this stage again.\n" + _full(text), meta=meta)
            _set_outcome(ticket_id, owner, result="error", by="System",
                         summary=f"{name} died on a transport error ({_one_line(died, 80)}) "
                                 "— no verdict or output was inferred; pipeline paused.")
            _update_state(ticket_id, owner, status="error", stage=None)
            return
        died_runs = 0

        # Stage succeeded — route by stage.
        if stage == "formulator":
            # Only a STRUCTURED spec may replace the description (it is the
            # coder's ONLY task source). The run's text is all streamed deltas
            # concatenated — when the round cap hit mid-exploration, that text
            # is narration ending in "Let me check …" with no spec in it, and
            # it used to be handed to the coder verbatim.
            spec = None
            synthesis_tried = False
            effort = _stage_effort("formulator")
            if effort and not _looks_empty(text):
                # Deep-think synthesis (default xhigh): the exploration loop
                # ran with tools and therefore thinking-off; the final spec
                # is written in ONE tool-less call with adaptive thinking at
                # the configured effort, where extended reasoning is safe.
                synthesis_tried = True
                spec = _extract_spec(await _spec_rescue(
                    ticket_id, owner, text,
                    effort=effort, feedback=feedback, out_of_steps=exhausted))
            if spec is None:
                spec = _extract_spec(text)
            if spec is None and not synthesis_tried and not _looks_empty(text):
                # Rescue: the run ended mid-exploration with no spec at all —
                # which is not the same as running out of rounds. Pass the real
                # signal; the default would tell the model it was cut off and
                # get a spec hedged around a limit it never hit.
                spec = _extract_spec(await _spec_rescue(
                    ticket_id, owner, text, out_of_steps=exhausted))
            if spec:
                _set_description(ticket_id, owner, spec, name)
                _post_comment(ticket_id, name, "✎ Ticket reformulated (core task unchanged). → Ready\n" + _full(spec), meta=meta)
            else:
                _post_comment(ticket_id, name,
                              "⚠️ The Formulator produced no structured spec (## Goal / ## Acceptance "
                              "criteria) — keeping the original description. → Ready", meta=meta)
            _move(ticket_id, owner, "Ready", name)
            feedback = None
            _update_state(ticket_id, owner, feedback=None)
            stage = "coder"

        elif stage == "coder":
            # An empty response (blank or the LLM core's canned "empty
            # response" string) means NOTHING was implemented — the run died
            # instantly (endpoint hiccup / rate-limit burst right after the
            # previous stage). Advancing anyway sent the reviewer chasing an
            # empty git diff and burned the review budget on no-ops. Retry
            # with a backoff instead; if it stays empty, park the ticket.
            if _looks_empty(text):
                coder_empty_runs += 1
                if coder_empty_runs <= CODER_EMPTY_RETRIES:
                    _post_comment(ticket_id, name,
                                  f"⚠️ The Coder model returned no output — retrying in "
                                  f"{CODER_EMPTY_BACKOFF_S:.0f}s (attempt {coder_empty_runs}/{CODER_EMPTY_RETRIES}).",
                                  meta=meta)
                    await asyncio.sleep(CODER_EMPTY_BACKOFF_S)
                    continue  # stage stays "coder"; reviewer feedback is preserved
                _post_comment(ticket_id, name,
                              f"⚠️ The Coder model returned no output after {CODER_EMPTY_RETRIES + 1} attempts — "
                              "nothing was implemented. Pipeline paused; ticket moved back to Ready. "
                              "Check the Coder model/endpoint (Settings → Ticket AI Agents), then re-assign to AI.",
                              meta=meta)
                _set_outcome(ticket_id, owner, result="incomplete", by=name,
                             summary="Coder returned no output — nothing was implemented; "
                                     "ticket back in Ready.")
                _move(ticket_id, owner, "Ready", name)
                _update_state(ticket_id, owner, status="error", stage=None)
                return
            coder_empty_runs = 0
            # Running out of rounds is NOT completion. The loop stops wherever
            # it happened to be — mid-install, mid-verification — and the text
            # it leaves behind reads like ordinary progress narration, which is
            # exactly how a cut-off run used to be announced as "complete" and
            # auto-advanced to Done. Hand the coder its own transcript and let
            # it finish; park the ticket if it still can't.
            if exhausted:
                coder_cap_runs += 1
                if coder_cap_runs <= CODER_CAP_CONTINUATIONS:
                    _post_comment(ticket_id, name,
                                  f"⏳ The Coder hit its step limit mid-task — the work is NOT finished. "
                                  f"Continuing where it left off (attempt {coder_cap_runs}/{CODER_CAP_CONTINUATIONS}).\n"
                                  + _full(text), meta=meta)
                    feedback = _CONTINUE_FEEDBACK + "\n\n" + _short(text, max_lines=20, max_chars=2000)
                    _update_state(ticket_id, owner, feedback=feedback)
                    continue  # stage stays "coder"
                _post_comment(ticket_id, name,
                              f"⚠️ The Coder ran out of steps {coder_cap_runs} times — the implementation is "
                              "incomplete and was NOT handed to the Reviewer. The ticket stays in Working with "
                              "whatever landed in the workspace so far. Raise the round cap "
                              "(Settings → Ticket AI Agents → Coder → max_rounds), narrow the ticket, then "
                              "re-assign to AI.\n" + _full(text), meta=meta)
                _set_outcome(ticket_id, owner, result="incomplete", by=name,
                             summary=f"Coder ran out of steps {coder_cap_runs}× — "
                                     "implementation incomplete and not reviewed.")
                _update_state(ticket_id, owner, status="error", stage=None)
                return
            coder_cap_runs = 0
            # The coder just changed the code, so the graph is now stale. Refresh
            # it here rather than asking the agent to: the reviewer and the next
            # coder run both start from an accurate map, at zero round cost.
            _snap_now = _ticket_snapshot(ticket_id, owner) or {}
            await _ensure_code_graph(
                _ticket_workspace(owner, _snap_now.get("group"), _snap_now.get("title")),
                rebuild=True)
            _post_comment(ticket_id, name, "🛠️ Implementation in the workspace complete. → Reviewable\n" + _full(text), meta=meta)
            _move(ticket_id, owner, "Reviewable", name)
            feedback = None
            _update_state(ticket_id, owner, feedback=None)
            stage = "reviewer"

        elif stage == "reviewer":
            # If the reviewer didn't emit a VERDICT line, give it one terse
            # second chance to classify (small models often forget the format).
            # Only if THAT also fails do we park — never loop the coder on a
            # reviewer that simply can't produce a verdict.
            if not _VERDICT_RE.search(text or ""):
                extracted = await _extract_verdict(ticket_id, owner, text)
                if extracted:
                    base = "" if _looks_empty(text) else text.strip() + "\n\n"
                    text = base + "VERDICT: " + extracted
                else:
                    _post_comment(
                        ticket_id, name,
                        "⚠️ The Reviewer produced no usable review — it ended without MET/NOT MET lines "
                        "and without a VERDICT. Nothing is inferred from that: the ticket stays in "
                        "Reviewable rather than being given a made-up verdict.\n"
                        "The run's own output is below. If it stops after an opening sentence, the run "
                        "died rather than declined — check the server log for that stage for "
                        "'FAILED to convert native call' (a tool the model was offered but the loop "
                        "cannot execute) or a stream error. If it explored but never concluded, raise "
                        "the round cap or the endpoint's context length. Then re-assign to AI.\n"
                        + _full(text),
                        meta=meta,
                    )
                    _set_outcome(ticket_id, owner, result="incomplete", by=name,
                                 summary="Reviewer produced no usable review (no MET lines, no "
                                         "VERDICT) — stays in Reviewable.")
                    _update_state(ticket_id, owner, status="error", stage=None)
                    stage = None
                    continue
            verdict, extras = _parse_verdict(text)
            # A reviewer that hit its round cap never finished looking, so NONE
            # of its verdicts is a judgement — not just its PASS. This used to
            # guard PASS only, which left the damaging half unguarded: a
            # truncated FAIL/CHANGES/RESPEC sent the ticket back for a full
            # coder (or formulator) run on evidence the reviewer itself says it
            # never gathered — "I exhausted my step budget ... I therefore have
            # no evidence" — and the next review, capped the same way, said the
            # same thing. Park once, with the reason, and let a human decide.
            # Extras are skipped too: half-finished reviews spawn junk tickets.
            if exhausted:
                _post_comment(
                    ticket_id, name,
                    f"⚠️ The Reviewer ran out of steps before finishing its review, so its "
                    f"'{verdict}' is not a verdict — the ticket stays in Reviewable instead of "
                    "being sent round again. Raise the round cap (Settings → Ticket AI Agents → "
                    "Reviewer → max_rounds) or review by hand.\n" + _full(text), meta=meta)
                _set_outcome(ticket_id, owner, result="incomplete", by=name, verdict=verdict,
                             summary=f"Reviewer ran out of steps before finishing — its "
                                     f"'{verdict}' is not a verdict; stays in Reviewable.")
                _update_state(ticket_id, owner, status="error", stage=None)
                stage = None
                continue
            # File child tickets for extra ideas — they NEVER run automatically;
            # the user reviews each one and starts it via "Assign to AI".
            parent_snap = (_ticket_snapshot(ticket_id, owner) or {}) if extras else {}
            parent_title = parent_snap.get("title", "")
            for extra in extras:
                _create_child_ticket(owner, extra,
                                     parent_title=parent_title, parent_id=ticket_id,
                                     group_name=parent_snap.get("group"))
                _post_comment(ticket_id, name,
                              f"➕ Extra idea → new ticket in New (assign it to the AI manually to run it): {extra}")

            if verdict == "PASS":
                _post_comment(ticket_id, name, "✅ Review passed – specification met. → Done\n" + _full(text), meta=meta)
                _set_outcome(ticket_id, owner, result="pass", by=name, verdict="PASS",
                             summary="Review passed — every acceptance criterion met. "
                                     "Ticket moved to Done.")
                _move(ticket_id, owner, "Done", name)
                _update_state(ticket_id, owner, status="done", stage=None)
                stage = None
            elif verdict == "RESPEC":
                # RESPEC only means anything if there IS a Formulator to act on
                # it. With the stage disabled the routing below would hand the
                # ticket to _skip_stage, which forwards it to the coder with the
                # description untouched — so the next review repeats this
                # verdict verbatim and the ticket ping-pongs until the counters
                # run out. The reviewer is told not to emit RESPEC in that case
                # (_REVIEWER_NO_FORMULATOR_NOTE); this catches the model that
                # emits it anyway, and says what actually needs to change.
                if not get_stage_config("formulator").get("enabled"):
                    _post_comment(
                        ticket_id, name,
                        "🚧 Review 'RESPEC' – the Reviewer wants the specification rewritten, but the "
                        "Formulator stage is disabled, so nothing can rewrite it and another coder run "
                        "would change nothing. The ticket stays in Reviewable.\n"
                        "Fix: enable Settings → Ticket AI Agents → Formulator, or write the ticket with "
                        "explicit acceptance criteria yourself.\n" + _full(text), meta=meta)
                    _set_outcome(ticket_id, owner, result="respec", by=name, verdict="RESPEC",
                                 summary="Reviewer wants the spec rewritten, but the Formulator "
                                         "stage is disabled — stays in Reviewable.")
                    _update_state(ticket_id, owner, status="error", stage=None)
                    stage = None
                    continue
                # The spec itself is unusable — no coder retry can fix that.
                # Bounce to the Formulator (bounded) with the reviewer's notes,
                # and give the fresh spec a full set of coder attempts.
                respecs = int(state.get("spec_retries") or 0)
                if respecs >= MAX_SPEC_RETRIES:
                    _post_comment(ticket_id, name,
                                  f"🚧 Review 'RESPEC' after {respecs} re-spec(s) – the specification is still "
                                  "unusable; please check manually. (stays in Reviewable)\n" + _full(text),
                                  meta=meta)
                    _set_outcome(ticket_id, owner, result="respec", by=name, verdict="RESPEC",
                                 summary=f"Specification still unusable after {respecs} "
                                         "re-spec(s) — check manually.")
                    _update_state(ticket_id, owner, status="error")
                    stage = None
                else:
                    feedback = _review_feedback(text) or _short(text, max_lines=8, max_chars=1000)
                    _post_comment(ticket_id, name,
                                  f"📝 Review 'RESPEC' – the specification is unusable; back to the Formulator "
                                  f"(re-spec {respecs + 1}/{MAX_SPEC_RETRIES}). → New\n" + _full(feedback),
                                  meta=meta)
                    _move(ticket_id, owner, "New", name)
                    state = _update_state(ticket_id, owner, spec_retries=respecs + 1,
                                          coder_retries=0, feedback=feedback)
                    stage = "formulator"
            else:
                retries = int(state.get("coder_retries") or 0)
                if retries >= MAX_CODER_RETRIES:
                    _post_comment(ticket_id, name, f"🚧 Review '{verdict}' after {retries} revisions – please check manually. (stays in Reviewable)\n" + _full(text), meta=meta)
                    _set_outcome(ticket_id, owner,
                                 result="fail" if verdict == "FAIL" else "changes",
                                 by=name, verdict=verdict,
                                 summary=f"Review '{verdict}' after {retries} revisions — "
                                         "not accepted, check manually.")
                    _update_state(ticket_id, owner, status="error")
                    stage = None
                else:
                    feedback = _review_feedback(text) or _short(text, max_lines=8, max_chars=1000)
                    _post_comment(ticket_id, name, f"🔁 Review '{verdict}' – back to the Coder (attempt {retries + 1}/{MAX_CODER_RETRIES}). → Ready\n" + _full(feedback), meta=meta)
                    _move(ticket_id, owner, "Ready", name)
                    state = _update_state(ticket_id, owner, coder_retries=retries + 1, feedback=feedback)
                    stage = "coder"
        else:
            stage = None

    if _get_state(ticket_id, owner).get("status") == "running":
        _update_state(ticket_id, owner, status="idle")


def _skip_stage(ticket_id: str, owner: Optional[str], stage: str) -> Optional[str]:
    """Advance the ticket past a disabled stage and return the next stage name."""
    if stage == "formulator":
        _move(ticket_id, owner, "Ready", "System")
        return "coder"
    if stage == "coder":
        _move(ticket_id, owner, "Reviewable", "System")
        return "reviewer"
    # reviewer disabled -> nothing left to do
    _move(ticket_id, owner, "Done", "System")
    _set_outcome(ticket_id, owner, result="unreviewed", by="System",
                 summary="Reviewer stage is disabled — moved to Done without a review.")
    _update_state(ticket_id, owner, status="done", stage=None)
    return None


async def _run_pipeline(ticket_id: str, owner: Optional[str]) -> None:
    """Claim the ticket and drive it through the pipeline (one at a time)."""
    async with _active_lock:
        duplicate = ticket_id in _active
        if not duplicate:
            _active.add(ticket_id)
            task = asyncio.current_task()
            if task is not None:
                _pipeline_tasks[ticket_id] = task
    if duplicate:
        # Somebody else is already driving this ticket. Bail out — but through
        # the same slot release as every other exit, or the AI slot stays taken
        # by a run this task never owned and the whole queue wedges for good.
        logger.info("ticket_pipeline: %s already in flight, skipping duplicate", ticket_id[:8])
        _release_ai_slot(ticket_id)
        await start_next_if_idle()
        return
    try:
        # stop() may have raced the spawn (requested before this task ever ran) —
        # honour it instead of resurrecting a pipeline the user just stopped.
        if _get_state(ticket_id, owner).get("status") == "stopped":
            return
        await _drive(ticket_id, owner)
    except asyncio.CancelledError:
        # Deliberate stop via stop() — record it and end the task cleanly.
        logger.info("ticket_pipeline: %s stopped by user", ticket_id[:8])
        _post_comment(ticket_id, "System", "⏹️ AI pipeline stopped by user.")
        _set_outcome(ticket_id, owner, result="stopped", by="System",
                     summary="AI pipeline stopped by user.")
        _update_state(ticket_id, owner, status="stopped", stage=None, feedback=None)
    except Exception as e:
        logger.exception("ticket_pipeline: unhandled error for %s", ticket_id)
        _post_comment(ticket_id, "System", f"⚠️ Pipeline error: {str(e)[:200]} — paused.")
        _set_outcome(ticket_id, owner, result="error", by="System",
                     summary=f"Pipeline error: {str(e)[:150]}")
        _update_state(ticket_id, owner, status="error")
    finally:
        _clear_live(ticket_id, owner)
        async with _active_lock:
            _active.discard(ticket_id)
            _pipeline_tasks.pop(ticket_id, None)
        # The whole pipeline run for this ticket is over here — all stages done,
        # and on the error/cancel paths too, so no AI agent is working on it any
        # more. Free the single AI slot and hand the baton to the next ticket
        # waiting in the "Assign to AI" queue. In a finally on purpose: a run
        # that throws must not wedge the queue.
        _release_ai_slot(ticket_id)
        try:
            await start_next_if_idle()
        except asyncio.CancelledError:
            # This task is being cancelled again mid-cleanup — the queue must
            # still move on, so retry the dispatch from a fresh task.
            _spawn(start_next_if_idle())
            raise
        except Exception:
            logger.exception("ticket_pipeline: dispatching the next queued ticket failed")


# ── Public API ───────────────────────────────────────────────────────────────
def is_active(ticket_id: str) -> bool:
    """True if a pipeline stage is currently in flight for this ticket (in-memory).

    This is the authoritative "busy" signal — unlike a persisted
    ``pipeline_state.status == 'running'`` it can't get stuck after a crash/
    restart (``_active`` starts empty), so a stale run never permanently blocks
    re-assignment.
    """
    return ticket_id in _active


def missing_config() -> List[str]:
    """Return human-readable blockers that prevent starting the pipeline.

    A DISABLED stage is not a blocker — the pipeline skips it (`_skip_stage`),
    so e.g. a coder-only setup is perfectly runnable. A stage blocks only when
    it is enabled but unusable: no endpoint, or the coder without a workspace.
    All stages disabled means there is nothing to run — that IS a blocker."""
    blockers = []
    any_enabled = False
    for stage in STAGES:
        cfg = get_stage_config(stage)
        name = cfg.get("name") or stage.capitalize()
        if not cfg.get("enabled"):
            continue
        any_enabled = True
        if not (cfg.get("endpoint_id") or "").strip():
            blockers.append(name)
        elif stage == "coder" and not _coder_workspace():
            blockers.append(f"{name} (Workspace)")
    if not any_enabled:
        blockers.append("all stages disabled — enable at least one")
    return blockers


async def stop(ticket_id: str, owner: Optional[str]) -> bool:
    """Stop the AI pipeline for a ticket. Returns True if anything was stopped.

    Cancels the in-flight asyncio task (the CancelledError handler in
    _run_pipeline records the stop). A ticket that only WAITS in the "Assign to
    AI" queue has no task — it is taken out of the queue instead, otherwise Stop
    would answer "nothing is running" while the badge keeps counting down and
    the run starts later anyway. If neither applies but the persisted state
    still says queued/running (e.g. stale after a restart), just mark the state
    stopped so the ticket unlocks for re-assignment.
    """
    async with _active_lock:
        task = _pipeline_tasks.get(ticket_id)
    if task is not None and not task.done():
        task.cancel()
        return True
    if _forget_queued(ticket_id, owner):
        # Waiting, not running: drop the resume intent too, so a later restart
        # does not resurrect the run the user just took off the queue.
        _update_state(ticket_id, owner, status="stopped", stage=None, feedback=None,
                      live=None, ai_resume=None, ai_queued_at=None)
        _post_comment(ticket_id, "System", "⏹️ Taken out of the AI queue.")
        _set_outcome(ticket_id, owner, result="stopped", by="System",
                     summary="Taken out of the AI queue before it ran.")
        return True
    state = _get_state(ticket_id, owner)
    if state.get("status") in ("queued", "running"):
        # `live` too: without it a killed run keeps its last progress block and
        # the card goes on looking like an agent is typing in it.
        _update_state(ticket_id, owner, status="stopped", stage=None, feedback=None,
                      live=None, ai_resume=None)
        _post_comment(ticket_id, "System", "⏹️ AI pipeline stopped.")
        _set_outcome(ticket_id, owner, result="stopped", by="System",
                     summary="AI pipeline stopped.")
        return True
    return False


def ai_queue_snapshot() -> Tuple[Optional[str], List[str]]:
    """(ticket the AI is working on right now, ticket ids waiting in FIFO order)."""
    return _ai_current, [tid for tid, _ in _ai_queue]


def get_queue_info(ticket_id) -> Dict[str, Any]:
    """Queue state of one ticket, for the UI badge ("In Queue: 2/5").

    Returns ``{"queued": bool, "queue_position": int | None, "queue_length": int}``:

    * ``queue_length`` — how many tickets wait in the queue right now; the
      ticket the AI is currently working on is NOT counted (it no longer waits).
    * waiting ticket -> ``queued=True`` and ``queue_position`` = its 1-based
      place in processing order (the one dispatched next has position 1).
    * anything else (never assigned, running right now, already finished, or an
      id nobody has ever seen) -> ``queued=False`` and ``queue_position=None``.

    Never raises for an unknown/None ticket id — the serialiser calls this for
    every ticket on the board.
    """
    waiting = [tid for tid, _ in _ai_queue]
    length = len(waiting)
    try:
        position = waiting.index(ticket_id) + 1
    except ValueError:
        return {"queued": False, "queue_position": None, "queue_length": length}
    return {"queued": True, "queue_position": position, "queue_length": length}


def board_activity() -> Dict[str, Any]:
    """Global "is the ticket board working right now" state for the sidebar dot.

    The board's sidebar entry shows the same pulsing dot Deep Research uses
    while it works, plus the number of tickets waiting in the "Assign to AI"
    queue. Both facts are global (one AI slot for the whole board), so this is
    deliberately a count-only snapshot — no ticket ids, nothing owner-specific:

    * ``running`` — an AI agent is working on some ticket right now (a stage is
      in flight, or the single AI slot is taken).
    * ``active`` — how many pipelines have a stage in flight.
    * ``queue_length`` — how many tickets wait in the FIFO queue; the ticket
      being worked on is NOT counted (it no longer waits).
    """
    return {
        "running": bool(_active) or _ai_current is not None,
        "active": len(_active),
        "queue_length": len(_ai_queue),
    }


def _release_ai_slot(ticket_id: str) -> None:
    """Free the single AI slot — but only if ``ticket_id`` still holds it."""
    global _ai_current
    if _ai_current == ticket_id:
        _ai_current = None


def _mark_waiting(ticket_id: str, owner: Optional[str]) -> None:
    """Persist "this ticket waits in the AI queue" so a restart can rebuild the FIFO."""
    try:
        _update_state(ticket_id, owner, ai_queued_at=time.time())
    except Exception:
        logger.debug("ticket_pipeline: could not persist the queue marker", exc_info=True)


def _forget_queued(ticket_id: str, owner: Optional[str] = None) -> bool:
    """Take a ticket out of the waiting FIFO (in memory). True if it was waiting.

    The persisted marker is cleared by the caller's own state write — every
    caller writes state anyway, and the dispatch path folds it into
    ``enroll_and_start``.
    """
    before = len(_ai_queue)
    _ai_queue[:] = [entry for entry in _ai_queue if entry[0] != ticket_id]
    return len(_ai_queue) != before


def forget_ticket(ticket_id: str) -> None:
    """A ticket is gone (deleted) — drop it from the queue.

    Only the in-memory FIFO: the row is deleted, so there is no marker left to
    clear, and an in-flight run for it is left to end on its own (this runs in a
    request worker thread, where cancelling an event-loop task is not safe).
    """
    if _forget_queued(ticket_id):
        logger.info("ticket_pipeline: deleted ticket %s removed from the AI queue", ticket_id[:8])


async def start_next_if_idle() -> bool:
    """Start the first queued ticket if no AI agent is working. True if one started.

    Does nothing while the slot is taken (an AI run is active), while the
    process is shutting down, or when the queue is empty. Called after every
    enqueue and — crucially — at the very end of every pipeline run
    (``_run_pipeline``'s finally, so completion, error and stop all reach it),
    which is what keeps the queue moving without user action.

    Skips entries that can no longer run (ticket deleted, start refused) and
    tries the next one instead — a dead entry must not stall everyone behind it.
    """
    global _ai_current
    if _ai_shutting_down:
        # Cancelling the active run during shutdown lands here via its finally.
        # Dispatching now would hand a ticket to a process that is already
        # closing: it gets moved to Working, marked running and dies seconds
        # later, looking "assigned but never worked on" until someone notices.
        return False
    if _ai_current is not None:      # an AI agent is still working on a ticket
        return False
    while _ai_queue:
        ticket_id, owner = _ai_queue.pop(0)
        if not _ticket_still_there(ticket_id, owner):
            logger.info("ticket_pipeline: queued ticket %s no longer exists — skipping",
                        ticket_id[:8])
            continue
        _ai_current = ticket_id
        logger.info("ticket_pipeline: Starting AI for ticket %s", ticket_id[:8])
        try:
            started = await enroll_and_start(ticket_id, owner)
        except Exception:
            logger.exception("ticket_pipeline: could not start queued ticket %s", ticket_id[:8])
            started = False
        if started:
            return True
        # Nothing is running for it, so nothing will ever release the slot —
        # free it here and give the rest of the queue its turn.
        _release_ai_slot(ticket_id)
    return False


def _ticket_still_there(ticket_id: str, owner: Optional[str]) -> bool:
    """True if the queued ticket still exists (and belongs to ``owner``)."""
    from core.database import SessionLocal
    db = SessionLocal()
    try:
        return _load_ticket(db, ticket_id, owner) is not None
    except Exception:
        return True          # DB hiccup: let the normal run path report it
    finally:
        db.close()


async def enqueue_ticket_for_ai(ticket_id: str, owner: Optional[str]) -> bool:
    """"Assign to AI" entry point: queue the ticket, start it when the AI is idle.

    Idle AI -> the run starts right away (as before). Busy AI -> the ticket waits
    in FIFO order and is started automatically once the active run has finished
    completely. Idempotent: re-assigning a ticket that is running or already
    waiting neither duplicates the queue entry nor starts it twice.

    Returns False only if the run was attempted and refused by the pipeline cap
    (caller maps to HTTP 429).
    """
    if ticket_id == _ai_current or any(tid == ticket_id for tid, _ in _ai_queue):
        logger.info("ticket_pipeline: ticket %s is already running or queued for AI — ignoring",
                    ticket_id[:8])
        return True
    _ai_queue.append((ticket_id, owner))
    if _ai_current is not None or _ai_shutting_down:
        # It really waits -> record that on the ticket, so a restart finds it.
        _mark_waiting(ticket_id, owner)
        logger.info("Ticket %s queued for AI (position %d)", ticket_id[:8], len(_ai_queue))
        return True
    return await start_next_if_idle()


def shutdown_ai_queue() -> None:
    """Stop dispatching — the process is going down. Called from the app shutdown.

    Waiting tickets keep their persisted marker and the ticket that was running
    keeps its ``running`` state, so ``restore_ai_queue()`` picks the board up
    again on the next start.
    """
    global _ai_shutting_down
    _ai_shutting_down = True


def _pipeline_states() -> List[Tuple[str, Optional[str], Dict]]:
    """(ticket_id, owner, pipeline_state) for every ticket that has one."""
    from core.database import SessionLocal, Ticket
    out: List[Tuple[str, Optional[str], Dict]] = []
    db = SessionLocal()
    try:
        for t in db.query(Ticket).filter(Ticket.pipeline_state.isnot(None)).all():
            try:
                state = json.loads(t.pipeline_state) or {}
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(state, dict):
                out.append((t.id, t.owner, state))
    except Exception:
        logger.exception("ticket_pipeline: could not read the persisted pipeline states")
    finally:
        db.close()
    return out


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


async def restore_ai_queue() -> Dict[str, int]:
    """Rebuild the "Assign to AI" queue after a restart. Call once at startup.

    A restart kills every run and empties the in-memory FIFO, but the board
    still shows what was going on — that mismatch is what used to strand
    tickets: the one being worked on kept a ``running`` state plus a live
    progress block (so its card looked busy forever), and everyone waiting
    behind it was simply forgotten. Here both are put right:

    * interrupted run (persisted ``running``/``queued``) -> live block cleared
      and re-queued at the FRONT, continuing at the stage it died in, with a
      comment saying so. Only ``MAX_RESTART_RESUMES`` times: after that it is
      parked in ``error`` so a crash loop can't bill tokens forever.
    * everyone who was waiting -> back into the FIFO in their original order
      (``ai_queued_at``).

    Then the first ticket is dispatched, unless the agents are unconfigured (the
    queue just stays put; the next assignment dispatches it).

    Returns a small ``{restored, resumed, abandoned}`` summary for the log/tests.
    """
    global _ai_shutting_down
    _ai_shutting_down = False
    if _ai_current is not None or _ai_queue or _active:
        # Never restore over a live board — this is startup-only.
        return {"restored": 0, "resumed": 0, "abandoned": 0}

    waiting: List[Tuple[float, str, Optional[str]]] = []
    resumed = abandoned = 0
    for ticket_id, owner, state in _pipeline_states():
        status = state.get("status")
        if status in ("running", "queued"):
            tries = int(_as_float(state.get("restart_resumes"))) + 1
            stage = state.get("stage") or "formulator"
            name = get_stage_config(stage).get("name") or stage.capitalize()
            if tries > MAX_RESTART_RESUMES:
                _update_state(ticket_id, owner, status="error", live=None,
                              ai_queued_at=None, ai_resume=None)
                _post_comment(
                    ticket_id, "System",
                    f"⚠️ The server restarted again while '{name}' was running — after "
                    f"{MAX_RESTART_RESUMES} automatic retries this ticket is parked instead of "
                    "picked up again. Re-assign it to the AI once it is clear why the restarts "
                    "keep happening.")
                _set_outcome(ticket_id, owner, result="error", by="System",
                             summary=f"Parked after {MAX_RESTART_RESUMES} server restarts "
                                     f"during '{name}'.")
                abandoned += 1
                continue
            _update_state(ticket_id, owner, status="stopped", live=None,
                          restart_resumes=tries, ai_resume=True, ai_queued_at=0.0)
            _post_comment(
                ticket_id, "System",
                f"🔄 The server restarted while '{name}' was running — the ticket went back into "
                "the AI queue and continues from that stage.")
            waiting.append((0.0, ticket_id, owner))   # 0.0 -> in front of the waiters
            resumed += 1
            continue
        if state.get("ai_queued_at"):
            waiting.append((_as_float(state.get("ai_queued_at")), ticket_id, owner))

    waiting.sort(key=lambda entry: entry[0])
    _ai_queue[:] = [(ticket_id, owner) for _, ticket_id, owner in waiting]
    restored = len(_ai_queue)
    if not restored:
        return {"restored": 0, "resumed": 0, "abandoned": abandoned}

    missing = missing_config()
    if missing:
        logger.warning("ticket_pipeline: %d ticket(s) restored into the AI queue, but the ticket "
                       "agents are not usable (%s) — they stay queued", restored, ", ".join(missing))
        return {"restored": restored, "resumed": resumed, "abandoned": abandoned}

    logger.info("ticket_pipeline: restored %d ticket(s) into the AI queue after a restart "
                "(%d resumed, %d parked)", restored, resumed, abandoned)
    await start_next_if_idle()
    return {"restored": restored, "resumed": resumed, "abandoned": abandoned}


async def enroll_and_start(ticket_id: str, owner: Optional[str]) -> bool:
    """Enrol a New ticket into the pipeline and kick off the Formulator in the background.

    Returns False if the concurrency cap is hit (caller maps to HTTP 429).

    Not the "Assign to AI" entry point any more — that is
    ``enqueue_ticket_for_ai``, which serialises runs and calls this one when the
    AI is idle.

    A ticket flagged ``ai_resume`` (put back by ``restore_ai_queue`` after the
    process died under it) continues at its persisted stage instead of starting
    over at the Formulator — restarting a reviewed ticket from scratch would
    throw away the spec and the coder's rounds.
    """
    if len(_active) >= MAX_ACTIVE_PIPELINES:
        logger.warning("ticket_pipeline: active-pipeline cap (%d) reached; rejecting %s",
                       MAX_ACTIVE_PIPELINES, ticket_id[:8])
        return False
    state = _get_state(ticket_id, owner)
    resume_stage = state.get("stage") if state.get("ai_resume") else None
    # Leaving the queue and (re)entering the pipeline: the marker goes with it.
    # `outcome` too: a run that is starting again must not keep showing the
    # verdict of the previous one ("✅ Passed" on a ticket the AI is re-doing).
    updates: Dict[str, Any] = {
        "enrolled": True, "status": "queued", "ai_queued_at": None, "ai_resume": None,
        "outcome": None,
    }
    if resume_stage:
        updates["stage"] = resume_stage          # keep feedback + retry counters
    else:
        updates.update(stage="formulator", coder_retries=0, spec_retries=0, feedback=None)
    _update_state(ticket_id, owner, **updates)
    _spawn(_run_pipeline(ticket_id, owner))
    return True
