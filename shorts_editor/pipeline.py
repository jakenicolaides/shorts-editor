"""Job orchestration. One directory per job under work/<id>/ holding:
  input.<ext>      the raw clip (copied in), or the two tracks below joined into one
  track_game.<ext> track_cam.<ext>   a recorder's take: the game and the webcam, recorded apart (compose.py)
  audio.wav        mono 16k
  transcript.json  whisper words
  params.json      current cut parameters
  cut.json         current keep list + durations + flags
  out.mp4          current render
  sidecar.json     everything the review page shows
  status.json      stage / progress / log for the UI
  history.json     reviewer notes and editor replies
  title.json       what was read off the frame and the scheduled puzzle it matched
"""
import json
import os
import shutil
import time
import traceback
from datetime import datetime
from pathlib import Path

from . import transcribe, cutlist, solvetone, render
from .cancel import Cancelled, Token

ROOT = Path(__file__).resolve().parent.parent
WORK = Path(os.environ.get("SHORTS_WORK") or ROOT / "work")  # override: a test instance beside the real one

_tokens = {}  # job id -> the Token of the action running on it


def _read(p, default=None):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def _write(p, data):
    Path(p).write_text(json.dumps(data, indent=1))


class Job:
    def __init__(self, job_id: str):
        self.id = job_id
        self.dir = WORK / job_id

    def exists(self):
        return (self.dir / "meta.json").is_file()

    # ---- cancel / delete ------------------------------------------------------
    @property
    def token(self) -> Token:
        return _tokens.setdefault(self.id, Token())

    def begin(self):
        """A fresh token for a new background action (the last one may be spent)."""
        _tokens[self.id] = Token()

    def cancel(self):
        self.token.cancel()

    def _cancelled(self):
        (self.dir / "out.tmp.mp4").unlink(missing_ok=True)
        has_video = (self.dir / "out.mp4").exists()
        self.set(stage="review" if has_video else "cancelled", progress=100 if has_video else 0,
                 msg="cancelled" + (": showing the last render" if has_video else ""))

    def delete(self):
        """Remove the job's working directory. A copy saved to Dropbox is not touched."""
        shutil.rmtree(self.dir)
        _tokens.pop(self.id, None)

    # ---- status -------------------------------------------------------------
    def status(self):
        return _read(self.dir / "status.json", {"stage": "new", "progress": 0, "log": []})

    def set(self, stage=None, progress=None, msg=None, error=None, **extra):
        st = self.status()
        if stage is not None:
            st["stage"] = stage
            if stage != "failed":
                st.pop("error", None)
        if progress is not None:
            st["progress"] = progress
        if msg:
            st.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {msg}")
        if error is not None:
            st["error"] = error
        st.update(extra)
        st["updated"] = time.time()
        _write(self.dir / "status.json", st)
        # a player's phone shows the edit's progress (progress.py); the steps after the redraw
        from . import progress
        s, p = st.get("stage"), st.get("progress") or 0
        if s == "cut":
            progress.report("cut", 0.66)
        elif s == "loudness":
            progress.report("sound", 0.70)
        elif s == "render":
            progress.report("render", 0.70 + 0.18 * max(0.0, min(1.0, (p - 55) / 40)))

    @property
    def input(self):
        for p in self.dir.glob("input.*"):
            return p
        return None

    @property
    def meta(self):
        return _read(self.dir / "meta.json", {})

    def _write_meta(self, meta):
        _write(self.dir / "meta.json", meta)

    # ---- steps --------------------------------------------------------------
    @classmethod
    def create(cls, src: Path, speed: float, game: str, name: str = None, title: str = None) -> "Job":
        # Ids are timestamps to the second, so several clips dropped together (their
        # uploads finish within a second of each other) must not share one: on 2026-09-24
        # four did, and one job ran four times over a mix of two clips' files.
        base = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        job_id, n = base, 2
        while (WORK / job_id).exists():
            job_id, n = f"{base}-{n}", n + 1
        job = cls(job_id)
        job.dir.mkdir(parents=True, exist_ok=False)
        dst = job.dir / ("input" + src.suffix.lower())
        shutil.copy2(src, dst)
        _write(job.dir / "meta.json", {
            "name": name or src.name, "title": (title or "").strip(), "game": game, "speed": speed, "created": time.time(),
        })
        p = cutlist.Params(speed=speed)
        _write(job.dir / "params.json", p.to_dict())
        _write(job.dir / "history.json", [])
        job.set(stage="queued", progress=0, msg=f"queued {src.name} (speed {speed}, game {game})")
        return job

    @classmethod
    def create_from_tracks(cls, game_src: Path, cam_src: Path, game: str, puzzle: dict = None,
                           offset_ms: float = 0.0, title: str = None, solve_at: float = None, house: bool = False) -> "Job":
        """A take from the recorder: the game and the webcam as two files (compose.py
        joins them when the job runs). The recorder opened a particular puzzle, so the
        game is known and is not guessed from the sound. `puzzle` is {date, track}.
        `house`: one of the team's own, whose opening is cut closer (cutlist.HOUSE_OPENING_GAP).
        A title is only passed by something that knows the puzzle's words; with none,
        the name is read off the clip and checked against the schedule as usual."""
        base = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        job_id, n = base, 2
        while (WORK / job_id).exists():
            job_id, n = f"{base}-{n}", n + 1
        job = cls(job_id)
        job.dir.mkdir(parents=True, exist_ok=False)
        shutil.move(str(game_src), job.dir / ("track_game" + game_src.suffix.lower()))
        shutil.move(str(cam_src), job.dir / ("track_cam" + cam_src.suffix.lower()))
        puzzle = puzzle or {}
        name = " ".join(x for x in (puzzle.get("date"), game, "recorder") if x)
        _write(job.dir / "meta.json", {
            "name": name, "title": (title or "").strip(), "game": game, "speed": 1.0, "created": time.time(),
            "tracks": True, "offset_ms": float(offset_ms or 0), "puzzle": puzzle,
            **({"solve_at": float(solve_at)} if solve_at is not None else {}),   # from a game's log: known, not heard
        })
        if (title or "").strip():   # named by the recorder: nothing to read off the clip
            _write(job.dir / "title.json", {"title": title.strip(), "game": game, "read": None, "match": None, "why": None, "from": "recorder"})
        _write(job.dir / "params.json", cutlist.Params(speed=1.0, opening_gap=cutlist.HOUSE_OPENING_GAP if house else None).to_dict())
        _write(job.dir / "history.json", [])
        job.set(stage="queued", progress=0, msg=f"queued a recorder take ({game}, {puzzle.get('date') or 'no date'})")
        return job

    def _track(self, which: str):
        for p in self.dir.glob(f"track_{which}.*"):
            return p
        return None

    def tracks(self):
        """This job as a recorder take (compose.Tracks), or None when it is an ordinary
        clip or its sound has not been mixed yet."""
        from . import compose
        game, cam, sound = self._track("game"), self._track("cam"), self.dir / "mix.wav"
        if not (game and cam and sound.exists()):
            return None
        return compose.Tracks(game, cam, sound, self.meta.get("offset_ms") or 0)

    @property
    def source(self):
        """What the render, the loudness pass and the title read work from: the one clip
        (an OBS recording, or a take joined before 2026-11-20), else the take's tracks."""
        return self.input or self.tracks()

    def _mix(self):
        """A recorder's take arrives as two tracks. Mix its sound: that one wav is what is
        transcribed, measured and rendered, so all three agree by construction. The
        picture is not touched until the render, which stacks and cuts it in one pass."""
        from . import compose
        game, cam = self._track("game"), self._track("cam")
        if not (game and cam):
            raise RuntimeError("this job has no clip and not both tracks: record it again")
        self.set(stage="compose", progress=2, msg="mixing the webcam's sound and the game's")
        sound = self.dir / "mix.wav"
        if not sound.exists():
            compose.mix(game, cam, sound, self.meta.get("offset_ms") or 0, token=self.token)
        return self.tracks()

    def run(self):
        try:
            self._run()
        except Cancelled:
            self._cancelled()
        except Exception as e:  # surfaced on the UI
            self.set(stage="failed", error=str(e), msg="failed: " + str(e))
            (self.dir / "traceback.txt").write_text(traceback.format_exc())

    def rerun(self):
        """Re-cut and re-render with the current params. With no render yet (a first
        run that was cancelled or failed) pick the run back up where it stopped."""
        if not (self.dir / "out.mp4").exists():
            return self.run()
        try:
            self.recut()
            self.rerender()
        except Cancelled:
            self._cancelled()
        except Exception as e:
            self.set(stage="failed", error=str(e), msg="re-render failed: " + str(e))
            (self.dir / "traceback.txt").write_text(traceback.format_exc())

    def _run(self):
        tok = self.token
        wav = self.dir / "audio.wav"
        src = self.input
        if src is None:
            src = self._mix()
            info = {"duration": src.duration(), "width": 1080, "height": 1920, "fps": "30/1"}
        else:
            info = render.probe(src)
        _write(self.dir / "probe.json", info)
        self.set(stage="audio", progress=5, msg=f"probed: {info['duration']:.1f}s {info.get('width')}x{info.get('height')}")
        if not wav.exists():
            transcribe.extract_audio(getattr(src, "sound", src), wav, token=tok)
        if self.meta.get("quick"):
            return self._quick(src, info)
        self.set(stage="transcribe", progress=10, msg="transcribing")

        tpath = self.dir / "transcript.json"
        if not tpath.exists():
            t0 = time.time()
            t = transcribe.transcribe_killable(wav, tpath, tok, on_wait=lambda: self.set(msg="waiting for another clip's transcription to finish"))
            self.set(msg=f"transcribed {len(t['words'])} words in {time.time() - t0:.0f}s")
        self.set(stage="solve", progress=40)

        game = self.meta.get("game") or "auto"
        if self.meta.get("solve_at") is not None and game != "auto":   # a game's log said when it was solved
            when, score = float(self.meta["solve_at"]), 1.0
            self.set(msg=f"solved at {when}s, from the game's log")
        elif game == "auto":
            game, when, score = solvetone.detect_any(wav)
        else:
            when, score = solvetone.detect(wav, game)
        tok.check()
        _write(self.dir / "solve.json", {"game": game, "at": when, "score": score})
        if self.meta.get("solve_at") is None:
            self.set(msg=f"solve tone: {game} at {when} (score {score})" if when is not None
                     else f"no solve tone found (best score {score})")

        found = self.infer_title(game, when, info["duration"])
        if found and found != game:
            # the tone was matched against the wrong game's template (or the best of two misses;
            # a practice session has no tone at all, so any match was another game's sound)
            when, score = solvetone.detect(wav, found)
            _write(self.dir / "solve.json", {"game": found, "at": when, "score": score})
            from .title import PRACTICE
            self.set(msg=f"{found} has no solve: it ends on the last word" if found in PRACTICE
                     else f"solve tone again as {found}: at {when} (score {score})")
        self.trim_opening(found or game)
        self.recut(fit=True)
        self.rerender()

    # THE QUICK EDIT (a player's own take, 2026-11-26; Jake: players will not wait for the full one).
    # No speech model and no AI: the voice's own loudness says where somebody is talking, each stretch
    # of it stands in for a word, and the ordinary cut does the rest (silences over QUICK_MAX_GAP go,
    # the end is the last thing said near the solve). It starts just before the first move.
    QUICK_MAX_GAP = 2.0
    QUICK_LEAD = 1.5

    def _quick(self, src, info):
        tok = self.token
        t0 = time.time()
        if self.meta.get("whole"):   # a player's own video: all of it, less the reload gaps (worker.py)
            d = float(info["duration"])
            _write(self.dir / "transcript.json", {"words": [{"w": "~", "s": 0.0, "e": d, "filler": False, "p": 1.0}], "quick": True})
            solve = self.meta.get("solve_at")
            _write(self.dir / "solve.json", {"game": self.meta.get("game"), "at": solve, "score": 1.0 if solve is not None else 0.0})
            p = cutlist.Params.from_dict(_read(self.dir / "params.json"))
            p.start_override, p.end_override, p.max_gap = 0.0, d, 1e9
            p.remove_fillers = p.drop_false_starts = False
            p.extra_cuts = [[float(a), float(b)] for a, b in (self.meta.get("cuts") or [])]
            _write(self.dir / "params.json", p.to_dict())
            self.set(stage="cut", progress=45, msg=f"kept whole, {len(p.extra_cuts)} reload gaps cut")
            self.recut(fit=False)
            if not self.meta.get("defer_render"):   # a player's: their two videos are made from the tracks (story.py)
                self.rerender()
            return
        voice = self.dir / "voice.wav"   # the presenter's own microphone, without the game's sounds
        transcribe.extract_audio(getattr(src, "cam", None) or getattr(src, "sound", src), voice, token=tok)
        words = _speech_stretches(voice)
        _write(self.dir / "transcript.json", {"words": words, "quick": True})
        solve = self.meta.get("solve_at")
        _write(self.dir / "solve.json", {"game": self.meta.get("game"), "at": solve, "score": 1.0 if solve is not None else 0.0})
        p = cutlist.Params.from_dict(_read(self.dir / "params.json"))
        p.max_gap, p.air = self.QUICK_MAX_GAP, 0.4
        p.remove_fillers = p.drop_false_starts = False
        fm = self.meta.get("first_move_at")
        if fm is not None:
            p.start_override = round(max(0.0, float(fm) - self.QUICK_LEAD), 2)
        _write(self.dir / "params.json", p.to_dict())
        self.set(stage="cut", progress=45, msg=f"quick cut from the voice's loudness: {len(words)} stretches of speech in {time.time() - t0:.1f}s")
        self.recut(fit=False)
        self.rerender()

    def trim_opening(self, game):
        """Start the video where the presenter starts on the puzzle (opening.py). Asked
        once per job, before the first cut, and only where nothing has pinned the start."""
        path = self.dir / "opening.json"
        if path.exists():
            return
        params = _read(self.dir / "params.json") or {}
        if params.get("start_override") is not None:
            return
        from . import opening
        self.set(stage="opening", progress=44, msg="finding where the puzzle starts")
        words = (_read(self.dir / "transcript.json") or {}).get("words") or []
        res = opening.find(words, game, (self.meta.get("title") or "").strip() or None)
        self.token.check()
        _write(path, res)
        if res.get("at") is not None:
            _write(self.dir / "params.json", {**params, "start_override": res["at"]})
            self.set(msg=f"opening trimmed by {res['trimmed']}s: {res['why']}")
        else:
            self.set(msg=f"opening kept: {res['why']}")

    def set_speed(self, speed: float):
        """Speed is chosen after the first cut, on the job's panel. The 1:30-3:00 fit is
        measured after the speed-up, so it runs again (and may raise a speed that runs
        over 3:00 to one that does not)."""
        undo = {f: _read(self.dir / f) for f in ("params.json", "cut.json", "relax.json", "meta.json")}
        try:
            _write(self.dir / "params.json", {**undo["params.json"], "speed": speed})
            self._write_meta({**undo["meta.json"], "speed": speed})
            self.set(msg=f"speed {speed}x")
            self.recut(fit=True)
            self.rerender()
        except Cancelled:
            # it never happened: the render on screen is still the old speed
            for f, data in undo.items():
                if data is not None:
                    _write(self.dir / f, data)
                else:
                    (self.dir / f).unlink(missing_ok=True)
            self._cancelled()
        except Exception as e:
            self.set(stage="failed", error=str(e), msg="re-render failed: " + str(e))
            (self.dir / "traceback.txt").write_text(traceback.format_exc())

    def infer_title(self, game, solve_at, duration):
        """Name the job from the clip (title.py). With a typed name this only checks
        it against the schedule and offers the schedule's version if they differ.
        Never fatal: without a name the page asks for one before saving.
        Returns the game, which also decides the Dropbox folder. Nobody picks it
        at the drop: the schedule's match is the authority, then what the frame
        showed, then the solve tone. A game given explicitly (CLI) only yields to
        a schedule match: clips have been dropped under the wrong game."""
        if (self.dir / "title.json").exists():
            return None
        from . import title
        self.set(stage="title", progress=42, msg="working out the name from the clip")
        if solve_at is None:
            # no tone for the game that was picked: a tone from the other game still says
            # where the solved screen is (and the clip may be under the wrong game)
            _, solve_at, _ = solvetone.detect_any(self.dir / "audio.wav")
        recorded = title.recorded_on(self.meta.get("name"), self.id[:10])
        try:
            res = title.infer(self.source, self.dir, duration, solve_at, game, recorded, token=self.token)
        except Cancelled:
            raise
        except Exception as e:
            res = {"title": None, "why": str(e)}
        else:
            _write(self.dir / "title.json", res)
        meta = self.meta
        typed = (meta.get("title") or "").strip()
        if not res["title"]:
            meta["title_why"] = res["why"]
            self.set(msg="no name from the clip: " + res["why"])
        elif not typed:
            meta["title"] = res["title"]
            self.set(msg=f"named from the {'schedule' if res.get('match') else 'recording date'}: {res['title']}")
        elif typed.lower() != res["title"] and res.get("match"):   # a practice session has no schedule to correct a typed name
            meta["title_suggested"] = res["title"]
            self.set(msg=f"the schedule has this puzzle as: {res['title']}")
        picked = meta.get("game") or "auto"
        found = res.get("game") if (res["title"] or picked == "auto") else None
        if found not in title.GAMES:
            found = None
        if found and picked != found:
            if picked != "auto":
                self.set(msg=f"this is a {found} puzzle, not {picked}: game changed")
            meta["game"] = found  # concrete from here on, so a resumed run keeps it
        self._write_meta(meta)
        return found

    def rename(self, new_title: str):
        meta = self.meta
        meta["title"] = new_title.strip()
        meta.pop("title_suggested", None)
        meta.pop("title_why", None)
        self._write_meta(meta)
        if (self.dir / "cut.json").exists():
            self.write_sidecar()
        self.set(msg=f"renamed to {meta['title']}")

    def recut(self, fit=False):
        """Rebuild cut.json from transcript + params. fit=True (first cut, speed
        change) fits the length between 1:30 and 3:00 (cutlist.build_to_fit); what
        it changed is remembered in relax.json and put back first, so a slower speed
        tightens the cut again. A knob a note has since moved is the reviewer's and
        is left alone."""
        words = _read(self.dir / "transcript.json")["words"]
        info = _read(self.dir / "probe.json")
        solve = (_read(self.dir / "solve.json") or {}).get("at")
        p = cutlist.Params.from_dict(_read(self.dir / "params.json"))
        if fit:
            # the ceiling is the game's (Spelling Garden has none), known only once the clip is named
            p.max_duration = cutlist.Params().max_duration if render.length_limit(self.meta.get("game")) else None
            for k, (was, now) in (_read(self.dir / "relax.json") or {}).items():
                if getattr(p, k) == now:
                    setattr(p, k, was)
            before = p.to_dict()
            res, p, steps = cutlist.build_to_fit(words, info["duration"], solve, p)
            _write(self.dir / "relax.json", {k: [before[k], v] for k, v in p.to_dict().items() if before[k] != v})
            if steps:
                self.set(msg="fitted to length: " + ", ".join(steps))
            _write(self.dir / "params.json", p.to_dict())
            meta = self.meta
            if meta.get("speed") != p.speed:   # the fit sped it up: the job list shows this one
                meta["speed"] = p.speed
                self._write_meta(meta)
        else:
            res = cutlist.build(words, info["duration"], solve, p)
        from .title import PRACTICE
        if self.meta.get("game") in PRACTICE:   # a practice session has no solve to find: that is not a problem
            res["flags"] = [f for f in res["flags"] if f != "no_solve_detected"]
        # snap the first and last cut to the audio: Whisper's word times are late
        # at onsets and early at offsets, and the brief is no space either side
        if res["keep"] and not self.meta.get("whole"):   # a player's video is kept to its very ends
            db, dt = transcribe.frame_db(self.dir / "audio.wav")
            s0 = transcribe.snap_start(db, dt, res["keep"][0][0] + p.start_air)
            res["keep"][0][0] = round(max(0.0, s0 - p.start_air), 3)
            res["start"] = res["keep"][0][0]
            e1 = transcribe.snap_end(db, dt, res["keep"][-1][1] - p.end_air)
            res["keep"][-1][1] = round(min(info["duration"], e1 + p.end_air), 3)
            res["end"] = res["keep"][-1][1]
            kept = sum(e - s_ for s_, e in res["keep"])
            res["source_kept"] = round(kept, 3)
            res["final_duration"] = round(kept / max(p.speed, 0.01), 3)
        _write(self.dir / "cut.json", res)
        self.set(stage="cut", progress=45,
                 msg=f"cut: {len(res['keep'])} segments, {res['source_kept']:.0f}s kept -> {res['final_duration']:.0f}s final"
                     + (f" flags={res['flags']}" if res['flags'] else ""))
        return res

    def rerender(self):
        tok = self.token
        tok.check()
        src = self.source
        cut = _read(self.dir / "cut.json")
        p = _read(self.dir / "params.json")
        speed = float(p.get("speed", 1.0))
        self.set(stage="loudness", progress=50, msg="measuring loudness")
        loud = render.measure_loudness(src, cut["keep"], speed, token=tok)
        _write(self.dir / "loudness_in.json", loud)
        self.set(stage="render", progress=55, msg=f"input loudness {loud['input_i']} LUFS, rendering")
        out = self.dir / "out.mp4"
        tmp = self.dir / "out.tmp.mp4"
        total = max(cut["final_duration"], 0.1)

        def prog(t):
            self.set(progress=55 + int(40 * min(t / total, 1.0)))

        render.render(src, cut["keep"], speed, tmp, loud, on_progress=prog, token=tok,
                      # a player's whole take is only the source of their two videos (story.py), so it is made as fast as x264 goes
                      preset="ultrafast" if self.meta.get("whole") else "veryfast" if self.meta.get("quick") else "medium")
        os.replace(tmp, out)
        # bump a version so the player cache-busts
        meta = self.meta
        meta["version"] = int(meta.get("version", 0)) + 1
        _write(self.dir / "meta.json", meta)
        final = render.measure_output_loudness(out)  # not killable: out.mp4 is already the new render
        meta["too_large"] = out.stat().st_size > render.SHARE_LIMIT   # the phone cannot share it (Chrome's cap)
        length = render.probe(out)["duration"]
        limit = render.length_limit(meta.get("game"))
        meta["too_long"] = limit is not None and length > limit   # Instagram will not take it
        _write(self.dir / "meta.json", meta)
        if meta["too_large"]:
            self.set(msg=f"render is {out.stat().st_size / 1e6:.0f} MB, over the {render.SHARE_LIMIT / 1e6:.0f} MB the phone can share")
        if meta["too_long"]:
            self.set(msg=f"render runs {length:.1f}s, over the {limit:.0f}s (3:00) Instagram takes")
        _write(self.dir / "loudness_out.json", final)
        self.write_sidecar()
        self.set(stage="review", progress=100,
                 msg=f"rendered v{meta['version']}: {cut['final_duration']:.0f}s, {final.get('input_i')} LUFS")

    def write_sidecar(self):
        cut = _read(self.dir / "cut.json")
        side = {
            "id": self.id,
            "meta": self.meta,
            "params": _read(self.dir / "params.json"),
            "cut": cut,
            "solve": _read(self.dir / "solve.json"),
            "loudness_out": _read(self.dir / "loudness_out.json"),
            "probe": _read(self.dir / "probe.json"),
            "history": _read(self.dir / "history.json", []),
            "flags": cut.get("flags", []),
            "fitted": _read(self.dir / "relax.json", {}),   # what the length fit changed, e.g. the speed
        }
        _write(self.dir / "sidecar.json", side)
        return side

    # ---- reviewer note --------------------------------------------------------
    def apply_note(self, note: str):
        from . import editor_llm
        try:
            self.set(stage="editing", progress=45, msg=f"note: {note}")
            words = _read(self.dir / "transcript.json")["words"]
            params = _read(self.dir / "params.json")
            cut = _read(self.dir / "cut.json")
            history = _read(self.dir / "history.json", [])
            prior = list(history)
            duration = _read(self.dir / "probe.json")["duration"]
            d = editor_llm.decide(note, words, params, cut, history, duration)
            self.token.check()
            newp = editor_llm.apply(d, params)
            changed = {k: v for k, v in newp.items() if params.get(k) != v}
            history.append({"note": note, "reply": d.reply, "changed": changed, "at": time.time()})
            _write(self.dir / "history.json", history)
            _write(self.dir / "params.json", newp)
            self.set(msg="editor: " + d.reply)
            if not changed:
                self.write_sidecar()
                self.set(stage="review", progress=100, msg="nothing changed")
                return d.reply
            self.recut()
            self.rerender()
            return d.reply
        except Cancelled:
            # the note never happened: the old render is still the one on screen
            _write(self.dir / "params.json", params)
            _write(self.dir / "cut.json", cut)
            _write(self.dir / "history.json", prior)
            self._cancelled()
            return None
        except Exception as e:
            self.set(stage="failed", error=str(e), msg="note failed: " + str(e))
            (self.dir / "traceback.txt").write_text(traceback.format_exc())
            raise


