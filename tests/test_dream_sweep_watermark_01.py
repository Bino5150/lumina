"""DREAM-SWEEP-WATERMARK-01 (GitHub issue #10, reported by @0utside1n).

Defect (confirmed at 1082a7a): ``tools.memory.load_chat_messages()`` returned
rows without ``created_at`` (or ``id``), while the idle sweep filtered them with
``m.get("created_at", "") > last``.  Once one sweep had completed in a process,
``"" > last`` was False for every row, so no later sweep ever saw a new message.

These tests drive the REAL persistence path (``save_chat_message`` ->
``load_chat_messages`` -> ``on_session_idle`` -> ``palace_store``) against an
isolated SQLite file.  Only provider inference (the backend and the My Human
curation call) is replaced with deterministic doubles; the storage and filtering
code under test is never mocked.

Progression contract pinned here:

* The boundary is the highest persisted ``chat_messages.id`` the sweep had in its
  load snapshot (AUTOINCREMENT: monotonic, never reused).  It is not a wall-clock
  timestamp, so in-flight arrivals, equal timestamps and clock changes cannot hide
  a message.
* It advances only once the sweep's nightstand write has durably succeeded.
* It lives in process memory.  A restart re-sweeps one bounded recent window.
* One sweep summarizes the newest eligible rows that fit: at most
  ``DREAM_WINDOW_MESSAGES`` rows and ``DREAM_INPUT_BUDGET_CHARS`` characters, chosen
  newest-first and sent whole.  Every row the boundary passes that never reached the
  prompt is counted in the log; a lone row longer than the budget is cut (start kept),
  marked and counted.
* The boundary only moves forward even when two sweeps of one chat overlap.
"""
from datetime import datetime

import pytest

import config
import core.dreaming as dreaming
import core.persistence as persistence
import tools.memory as memory
import tools.palace as palace
from core import emergency_stop
from core.db import connect


class Summarizer:
    """Deterministic stand-in for get_llm_backend().

    ``dreaming.run_summarization_call`` is real, so the prompt that reaches the
    backend is exactly what a sweep would send.  ``on_call`` runs while the call
    is "in flight", which is where messages can arrive or an emergency stop can
    latch.  ``result=None`` simulates a failed provider call.
    """

    def __init__(self):
        self.prompts = []
        self.result = "- a concrete dream summary"
        self.on_call = None

    def complete_utility(self, prompt, prefill="", max_tokens=500, temperature=0.3):
        self.prompts.append(prompt)
        if self.on_call is not None:
            self.on_call(prompt)
        return self.result


class World:
    def __init__(self, summarizer, shipped_min_tokens=None):
        self.summarizer = summarizer
        self.shipped_min_tokens = shipped_min_tokens
        self.chat = memory.create_chat("dream sweep watermark")
        self.curated_inputs = []

    def say(self, tag, count=1, role="user", **metadata):
        """Persist ``count`` rows whose content carries a unique marker ``tag-i``."""
        for i in range(count):
            memory.save_chat_message(
                self.chat, role, f"{tag}-{i} the owner discussed a concrete topic",
                metadata=metadata or None,
            )

    def say_long(self, tag, count=1, chars=900, role="user", **metadata):
        """Rows of realistic length: ``tag-i <filler> END-tag-i``, about ``chars`` long."""
        for i in range(count):
            filler = ("lorem ipsum " * (chars // 12 + 1))[:chars]
            memory.save_chat_message(
                self.chat, role, f"{tag}-{i} {filler} END-{tag}-{i}",
                metadata=metadata or None,
            )

    def sweep(self, epoch="none"):
        if epoch == "none":
            return dreaming.on_session_idle(self.chat)
        return dreaming.on_session_idle(self.chat, expected_epoch=epoch)

    def drawers(self):
        conn = connect()
        try:
            return [
                dict(r) for r in conn.execute(
                    "SELECT d.content, d.origin, d.tags FROM palace_drawers d "
                    "JOIN palace_rooms r ON d.room_id=r.id "
                    "JOIN palace_wings w ON r.wing_id=w.id "
                    "WHERE w.name='nightstand' AND r.name=? ORDER BY d.id",
                    (str(self.chat),),
                ).fetchall()
            ]
        finally:
            conn.close()

    def last_prompt(self):
        return self.summarizer.prompts[-1]

    def boundary(self):
        return dreaming._last_dream_sweep.get(self.chat)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "lumina.db"))
    monkeypatch.setattr(persistence, "PREFS_PATH", str(tmp_path / "prefs.json"))
    memory.init_chat_db()
    palace.init_palace_db()
    shipped_min_tokens = config.DREAM_MIN_TOKENS          # config.py's shipped default
    monkeypatch.setattr(config, "DREAM_SWEEP_ENABLED", True)
    monkeypatch.setattr(config, "DREAM_MIN_TOKENS", 1)
    monkeypatch.setattr(config, "HUMAN_PROFILE_CURATION_ENABLED", False)
    emergency_stop._reset_for_tests()
    dreaming._last_dream_sweep.clear()
    summarizer = Summarizer()
    monkeypatch.setattr(dreaming, "get_llm_backend", lambda: summarizer)
    yield World(summarizer, shipped_min_tokens)
    dreaming._last_dream_sweep.clear()
    emergency_stop._reset_for_tests()


