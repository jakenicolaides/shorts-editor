"""The human-editor loop: a free-text note from the reviewer becomes a change to
the cut parameters or explicit cut/keep ranges. Claude sees the transcript
timeline, the current parameters, the current keep list, and the note, and
returns a strictly-typed decision. It can only move the knobs below, so a note
can never do anything outside the cut list."""
import math
from typing import List, Literal
from pydantic import BaseModel, Field
import anthropic

from . import cutlist

MODEL = "claude-opus-5"


class Range(BaseModel):
    start: float = Field(description="source seconds")
    end: float = Field(description="source seconds")


class Change(BaseModel):
    name: Literal["max_gap", "opening_gap", "air", "start_air", "end_air", "post_solve_window", "protect_before",
                  "min_duration", "remove_fillers", "speed", "start_override", "end_override", "solve_override"]
    value: float = Field(description="New value. remove_fillers: 1 or 0. start/end/solve_override: source seconds.")


class EditDecision(BaseModel):
    reply: str = Field(description="One or two plain sentences back to the reviewer saying what you changed and why, or why you could not.")
    changes: List[Change] = Field(default_factory=list, description="Parameter changes; leave a knob out to keep it")
    add_keep_ranges: List[Range] = Field(default_factory=list, description="Source ranges that must never be cut")
    add_extra_cuts: List[Range] = Field(default_factory=list, description="Source ranges that must be removed; leave ~0.5s of air yourself")
    clear_overrides: bool = Field(default=False, description="True to drop every previous keep range, extra cut and start/end/solve override first")


SYSTEM = """You are the editor for short vertical puzzle-game videos (TikTok style). A reviewer watches the automatic cut and sends you a note, the way they would talk to a human editor. You turn the note into a change to the cut.

You can only change the parameters and ranges in the output schema. All times are SOURCE seconds (the raw recording), never output seconds. The timeline you are given is the transcript of the raw recording with gaps marked, and the current keep list says which source ranges survive.

How the automatic cut works, so you know which knob does what:
- The video starts on the first real word (start_air is near zero and the onset is snapped to the audio).
- Any stretch longer than max_gap seconds with no real word (silence, or only fillers like um/err) is removed, leaving `air` seconds either side. Stretches shorter than max_gap are kept whole.
- opening_gap, when it is not null, is a shorter max_gap for silences that begin in the first 30 seconds of the video (it is set on the team's own videos). To let a pause in the opening back in, raise it or use a keep range.
- The video ends right after the last word said within post_solve_window seconds of the solve chime, plus end_air. The protect_before seconds before the solve are never cut, so the solve keeps its natural pacing.
- A video with no solve (Spelling Garden is practice, not a puzzle, so it never has one; otherwise the chime was not found) ends right after the last word said, plus end_air; post_solve_window and protect_before do nothing there.
- speed is a uniform playback speed-up applied to the whole video.
- The final length (source seconds kept / speed) must stay between min_duration and max_duration. max_duration is just under 3:00, the longest reel Instagram takes: a video over it cannot be approved. On the first cut and on a speed change the system fits the length: under min_duration it loosens max_gap, then keeps fillers; over max_duration it lowers max_gap to 3 then 2, then raises speed as far as 1.5x. Your change is not refitted: the final length is exactly what your change gives.
- Overrides win over the rules: start_override/end_override/solve_override pin those moments; keep ranges are never cut; extra cuts are always removed.
- A false start (a sentence begun, abandoned, and begun again) is normally dropped automatically when the restart repeats the first three words. One that was missed is fixed with an extra cut over the abandoned attempt, or a start_override if it is at the very top.

Guidance:
- Prefer the smallest change that does what the note asks. Adjust a knob for a general complaint ("too choppy", "too many cuts", "it drags"); use ranges for a specific moment ("cut the bit where I mess up the second word", "keep the pause before the last guess").
- When the note names a moment, find it in the timeline and quote the words in your reply so the reviewer can check you found the right place.
- If a note is ambiguous, make the most likely change and say what you assumed.
- If the note asks for something you cannot do with these knobs, say so in the reply and change nothing.
- max_duration null means this video does not go to Instagram (Spelling Garden): there is no ceiling, only min_duration.
- Never leave the final length over max_duration. If what the reviewer asks for would push it over, do it and win the time back elsewhere (a smaller max_gap, or a little more speed, up to 1.5x), and say so.
- When asked to get it under 3 minutes, cut the least essential talk with extra cuts (a tangent, an explanation given twice, a guess talked through at length) rather than speeding past 1.5x. Keep clear of the protect_before seconds before the solve, and quote what you cut."""