def list_jobs():
    out = []
    if not WORK.exists():
        return out
    for d in sorted(WORK.iterdir(), reverse=True):
        if d.is_dir() and (d / "meta.json").exists():
            j = Job(d.name)
            out.append({"id": j.id, "meta": j.meta, "status": j.status(),
                        "cut": _read(d / "cut.json"), "has_video": (d / "out.mp4").exists()})
    return out


def _speech_stretches(wav: Path):
    """Where somebody is talking, from loudness alone (the quick edit): stretches over a line 20 dB under
    the voice's own level, joined across gaps under a quarter of a second, blips under 0.15 s dropped.
    Each comes back shaped like a transcript word, so the ordinary cut can use it."""
    import numpy as np
    db, dt = transcribe.frame_db(wav)
    if not len(db):
        return []
    thr = max(float(np.percentile(db, 90)) - 20.0, -55.0)
    on = db > thr
    out, start, last = [], None, None
    for i, v in enumerate(on):
        if v:
            if start is None:
                start = i
            elif last is not None and (i - last) * dt > 0.25:
                out.append([start, last]); start = i
            last = i
    if start is not None:
        out.append([start, last])
    return [{"w": "~", "s": round(a * dt, 2), "e": round((b + 1) * dt, 2), "filler": False, "p": 1.0, "db": 0.0}
            for a, b in out if (b + 1 - a) * dt >= 0.15]