def _frozen_clock(monkeypatch, moments):
    """Make tools.memory.save_chat_message() read ``moments[0]`` as 'now'."""
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moments[0]

    monkeypatch.setattr(memory, "datetime", Clock)


# --------------------------------------------------------------------------
# 1. Storage contract: the loader must expose what the sweep needs
# --------------------------------------------------------------------------

def test_load_chat_messages_exposes_persisted_id_and_created_at(world):
    world.say("store", 3)
    rows = memory.load_chat_messages(world.chat)

    conn = connect()
    try:
        stored = [tuple(r) for r in conn.execute(
            "SELECT id, created_at FROM chat_messages WHERE chat_id=? ORDER BY created_at",
            (world.chat,)).fetchall()]
    finally:
        conn.close()

    assert [(r["id"], r["created_at"]) for r in rows] == stored
    assert [r["id"] for r in rows] == sorted(r["id"] for r in rows)
    assert all(r["created_at"] for r in rows)


def test_load_chat_messages_transcript_fields_and_order_are_unchanged(world):
    """Durable transcript integrity: the extra keys are additive and the order
    stays identical to the reconstruction reader that is deliberately kept in
    parity with it (core/context_reconstruction.load_durable_rows)."""
    from core.context_reconstruction import load_durable_rows

    memory.save_chat_message(world.chat, "user", "first", metadata={"source": "OWNER_DIRECT"})
    memory.save_chat_message(world.chat, "assistant", "second")
    memory.save_chat_message(world.chat, "user", "third")

    rows = memory.load_chat_messages(world.chat)
    durable = load_durable_rows(world.chat)

    assert [r["id"] for r in rows] == [d["id"] for d in durable]
    assert [(r["role"], r["content"]) for r in rows] == [
        ("user", "first"), ("assistant", "second"), ("user", "third")]
    assert rows[0]["metadata"] == {"source": "OWNER_DIRECT"}
    assert rows[1]["metadata"] is None


# --------------------------------------------------------------------------
# 2. The reported failure: two completed sweeps through real storage
# --------------------------------------------------------------------------

def test_second_sweep_processes_messages_saved_after_the_first_completed_sweep(world):
    world.say("first", 4)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "first-0" in world.last_prompt() and "first-3" in world.last_prompt()

    world.say("second", 3)
    assert world.sweep() == dreaming.DREAM_COMPLETED

    prompt = world.last_prompt()
    assert all(f"second-{i}" in prompt for i in range(3))
    assert len(world.summarizer.prompts) == 2
    assert len(world.drawers()) == 2


def test_second_sweep_does_not_reprocess_the_first_sweeps_material(world):
    world.say("first", 4)
    world.sweep()
    world.say("second", 2)
    world.sweep()

    assert not any(f"first-{i}" in world.last_prompt() for i in range(4))


