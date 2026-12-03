#!/usr/bin/env python3
"""Turn a whole folder of .pptx decks into narrated videos with a running Narrated Slides app.

Only the Python standard library is needed, so it runs with the python3 that comes with macOS.

    # 1. optional: let the notes AI fill slides without notes, and review them before recording
    python3 scripts/batch-render.py ~/Desktop/ENGLISH_LatestVersions --notes-only --ai-notes
    #    -> videos/<deck>-with-notes.pptx; fix anything in PowerPoint, then point step 2 at those files

    # 2. make the videos (resumable: decks that already have a video are skipped)
    python3 scripts/batch-render.py ~/Desktop/ENGLISH_LatestVersions --voice clone_rrezart_new --subs en,sq

    # 3. later: add subtitle languages that are missing, without recording the videos again (needs ffmpeg)
    python3 scripts/batch-render.py ~/Desktop/ENGLISH_LatestVersions --subs-only --subs en,sq,it,pt,no,tr

Each video lands in <folder>/videos as <deck>.mp4, with <deck>.srt (and <deck>-subtitles.zip for extra
languages) and <deck>-with-notes.pptx (the script that was read). A log is kept in videos/batch-log.csv.
"""
from __future__ import annotations

import argparse
import csv
import http.client
import json
import mimetypes
import re
import subprocess
import tempfile
import zipfile
import shutil
import sys
import time
import uuid
from pathlib import Path
from urllib import error, request


class AppError(Exception):
    pass


# code: (iso 639-2, track title), as the app writes them
LANGS = {"en": ("eng", "English"), "sq": ("sqi", "Shqip"), "it": ("ita", "Italiano"), "pt": ("por", "Português"),
         "no": ("nor", "Norsk"), "tr": ("tur", "Türkçe")}


def read_srt(text: str) -> list[tuple[str, str]]:
    """[(timing line, text)] from an SRT file."""
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()):
        rows = block.split("\n")
        timing = next((i for i, r in enumerate(rows) if "-->" in r), None)
        if timing is not None:
            cues.append((rows[timing], " ".join(r.strip() for r in rows[timing + 1:] if r.strip())))
    return cues


def write_srt(cues: list[tuple[str, str]], texts: list[str]) -> str:
    return "\n".join(f"{i}\n{timing}\n{text}\n" for i, ((timing, _), text) in enumerate(zip(cues, texts), 1))