def _timeline(words, gap_mark=1.5):
    """Compact transcript: phrases with start-end times, gaps over gap_mark marked."""
    lines = []
    cur = []
    cur_s = None
    last_e = None
    for w in words:
        if last_e is not None and w["s"] - last_e > gap_mark:
            if cur:
                lines.append(f"{cur_s:7.1f}-{last_e:6.1f}  {' '.join(cur)}")
            lines.append(f"        [gap {w['s'] - last_e:.1f}s]")
            cur, cur_s = [], None
        if cur_s is None:
            cur_s = w["s"]
        cur.append(w["w"])
        last_e = w["e"]
    if cur:
        lines.append(f"{cur_s:7.1f}-{last_e:6.1f}  {' '.join(cur)}")
    return "\n".join(lines)


def _ensure_key():
    """The key in this editor's .env wins; else the shared one the posting app hands
    to any editor token (set once under its Settings, so a new Mac pastes nothing but
    the two POSTER_ lines); else, on Jake's Mac only, the estate's other env files."""
    import os
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    from pathlib import Path

    def from_file(f):
        if f.exists():
            for line in f.read_text().splitlines():
                if line.startswith("ANTHROPIC_API_KEY=") and line.split("=", 1)[1].strip():
                    return line.split("=", 1)[1].strip()
    key = from_file(Path(__file__).resolve().parent.parent / ".env")
    if not key:
        from . import poster
        if poster.enabled():
            try:
                key = poster.ping().get("anthropic_key") or None
            except Exception:
                key = None
    for f in (Path.home() / "Documents/unseen_server/srv/www/sites/twixt.games/.env.local",
              Path.home() / "Documents/unseen_server/srv/www/sites/prospector.unseenforms.com/.env.server"):
        if key:
            break
        key = from_file(f)
    if key:
        os.environ["ANTHROPIC_API_KEY"] = key


def decide(note: str, words: list, params: dict, cut: dict, history: list, duration: float) -> EditDecision:
    _ensure_key()
    client = anthropic.Anthropic()
    keep_txt = "\n".join(f"  {s:.1f}-{e:.1f}" for s, e in cut["keep"])
    hist_txt = "\n".join(f"- reviewer: {h['note']}\n  editor: {h['reply']}" for h in history) or "(none)"
    limits = cutlist.Params.from_dict(params)
    user = f"""Raw recording length: {duration:.1f}s. Solve moment detected at: {cut.get('solve_at')}.
Current final length: {cut['final_duration']:.1f}s ({cut['source_kept']:.1f}s of source kept, at speed {params.get('speed')}). {f"It must end up between {limits.min_duration:.0f}s and {limits.max_duration:.0f}s." if limits.max_duration is not None else f"It must be at least {limits.min_duration:.0f}s; there is no upper limit (it does not go to Instagram)."}

Current parameters (start_override/end_override/solve_override are null unless pinned):
{params}

Current keep list (source seconds):
{keep_txt}

Previous notes this session:
{hist_txt}

Transcript timeline (source seconds):
{_timeline(words)}

Reviewer's note:
{note}"""
    resp = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        system=SYSTEM,
        messages=[{"role": "user", "content": user}],
        output_format=EditDecision,
    )
    if resp.stop_reason == "refusal":
        return EditDecision(reply="The editor declined this note.")
    return resp.parsed_output


# What a note may set each knob to. A presenter writes the note and the model only relays it,
# so its numbers are as untrusted as the note: "set the speed to -1" once sent the render into
# an endless loop (render._atempo_chain) until Lambda's 15 minutes ran out. Anything outside a
# bound is pulled to it; anything that is not a finite number is ignored.
BOUNDS = {
    "max_gap": (0.3, 30.0), "opening_gap": (0.3, 30.0), "air": (0.0, 3.0), "start_air": (0.0, 5.0), "end_air": (0.0, 5.0),
    "post_solve_window": (0.0, 60.0), "protect_before": (0.0, 120.0), "min_duration": (0.0, 178.0),
    "speed": (0.5, 2.0),
    "start_override": (0.0, 7200.0), "end_override": (0.0, 7200.0), "solve_override": (0.0, 7200.0),
}
MAX_RANGES = 50


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)


def _ranges(old, new) -> list:
    out = [r for r in list(old or []) if len(r) == 2 and _finite(r[0]) and _finite(r[1])]
    out += [[max(0.0, r.start), min(7200.0, r.end)] for r in new if _finite(r.start) and _finite(r.end)]
    return [r for r in out if r[0] < r[1]][:MAX_RANGES]


def apply(decision: EditDecision, params: dict) -> dict:
    p = dict(params)
    if decision.clear_overrides:
        p["keep_ranges"], p["extra_cuts"] = [], []
        p["start_override"] = p["end_override"] = p["solve_override"] = None
    for c in decision.changes:
        if c.name == "remove_fillers":
            p[c.name] = bool(c.value)
        elif _finite(c.value):
            lo, hi = BOUNDS[c.name]
            p[c.name] = min(hi, max(lo, float(c.value)))
    p["keep_ranges"] = _ranges(p.get("keep_ranges"), decision.add_keep_ranges)
    p["extra_cuts"] = _ranges(p.get("extra_cuts"), decision.add_extra_cuts)
    return p