def test_sweep_with_nothing_new_is_ineligible_and_calls_no_provider(world):
    world.say("only", 3)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    calls = len(world.summarizer.prompts)

    assert world.sweep() == dreaming.DREAM_INELIGIBLE
    assert len(world.summarizer.prompts) == calls
    assert len(world.drawers()) == 1


def test_three_consecutive_windows_each_see_only_their_own_messages(world):
    for tag in ("w1", "w2", "w3"):
        world.say(tag, 2)
        assert world.sweep() == dreaming.DREAM_COMPLETED
    prompts = world.summarizer.prompts
    assert "w1-0" in prompts[0] and "w2-0" not in prompts[0]
    assert "w2-0" in prompts[1] and "w1-0" not in prompts[1] and "w3-0" not in prompts[1]
    assert "w3-0" in prompts[2] and "w2-0" not in prompts[2]


def test_progress_is_tracked_per_chat(world):
    other = memory.create_chat("another chat")
    memory.save_chat_message(other, "user", "other-0 something else entirely")
    world.say("mine", 2)
    assert world.sweep() == dreaming.DREAM_COMPLETED

    assert dreaming.on_session_idle(other) == dreaming.DREAM_COMPLETED
    assert "other-0" in world.last_prompt() and "mine-0" not in world.last_prompt()


# --------------------------------------------------------------------------
# 3. Messages that arrive while a sweep is in flight
# --------------------------------------------------------------------------

def test_messages_arriving_during_blocked_summarization_stay_eligible(world):
    world.say("before", 3)

    def arrive_mid_flight(_prompt):
        memory.save_chat_message(world.chat, "user", "midflight-0 arrived while summarizing")
        memory.save_chat_message(world.chat, "assistant", "midflight-1 arrived while summarizing")

    world.summarizer.on_call = arrive_mid_flight
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "midflight-0" not in world.last_prompt()          # not in this sweep's snapshot

    world.summarizer.on_call = None
    assert world.sweep() == dreaming.DREAM_COMPLETED         # but not lost
    assert "midflight-0" in world.last_prompt() and "midflight-1" in world.last_prompt()
    assert "before-0" not in world.last_prompt()


def test_messages_arriving_during_profile_curation_stay_eligible(world, monkeypatch):
    monkeypatch.setattr(config, "HUMAN_PROFILE_CURATION_ENABLED", True)

    def curate(raw_text, bio, existing):
        memory.save_chat_message(world.chat, "user", "curateflight-0 arrived during curation")
        return "NOTES: fine"

    monkeypatch.setattr(dreaming, "curate_human_profile", curate)
    world.say("before", 2)
    assert world.sweep() == dreaming.DREAM_COMPLETED

    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "curateflight-0" in world.last_prompt()
    assert "before-0" not in world.last_prompt()


# --------------------------------------------------------------------------
# 4. Failed work never advances the boundary
# --------------------------------------------------------------------------

def test_failed_summarization_does_not_advance_and_retry_covers_the_same_messages(world):
    world.say("keep", 3)
    world.summarizer.result = None
    assert world.sweep() == dreaming.DREAM_FAILED
    assert world.boundary() is None and world.drawers() == []

    world.summarizer.result = "- recovered summary"
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "keep-0" in world.last_prompt() and "keep-2" in world.last_prompt()
    assert len(world.drawers()) == 1


def test_failed_palace_write_does_not_advance_and_retry_covers_the_same_messages(world, monkeypatch):
    world.say("keep", 3)
    real_store = dreaming.palace_store

    def broken(**kwargs):
        raise RuntimeError("synthetic palace failure")

    monkeypatch.setattr(dreaming, "palace_store", broken)
    assert world.sweep() == dreaming.DREAM_FAILED
    assert world.boundary() is None and world.drawers() == []

    monkeypatch.setattr(dreaming, "palace_store", real_store)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "keep-0" in world.last_prompt()
    assert len(world.drawers()) == 1


# --------------------------------------------------------------------------
# 5. Emergency stop / execution epoch protections
# --------------------------------------------------------------------------