def add_missing_subtitles(app: "App", out: Path, stem: str, wanted: list[str]) -> str:
    """Translate the languages a finished video is missing and put them into its subtitle zip and MP4."""
    mp4, srt, bundle = out / f"{stem}.mp4", out / f"{stem}.srt", out / f"{stem}-subtitles.zip"
    if not mp4.exists() or not srt.exists():
        return "no video yet"
    files: dict[str, str] = {}
    if bundle.exists():
        with zipfile.ZipFile(bundle) as zf:
            for name in zf.namelist():
                m = re.fullmatch(r"narration\.([a-z]{2})\.srt", name)
                if m:
                    files[m.group(1)] = zf.read(name).decode("utf-8")
    source = srt.read_text(encoding="utf-8")
    files.setdefault("en", source)
    missing = [c for c in wanted if c not in files]
    if not missing:
        return "complete"
    cues = read_srt(source)
    lines = [t for _, t in cues]
    notes = []
    for code in missing:
        job = app.call("POST", "/api/translate", {"lines": lines, "language": code})
        res = app.wait(job["job_id"], f"translating into {LANGS[code][1]}")
        if len(res["lines"]) != len(lines):
            notes.append(f"{code} failed")
            continue
        files[code] = write_srt(cues, res["lines"])
        if res.get("missed"):
            notes.append(f"{code}: {res['missed']} lines left in English")
    order = [c for c in LANGS if c in files]
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for code in order:
            path = Path(tmp) / f"narration.{code}.srt"
            path.write_text(files[code], encoding="utf-8")
            paths.append((code, path))
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp4)]
        for _, path in paths:
            cmd += ["-i", str(path)]
        cmd += ["-map", "0:v", "-map", "0:a?"] + sum((["-map", str(i + 1)] for i in range(len(paths))), [])
        cmd += ["-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text"]
        for i, (code, _) in enumerate(paths):
            cmd += [f"-metadata:s:s:{i}", f"language={LANGS[code][0]}", f"-metadata:s:s:{i}", f"title={LANGS[code][1]}"]
        new_mp4 = out / f"{stem}.subs.mp4"
        cmd += ["-disposition:s:0", "default", "-movflags", "+faststart", str(new_mp4)]
        try:
            subprocess.run(cmd, check=True, capture_output=True)
        except FileNotFoundError:
            raise AppError("ffmpeg is not installed on this Mac (brew install ffmpeg)") from None
        except subprocess.CalledProcessError as exc:
            raise AppError(f"ffmpeg failed: {exc.stderr.decode(errors='replace')[-300:]}") from None
        new_zip = out / f"{stem}-subtitles.zip.part"
        with zipfile.ZipFile(new_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for code, path in paths:
                zf.write(path, path.name)
        new_mp4.replace(mp4)
        new_zip.replace(bundle)
    return "added " + ", ".join(c for c in missing if c in files) + (f" ({'; '.join(notes)})" if notes else "")


class App:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: dict | None = None, raw: bytes | None = None,
             content_type: str | None = None, timeout: float = 120, tries: int = 4):
        """One API call; a dropped connection (app restarting, busy) is retried a few times."""
        for attempt in range(tries):
            try:
                return self._call(method, path, body, raw, content_type, timeout)
            except AppError as exc:
                if not getattr(exc, "transient", False) or attempt == tries - 1:
                    raise
                time.sleep(5 * (attempt + 1))

    def ready(self, wait: float = 120) -> dict:
        """Wait until the app answers (it may have just been restarted)."""
        deadline = time.time() + wait
        while True:
            try:
                return self._call("GET", "/api/health", None, None, None, 10)
            except AppError:
                if time.time() > deadline:
                    raise
                print("    waiting for the app to start…", end="\r", flush=True)
                time.sleep(3)

    def _call(self, method: str, path: str, body: dict | None, raw: bytes | None, content_type: str | None,
              timeout: float):
        data, headers = raw, {}
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        elif content_type:
            headers["Content-Type"] = content_type
        req = request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with request.urlopen(req, timeout=timeout) as res:
                payload = res.read()
                return json.loads(payload) if res.headers.get("content-type", "").startswith("application/json") else payload
        except error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("detail")
            except Exception:
                detail = exc.reason
            raise AppError(f"{method} {path}: {exc.code} {detail}") from None
        except (error.URLError, http.client.HTTPException, ConnectionError, TimeoutError) as exc:
            err = AppError(f"Can't reach the app at {self.base} ({getattr(exc, 'reason', exc)}). Is it running?")
            err.transient = True
            raise err from None

    def upload(self, path: Path) -> tuple[str, str]:
        boundary = uuid.uuid4().hex
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
                f"Content-Type: {mime}\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        r = self.call("POST", "/api/decks", raw=body, content_type=f"multipart/form-data; boundary={boundary}", timeout=600)
        return r["deck_id"], r["job_id"]

    def wait(self, job_id: str, label: str) -> dict:
        last = ""
        width = max(20, shutil.get_terminal_size((100, 20)).columns - 1)  # one line that updates in place
        while True:
            job = self.call("GET", f"/api/jobs/{job_id}")
            line = f"    {label}: {round(job['progress'] * 100):3d}%  {job['step']}"
            if line != last:
                print("\r" + line[:width].ljust(width), end="", flush=True)
                last = line
            if job["status"] in ("done", "error"):
                print("\r" + " " * width + "\r", end="", flush=True)
                if job["status"] == "error":
                    raise AppError(job["error"])
                return job["result"]
            time.sleep(2)

    def download(self, deck_id: str, name: str, dest: Path) -> bool:
        try:
            data = self.call("GET", f"/api/decks/{deck_id}/files/{name}", timeout=600)
        except AppError:
            return False
        dest.write_bytes(data)
        return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path, help="folder with .pptx files")
    ap.add_argument("--out", type=Path, help="where to put the videos (default: <folder>/videos)")
    ap.add_argument("--url", default="http://127.0.0.1:8000", help="the app's address")
    ap.add_argument("--voice", help="voice id, e.g. clone_rrezart_new, af_heart, sq_arta (default: the app's default)")
    ap.add_argument("--style", default="natural", choices=["steady", "natural", "expressive"], help="Delivery (own voices)")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--pause", type=float, default=0.8, help="seconds after each slide")
    ap.add_argument("--silent", type=float, default=3.0, help="seconds for slides without notes")
    ap.add_argument("--end-hold", type=float, default=2.5, help="seconds the last slide stays")
    ap.add_argument("--transition", default="fade", choices=["fade", "cut"])
    ap.add_argument("--motion", default="none", choices=["none", "zoom"])
    ap.add_argument("--resolution", type=int, default=1080, choices=[720, 1080])
    ap.add_argument("--subs", default="", help="subtitle languages, e.g. en,sq,it (en, sq, it, pt, no, tr)")
    ap.add_argument("--ai-notes", action="store_true", help="let the notes AI write notes for slides that have none")
    ap.add_argument("--sentences", type=int, default=3, help="sentences per AI-written note")
    ap.add_argument("--notes-only", action="store_true", help="only prepare <deck>-with-notes.pptx for review, no video")
    ap.add_argument("--subs-only", action="store_true",
                    help="keep existing videos and only add the --subs languages they are missing (needs ffmpeg)")
    ap.add_argument("--only", default="", help="only decks whose file name contains this text")
    ap.add_argument("--redo", action="store_true", help="make videos again even if they exist")
    ap.add_argument("--keep", action="store_true", help="keep the decks in the app afterwards (default: remove them)")
    args = ap.parse_args()

    decks = sorted(p for p in args.folder.glob("*.pptx") if not p.name.startswith("~$") and args.only in p.name)
    if not decks:
        print(f"No .pptx files in {args.folder}" + (f" matching '{args.only}'" if args.only else ""))
        return 1
    out = args.out or args.folder / "videos"
    out.mkdir(parents=True, exist_ok=True)
    app = App(args.url)
    health = app.ready()
    if args.voice and args.voice not in app.call("GET", "/api/voices")["voices"]:
        print(f"Voice '{args.voice}' is not available. Check the voice services, or pick one from /api/voices.")
        return 1
    if args.subs_only:
        if not health.get("llm"):
            print("Adding subtitles needs the notes AI. Start it first (./scripts/run-ollama-mac.sh start).")
            return 1
        wanted = [c.strip() for c in args.subs.split(",") if c.strip()]
        print(f"Adding missing subtitles ({', '.join(wanted)}) to the videos in {out}\n")
        failed = 0
        for i, path in enumerate(decks, 1):
            try:
                result = add_missing_subtitles(app, out, path.stem, wanted)
            except AppError as exc:
                result, failed = f"FAILED: {exc}", failed + 1
            except KeyboardInterrupt:
                print("\nStopped. Run the same command again to continue.")
                return 130
            print(f"[{i}/{len(decks)}] {path.stem}: {result}")
        return 1 if failed else 0
    if args.ai_notes and not health.get("llm"):
        print("The notes AI is not running, so --ai-notes can't be used. Start it, or drop --ai-notes.")
        return 1
    subs = [c.strip() for c in args.subs.split(",") if c.strip()]

    log_path = out / "batch-log.csv"
    new_log = not log_path.exists()
    log = open(log_path, "a", newline="")
    writer = csv.writer(log)
    if new_log:
        writer.writerow(["time", "deck", "result", "minutes", "slides", "ai_notes", "silent_slides", "detail"])

    print(f"{len(decks)} decks -> {out}\n")
    done = failed = 0
    started = time.time()
    for i, path in enumerate(decks, 1):
        stem = path.stem
        target = out / (f"{stem}-with-notes.pptx" if args.notes_only else f"{stem}.mp4")
        if target.exists() and not args.redo:
            print(f"[{i}/{len(decks)}] {stem}: already done, skipped")
            continue
        print(f"[{i}/{len(decks)}] {stem}")
        t0 = time.time()
        deck_id = None
        try:
            deck_id, job_id = app.upload(path)
            app.wait(job_id, "reading slides")
            deck = app.call("GET", f"/api/decks/{deck_id}")
            notes = {str(s["n"]): s["notes"] for s in deck["slides"]}
            empty = [n for n, t in notes.items() if not t.strip()]
            written = 0
            if args.ai_notes and empty:
                job = app.call("POST", f"/api/decks/{deck_id}/suggest-notes",
                               {"notes": notes, "sentences": args.sentences})
                result = app.wait(job["job_id"], f"writing notes for {len(empty)} slides")
                notes.update(result.get("notes", {}))
                written = len(result.get("notes", {}))
                app.call("PUT", f"/api/decks/{deck_id}/notes", {"notes": notes})
                for n, err in (result.get("errors") or {}).items():
                    print(f"    slide {n}: notes AI failed ({err[:80]})")
            silent = [n for n, t in notes.items() if not t.strip()]
            if args.notes_only:
                app.call("PUT", f"/api/decks/{deck_id}/notes", {"notes": notes})
                try:
                    target.write_bytes(app.call("GET", f"/api/decks/{deck_id}/notes.pptx", timeout=300))
                    ok = True
                except AppError:
                    ok = False
                print(f"    notes ready: {target.name}" + (f" ({written} written by AI)" if written else ""))
                writer.writerow([time.strftime("%F %T"), stem, "notes" if ok else "error", "", len(notes), written,
                                 len(silent), ""])
                done += 1
                continue
            if len(silent) == len(notes):
                raise AppError("no slide has notes (use --ai-notes, or add notes in PowerPoint)")
            res = app.wait(app.call("POST", f"/api/decks/{deck_id}/render", {
                "notes": notes, "voice": args.voice, "speed": args.speed, "pause": args.pause,
                "silent_seconds": args.silent, "resolution": args.resolution, "style": args.style,
                "transition": args.transition, "motion": args.motion, "end_hold": args.end_hold,
                "subtitle_languages": subs,
            })["job_id"], "recording")
            for w in res.get("warnings", []):
                print(f"    note: {w}")
            tmp = out / f"{stem}.mp4.part"
            if not app.download(deck_id, "narrated.mp4", tmp):
                raise AppError("the video could not be downloaded")
            app.download(deck_id, "narration.srt", out / f"{stem}.srt")
            app.download(deck_id, "deck-with-notes.pptx", out / f"{stem}-with-notes.pptx")
            if subs:
                app.download(deck_id, "narration-subtitles.zip", out / f"{stem}-subtitles.zip")
            tmp.replace(out / f"{stem}.mp4")
            minutes = round(res.get("seconds", 0) / 60, 1)
            took = round((time.time() - t0) / 60, 1)
            extra = (f", {written} notes by AI" if written else "") + (f", {len(silent)} silent slides" if silent else "")
            print(f"    done: {stem}.mp4 ({minutes} min video, took {took} min{extra})")
            writer.writerow([time.strftime("%F %T"), stem, "ok", minutes, len(notes), written, len(silent), ""])
            done += 1
        except AppError as exc:
            print(f"    FAILED: {exc}")
            writer.writerow([time.strftime("%F %T"), stem, "error", "", "", "", "", str(exc)[:300]])
            failed += 1
        except KeyboardInterrupt:
            print("\nStopped. Run the same command again to continue where it left off.")
            return 130
        finally:
            log.flush()
            if deck_id and not args.keep:
                try:
                    app.call("DELETE", f"/api/decks/{deck_id}")
                except AppError:
                    pass
    log.close()
    print(f"\nFinished in {round((time.time() - started) / 60)} min: {done} done, {failed} failed. Log: {log_path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