def test_stale_epoch_admits_nothing_and_leaves_progress_untouched(world):
    world.say("keep", 3)
    stale = emergency_stop.current_epoch()
    emergency_stop.latch(source="test", reason="dream-sweep-watermark")
    emergency_stop.rearm_local()

    assert world.sweep(epoch=stale) == dreaming.DREAM_CANCELLED
    assert world.summarizer.prompts == [] and world.drawers() == []
    assert world.boundary() is None


def test_latch_while_summarizer_is_blocked_writes_nothing_and_does_not_advance(world):
    world.say("keep", 3)
    epoch = emergency_stop.current_epoch()
    world.summarizer.on_call = lambda _p: emergency_stop.latch(
        source="test", reason="latch during summarization")

    assert world.sweep(epoch=epoch) == dreaming.DREAM_CANCELLED
    assert world.drawers() == []                      # prohibited write not admitted
    assert world.boundary() is None                   # progress not advanced

    emergency_stop.rearm_local()
    world.summarizer.on_call = None
    assert world.sweep(epoch=emergency_stop.current_epoch()) == dreaming.DREAM_COMPLETED
    assert "keep-0" in world.last_prompt()            # the cancelled window was not skipped
    assert len(world.drawers()) == 1


def test_latch_during_profile_curation_is_cancelled_and_never_stores_the_summary_twice(world, monkeypatch):
    """The nightstand write already succeeded when the latch lands during My
    Human curation.  The stale curation output must not be saved, the outcome must
    be a real lifecycle outcome (not None), and the summary that is already
    durable must not be stored a second time on the next sweep."""
    monkeypatch.setattr(config, "HUMAN_PROFILE_CURATION_ENABLED", True)

    def curate(raw_text, bio, existing):
        emergency_stop.latch(source="test", reason="latch during curation")
        return "NOTES: stale output that must be discarded"

    monkeypatch.setattr(dreaming, "curate_human_profile", curate)
    world.say("keep", 3)
    epoch = emergency_stop.current_epoch()

    outcome = world.sweep(epoch=epoch)

    assert outcome == dreaming.DREAM_CANCELLED
    assert persistence.load().get("human_profile_curated") in (None, "")   # not admitted
    assert len(world.drawers()) == 1                                       # already durable

    emergency_stop.rearm_local()
    monkeypatch.setattr(dreaming, "curate_human_profile", lambda *a: None)
    again = world.sweep(epoch=emergency_stop.current_epoch())
    assert again == dreaming.DREAM_INELIGIBLE        # same messages are not swept again
    assert len(world.drawers()) == 1


# --------------------------------------------------------------------------
# 6. Existing minimum-token eligibility is intact
# --------------------------------------------------------------------------

def test_below_minimum_tokens_is_ineligible_and_material_accumulates(world, monkeypatch):
    monkeypatch.setattr(config, "DREAM_MIN_TOKENS", 60)
    memory.save_chat_message(world.chat, "user", "tiny-0 short")
    assert world.sweep() == dreaming.DREAM_INELIGIBLE
    assert world.summarizer.prompts == [] and world.boundary() is None

    world.say("grow", 6)                              # now enough in total
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "tiny-0" in world.last_prompt() and "grow-5" in world.last_prompt()


def test_ineligible_probe_after_a_completed_sweep_keeps_accumulating(world, monkeypatch):
    world.say("done", 3)
    assert world.sweep() == dreaming.DREAM_COMPLETED

    monkeypatch.setattr(config, "DREAM_MIN_TOKENS", 60)
    memory.save_chat_message(world.chat, "user", "later-0 short")
    assert world.sweep() == dreaming.DREAM_INELIGIBLE
    world.say("later", 6)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "later-0" in world.last_prompt() and "done-0" not in world.last_prompt()


# --------------------------------------------------------------------------
# 7. Timestamp ties, clock changes and other boundary conditions
# --------------------------------------------------------------------------

def test_messages_with_identical_timestamps_are_neither_hidden_nor_repeated(world, monkeypatch):
    moment = [datetime(2026, 12, 14, 9, 0, 0, 123456)]
    _frozen_clock(monkeypatch, moment)

    world.say("tie-a", 2)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    world.say("tie-b", 2)                              # same created_at as tie-a
    assert world.sweep() == dreaming.DREAM_COMPLETED

    rows = memory.load_chat_messages(world.chat)
    assert len({r["created_at"] for r in rows}) == 1   # genuinely identical
    assert "tie-b-0" in world.last_prompt() and "tie-b-1" in world.last_prompt()
    assert "tie-a-0" not in world.last_prompt()


def test_clock_moving_backwards_does_not_hide_newer_messages(world, monkeypatch):
    moment = [datetime(2026, 12, 14, 9, 0, 0)]
    _frozen_clock(monkeypatch, moment)

    world.say("early", 2)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    moment[0] = datetime(2026, 12, 14, 8, 0, 0)        # clock correction / DST fall-back
    world.say("later-in-id-earlier-in-time", 2)

    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "later-in-id-earlier-in-time-0" in world.last_prompt()
    assert "early-0" not in world.last_prompt()


def test_sweep_window_follows_persistence_order_when_the_clock_moved_backwards(world, monkeypatch):
    """Rows saved after a clock correction sort BEFORE older rows by created_at.
    The newest window must still be the newest persisted rows."""
    moment = [datetime(2026, 12, 14, 9, 0, 0)]
    _frozen_clock(monkeypatch, moment)
    world.say("old", 40)
    moment[0] = datetime(2026, 12, 14, 8, 0, 0)
    world.say("new", 5)

    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert all(f"new-{i}" in world.last_prompt() for i in range(5))


def test_rows_without_a_persisted_id_are_never_silently_skipped(world, monkeypatch):
    """Defensive contract for any loader double that predates ids: without an
    identity the sweep cannot prove a row was processed, so it must fail toward
    re-reading, never toward silently dropping."""
    rows = [{"role": "user", "content": "legacy-0 " + "x" * 40, "metadata": None}]
    monkeypatch.setattr(dreaming, "load_chat_messages", lambda cid: list(rows))

    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert len(world.summarizer.prompts) == 2
    assert world.boundary() is None


def test_a_row_without_an_id_stays_eligible_even_when_a_boundary_exists(world, monkeypatch):
    """The boundary filter must only drop rows it can prove were swept."""
    dreaming._last_dream_sweep[world.chat] = 10
    rows = [
        {"id": 9, "role": "user", "content": "swept-0 " + "x" * 40, "metadata": None},
        {"id": 11, "role": "user", "content": "fresh-0 " + "x" * 40, "metadata": None},
        {"role": "user", "content": "noid-0 " + "x" * 40, "metadata": None},
    ]
    monkeypatch.setattr(dreaming, "load_chat_messages", lambda cid: list(rows))

    assert world.sweep() == dreaming.DREAM_COMPLETED
    prompt = world.last_prompt()
    assert "fresh-0" in prompt and "noid-0" in prompt and "swept-0" not in prompt
    assert world.boundary() == 11


def test_boundary_records_the_highest_message_id_of_the_load_snapshot(world):
    world.say("snap", 3)
    top = max(r["id"] for r in memory.load_chat_messages(world.chat))
    world.sweep()
    assert world.boundary() == top


# --------------------------------------------------------------------------
# 8. Documented limits: restart and an eligible batch larger than the window
# --------------------------------------------------------------------------

def test_restart_forgets_the_boundary_and_resweeps_one_bounded_recent_window(world):
    """DOCUMENTED BEHAVIOR.  The boundary is process memory (as before this
    repair).  After a restart the first sweep re-reads the newest window of the
    chat, so material swept before the restart can be summarized once more.  It
    never reads more than one window, and progress resumes normally afterwards."""
    world.say("pre-restart", 3)
    assert world.sweep() == dreaming.DREAM_COMPLETED

    dreaming._last_dream_sweep.clear()                  # process restart
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "pre-restart-0" in world.last_prompt()       # the documented re-sweep

    world.say("post-restart", 2)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "post-restart-0" in world.last_prompt()
    assert "pre-restart-0" not in world.last_prompt()   # progress is back to normal


def test_batch_larger_than_the_window_summarizes_the_newest_window_only(world):
    world.say("burst", 45)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    prompt = world.last_prompt()
    assert all(f"burst-{i} " in prompt for i in range(5, 45))        # newest 40
    assert not any(f"burst-{i} " in prompt for i in range(5))        # oldest 5 outside window


def test_rows_outside_the_window_are_reported_not_silently_dropped(world, capsys):
    world.say("burst", 45)
    world.sweep()
    out = capsys.readouterr().out
    assert "5 eligible message(s)" in out
    assert "outside the 40-message sweep window" in out


def test_rows_outside_the_window_are_not_resurrected_by_the_next_sweep(world):
    world.say("burst", 45)
    world.sweep()
    world.say("after", 2)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert "after-0" in world.last_prompt() and "burst-0 " not in world.last_prompt()
    assert "burst-44" not in world.last_prompt()


# --------------------------------------------------------------------------
# 9. My Human curation keeps its authenticated-owner filter across sweeps
# --------------------------------------------------------------------------

def test_non_owner_content_never_reaches_my_human_across_two_sweeps(world, monkeypatch):
    monkeypatch.setattr(config, "HUMAN_PROFILE_CURATION_ENABLED", True)
    seen = []

    def curate(raw_text, bio, existing):
        seen.append(raw_text)
        return "NOTES: ok"

    monkeypatch.setattr(dreaming, "curate_human_profile", curate)

    memory.save_chat_message(world.chat, "user", "owner-one genuine owner fact",
                             metadata={"source": "OWNER_DIRECT"})
    memory.save_chat_message(world.chat, "user", "poison-one inbound channel text",
                             metadata={"source": "EXTERNAL_CHANNEL_INBOUND"})
    memory.save_chat_message(world.chat, "assistant", "assistant-one paraphrase")
    assert world.sweep() == dreaming.DREAM_COMPLETED

    memory.save_chat_message(world.chat, "user", "owner-two legacy unstamped owner row")
    memory.save_chat_message(world.chat, "user", "poison-two dropped file contents",
                             metadata={"content_format": "parts_v1"})
    memory.save_chat_message(world.chat, "user", "poison-three wire peer text",
                             metadata={"source": "WIRE_PEER"})
    assert world.sweep() == dreaming.DREAM_COMPLETED

    assert "owner-one" in seen[0] and "owner-two" not in seen[0]
    assert "owner-two" in seen[1] and "owner-one" not in seen[1]
    for text in seen:
        assert "poison" not in text and "assistant-one" not in text
    assert persistence.load()["human_profile_curated"] == "NOTES: ok"


# --------------------------------------------------------------------------
# 10. Review A-B1: the newest rows must reach the summarizer, nothing may be
#     cut mid-row, and every row the boundary passes unsummarized is counted
# --------------------------------------------------------------------------

def _raw_text(prompt):
    """The conversation text a Dream prompt carried (everything after the header)."""
    return prompt[len(dreaming.DREAM_PROMPT) + 2:]


def _present(raw, tag, count):
    return [i for i in range(count) if f"{tag}-{i} " in raw]


def test_the_newest_long_rows_reach_the_summarizer_and_none_is_cut_mid_row(world):
    world.say_long("longrow", 12)                      # 12 rows of ~900 characters
    assert world.sweep() == dreaming.DREAM_COMPLETED

    raw = _raw_text(world.last_prompt())
    present = _present(raw, "longrow", 12)
    assert len(raw) <= 6000
    assert present and present[-1] == 11               # the NEWEST row is in the prompt
    assert present == list(range(present[0], 12))      # one contiguous newest block
    assert 0 not in present                            # the oldest rows are what gave way
    assert all(f"END-longrow-{i}" in raw for i in present)   # every selected row is whole


def test_the_log_counts_every_row_the_boundary_passed_without_summarizing(world, capsys):
    world.say_long("longrow", 12)
    world.sweep()
    raw = _raw_text(world.last_prompt())
    left_out = 12 - len(_present(raw, "longrow", 12))
    assert left_out > 0
    out = capsys.readouterr().out
    assert f"{left_out} eligible message(s) were not summarized" in out
    assert f"(0 outside the 40-message sweep window, {left_out} over the 6000-character input budget)" in out


def test_rows_left_out_by_the_budget_are_not_resurrected_by_the_next_sweep(world):
    world.say_long("longrow", 12)
    world.sweep()
    world.say_long("after", 2)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    raw = _raw_text(world.last_prompt())
    assert "END-after-0" in raw and "END-after-1" in raw
    assert not _present(raw, "longrow", 12)


def test_a_single_row_longer_than_the_budget_is_cut_explicitly_keeping_its_start_and_counted(world, capsys):
    memory.save_chat_message(world.chat, "user", "BIGROW-start " + "y" * 9000 + " BIGROW-end")
    assert world.sweep() == dreaming.DREAM_COMPLETED
    raw = _raw_text(world.last_prompt())
    assert len(raw) <= 6000
    assert raw.startswith("user: BIGROW-start ")
    assert "BIGROW-end" not in raw and "truncated" in raw          # explicit, not silent
    assert "1 message(s) cut to fit the 6000-character input budget" in capsys.readouterr().out


def test_a_row_that_does_not_fit_ends_the_window_without_leaving_a_gap(world, capsys):
    world.say("old", 3)
    memory.save_chat_message(world.chat, "user", "HUGEROW-0 " + "z" * 7000)
    world.say("new", 3)
    assert world.sweep() == dreaming.DREAM_COMPLETED
    raw = _raw_text(world.last_prompt())
    assert all(f"new-{i} " in raw for i in range(3))
    assert "HUGEROW" not in raw and not _present(raw, "old", 3)   # nothing older than the gap
    assert "4 eligible message(s) were not summarized" in capsys.readouterr().out


def test_the_window_and_the_budget_together_are_both_counted(world, capsys):
    world.say_long("longrow", 45, chars=300)           # 45 rows: 40-row window AND the budget bind
    world.sweep()
    raw = _raw_text(world.last_prompt())
    included = len(_present(raw, "longrow", 45))
    out = capsys.readouterr().out
    assert len(raw) <= 6000 and included < 40
    assert f"{45 - included} eligible message(s) were not summarized" in out
    assert f"(5 outside the 40-message sweep window, {40 - included} over the 6000-character input budget)" in out


def test_my_human_curation_sees_the_newest_owner_rows_within_the_same_budget(world, monkeypatch, capsys):
    monkeypatch.setattr(config, "HUMAN_PROFILE_CURATION_ENABLED", True)
    world.say_long("owner", 12)                        # unstamped user rows count as owner rows
    assert world.sweep() == dreaming.DREAM_COMPLETED

    curation = world.summarizer.prompts[1]             # the real curate_human_profile prompt
    raw = curation.split("RECENT CONVERSATION:\n", 1)[1].split("\n\nWrite updated notes", 1)[0]
    present = _present(raw, "owner", 12)
    assert len(raw) <= 6000
    assert present and present[-1] == 11 and 0 not in present
    assert all(f"END-owner-{i}" in raw for i in present)
    assert "owner message(s) did not fit the 6000-character budget for My Human curation" in capsys.readouterr().out


def test_curation_budget_does_not_admit_non_owner_rows(world, monkeypatch):
    monkeypatch.setattr(config, "HUMAN_PROFILE_CURATION_ENABLED", True)
    world.say_long("owner", 3)
    world.say_long("poison", 3, source="EXTERNAL_CHANNEL_INBOUND")
    world.sweep()
    raw = world.summarizer.prompts[1].split("RECENT CONVERSATION:\n", 1)[1]
    assert "owner-0 " in raw and "poison" not in raw


def test_the_sweep_budget_is_the_same_cut_the_provider_call_applies(world):
    assert dreaming.DREAM_INPUT_BUDGET_CHARS == 6000
    dreaming.run_summarization_call("q" * 7000)        # other callers (compaction) are unchanged
    assert _raw_text(world.last_prompt()) == "q" * 6000


# --------------------------------------------------------------------------
# 11. Review A-N1: the boundary only moves forward, even if sweeps overlap
# --------------------------------------------------------------------------

def test_overlapping_sweeps_never_move_the_boundary_backwards(world):
    world.say("first", 3)

    def finish_a_whole_second_sweep_first(_prompt):
        world.summarizer.on_call = None
        world.say("overlap", 3)
        assert world.sweep() == dreaming.DREAM_COMPLETED     # completes inside the first sweep

    world.summarizer.on_call = finish_a_whole_second_sweep_first
    assert world.sweep() == dreaming.DREAM_COMPLETED         # the older snapshot finishes last

    top = max(r["id"] for r in memory.load_chat_messages(world.chat))
    assert world.boundary() == top
    assert world.sweep() == dreaming.DREAM_INELIGIBLE        # nothing is swept a third time


# --------------------------------------------------------------------------
# 12. Review A2-B1: eligibility asks "is there enough NEW conversation?", so it
#     measures the whole window -- never the (smaller) text fitted for the model
# --------------------------------------------------------------------------

def _shipped_threshold(world, monkeypatch):
    """Run at the threshold users actually have (config.py: dream_min_tokens = 900,
    about 3,600 characters), not the 1 the rest of this file lowers it to."""
    assert world.shipped_min_tokens == 900
    monkeypatch.setattr(config, "DREAM_MIN_TOKENS", world.shipped_min_tokens)


def test_a_substantial_idle_chat_is_eligible_at_the_shipped_threshold_when_two_long_replies_fill_the_budget(
        world, monkeypatch, capsys):
    """The end of an ordinary session: user 100, assistant 3500, user 100, assistant 3000
    characters (about 1,680 tokens of new material).  The two newest rows are all that
    fits the 6000-character budget (about 780 tokens), which is under the gate -- the
    sweep must still run, because the gate measures the window, not the fitted text."""
    _shipped_threshold(world, monkeypatch)
    memory.save_chat_message(world.chat, "user", "q" * 100)
    memory.save_chat_message(world.chat, "assistant", "a" * 3500)
    memory.save_chat_message(world.chat, "user", "r" * 100)
    memory.save_chat_message(world.chat, "assistant", "b" * 3000)

    assert world.sweep() == dreaming.DREAM_COMPLETED
    assert len(world.summarizer.prompts) == 1
    raw = _raw_text(world.last_prompt())
    assert len(raw) <= 6000
    assert "b" * 3000 in raw and "r" * 100 in raw          # the newest rows are what is summarized
    assert "a" * 3500 not in raw and "q" * 100 not in raw  # the older ones gave way, and are counted
    assert "2 eligible message(s) were not summarized" in capsys.readouterr().out
    assert world.sweep() == dreaming.DREAM_INELIGIBLE      # and nothing is swept twice


def test_such_a_chat_is_not_held_back_again_on_every_idle_tick(world, monkeypatch):
    _shipped_threshold(world, monkeypatch)
    memory.save_chat_message(world.chat, "assistant", "a" * 3500)
    memory.save_chat_message(world.chat, "user", "r" * 100)
    memory.save_chat_message(world.chat, "assistant", "b" * 3000)
    outcomes = [world.sweep() for _ in range(2)]
    assert outcomes == [dreaming.DREAM_COMPLETED, dreaming.DREAM_INELIGIBLE]


def test_genuinely_small_material_stays_ineligible_at_the_shipped_threshold(world, monkeypatch):
    _shipped_threshold(world, monkeypatch)
    for i in range(3):
        memory.save_chat_message(world.chat, "user", f"short-{i} " + "x" * 90)
    assert world.sweep() == dreaming.DREAM_INELIGIBLE      # about 90 tokens in total
    assert world.summarizer.prompts == [] and world.boundary() is None
