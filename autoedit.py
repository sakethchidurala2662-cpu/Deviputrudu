#!/usr/bin/env python3
"""Automatic video editing: cut silences, level the audio, make a 9:16 copy.

Put videos in input/ and run:  python3 autoedit.py
Results appear in output/. Original files are never changed.
Needs Python 3.8+ and ffmpeg.
"""
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VIDEO_TYPES = {".mp4", ".mov", ".mkv", ".m4v", ".webm", ".avi"}
COMMON_FPS = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001),
              Fraction(30), Fraction(50), Fraction(60000, 1001), Fraction(60)]
# Start audio at zero and fill gaps, so its clock matches the picture.
AUDIO_CLOCK = "aresample=48000:async=1:first_pts=0"


class EditError(Exception):
    pass


def run(cmd):
    result = subprocess.run([str(c) for c in cmd], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode:
        raise EditError("\n".join(result.stderr.strip().splitlines()[-6:]) or f"{cmd[0]} failed")
    return result


def pick_fps(rate):
    """Constant frame rate to work at (phones record a slightly varying one)."""
    try:
        fps = Fraction(rate)
    except (ValueError, ZeroDivisionError):
        return Fraction(30)
    if fps <= 0:
        return Fraction(30)
    nearest = min(COMMON_FPS, key=lambda c: abs(c - fps))
    if abs(nearest - fps) / fps < Fraction(1, 200):
        return nearest
    return min(fps, Fraction(60)).limit_denominator(1001)


def probe(path):
    data = json.loads(run(["ffprobe", "-v", "error", "-show_format", "-show_streams",
                           "-of", "json", path]).stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if not video:
        raise EditError("no picture found in this file")
    duration = data.get("format", {}).get("duration") or video.get("duration")
    if not duration:
        raise EditError("cannot read the video's length")
    return {
        "duration": float(duration),
        "fps": pick_fps(video.get("avg_frame_rate", "0/0")),
        "video": video["index"],
        "audio": next((s["index"] for s in streams if s["codec_type"] == "audio"), None),
        "hdr": video.get("color_transfer") in ("smpte2084", "arib-std-b67"),
    }


def find_silences(path, info, noise_db, min_silence):
    log = run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-map", f"0:{info['audio']}",
               "-af", f"{AUDIO_CLOCK},silencedetect=noise={noise_db}dB:d={min_silence}",
               "-f", "null", "-"]).stderr
    silences, start = [], None
    for kind, value in re.findall(r"silence_(start|end): (-?[\d.]+)", log):
        if kind == "start":
            start = max(0.0, float(value))
        elif start is not None:
            silences.append((start, float(value)))
            start = None
    if start is not None:
        silences.append((start, info["duration"]))
    return silences


def frames_to_keep(silences, duration, fps, padding):
    """Turn silences into (first frame, end frame) ranges to keep."""
    total = max(1, math.ceil(duration * fps))
    kept, position = [], 0
    for start, end in silences:
        # Leave some room around speech, but none at the very start or end.
        cut_from = 0 if start <= 0.05 else math.ceil((start + padding) * fps)
        cut_to = total if end >= duration - 0.05 else math.floor((end - padding) * fps)
        if cut_to <= cut_from:
            continue
        if cut_from > position:
            kept.append((position, cut_from))
        position = max(position, cut_to)
    if position < total:
        kept.append((position, total))
    return kept


def select_expression(kept, fps):
    """ffmpeg test for "is time t in a kept range", as a balanced tree."""
    # Half a frame early, so rounding can never move a cut by one frame.
    terms = [f"gte(t,{float((a - Fraction(1, 2)) / fps):.6f})*lt(t,{float((b - Fraction(1, 2)) / fps):.6f})"
             for a, b in kept]
    while len(terms) > 1:
        terms = [f"({'+'.join(terms[i:i + 8])})" for i in range(0, len(terms), 8)]
    return terms[0]


def audio_blocks(kept, fps):
    """The same ranges in 1 ms audio blocks. Each end is set from the running
    picture length, so rounding never adds up into audio drift."""
    blocks, frames, used = [], 0, 0
    for a, b in kept:
        frames += b - a
        start = round(a / fps * 1000)
        length = round(frames / fps * 1000) - used
        blocks.append((start, start + length))
        used += length
    return blocks


def audio_filters(kept, fps):
    chain = [AUDIO_CLOCK]
    if kept:
        expression = select_expression(audio_blocks(kept, fps), Fraction(1000))
        chain += ["asetnsamples=n=48:p=0", f"aselect='{expression}'",
                  "asetpts=N/SR/TB", "asetnsamples=n=1024:p=0"]
    return ",".join(chain)


def graph_args(graph, folder):
    """Pass long filter graphs in a file: command lines have a size limit."""
    if len(graph) < 4000:
        return ["-filter_complex", graph]
    script = Path(folder) / "graph.txt"
    script.write_text(graph, encoding="utf-8")
    version = re.search(r"ffmpeg version n?(\d+)", run(["ffmpeg", "-version"]).stdout)
    old = version and int(version.group(1)) < 7
    return ["-filter_complex_script" if old else "-/filter_complex", script]


def loudness_filter(path, info, chain, target, folder):
    """Measure first, then apply: this keeps the voice natural."""
    base = f"loudnorm=I={target}:TP=-1.5:LRA=11"
    graph = f"[0:{info['audio']}]{chain},{base}:print_format=json[a]"
    log = run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, *graph_args(graph, folder),
               "-map", "[a]", "-f", "null", "-"]).stderr
    found = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", log)
    if not found:
        return None
    m = json.loads(found.group(0))
    keys = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    if not all(math.isfinite(float(m[k])) for k in keys):
        return None  # completely silent
    return (f"{base}:measured_I={m['input_i']}:measured_TP={m['input_tp']}"
            f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
            f":offset={m['target_offset']}:linear=true,aresample=48000")


def vertical_filters(style):
    fill = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
    if style == "crop":
        return f"[tall]{fill},setsar=1[vertical]"
    return ("[tall]split[back][front];"
            "[back]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
            "boxblur=10:2,scale=1080:1920[blurred];"
            "[front]scale=1080:1920:force_original_aspect_ratio=decrease[whole];"
            "[blurred][whole]overlay=(W-w)/2:(H-h)/2,setsar=1[vertical]")


def clock(seconds):
    return f"{int(seconds) // 60}:{seconds % 60:04.1f}"


def edit(source, targets, args):
    info = probe(source)
    fps = info["fps"]
    kept = []
    if info["hdr"]:
        print("  Note: this is an HDR video; colours may look pale. Record in SDR if they do.")
    if info["audio"] is None:
        print("  Note: no sound in this video, so there are no silences to cut.")
    else:
        silences = find_silences(source, info, args.noise, args.min_silence)
        kept = frames_to_keep(silences, info["duration"], fps, args.padding)
        if not kept:
            print("  Note: everything counted as silence, so nothing was cut. "
                  "Try a lower level, e.g. --noise -50")
        elif not silences:
            print("  Note: no silences found. If there are pauses, try --noise -25")

    with tempfile.TemporaryDirectory(dir=args.output, prefix=".working-") as folder:
        video = f"[0:{info['video']}]fps={fps}:start_time=0"
        if kept:
            video += f",select='{select_expression(kept, fps)}',setpts=N/({fps})/TB"
        video += ",scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1"
        tall = "vertical" in targets
        graph = [video + (",split[wide][tall]" if tall else "[wide]")]
        if tall:
            graph.append(vertical_filters(args.vertical))
        if info["audio"] is not None:
            chain = audio_filters(kept, fps)
            loudness = loudness_filter(source, info, chain, args.loudness, folder)
            chain += f",{loudness}" if loudness else ""
            graph.append(f"[0:{info['audio']}]{chain}" + (",asplit[a0][a1]" if tall else "[a0]"))

        cmd = ["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error", "-y", "-i", source,
               *graph_args(";".join(graph), folder)]
        for i, name in enumerate(targets):
            cmd += ["-map", "[wide]" if name == "edited" else "[vertical]"]
            if info["audio"] is not None:
                cmd += ["-map", f"[a{i}]", "-c:a", "aac", "-b:a", "192k"]
            cmd += ["-r", str(fps), "-c:v", "libx264", "-preset", "medium", "-crf", args.quality,
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", Path(folder) / f"{name}.mp4"]
        run(cmd)
        # Moved only once finished, so output/ never holds a half-made video.
        for name, target in targets.items():
            os.replace(Path(folder) / f"{name}.mp4", target)

    after = float(sum(b - a for a, b in kept) / fps) if kept else info["duration"]
    print(f"  Length {clock(info['duration'])} -> {clock(after)}")
    for target in targets.values():
        print(f"  Saved {target}")


def find_jobs(args):
    videos = sorted(p for p in args.input.iterdir()
                    if p.is_file() and p.suffix.lower() in VIDEO_TYPES and p.name[0] != ".")
    stems = [p.stem.lower() for p in videos]
    for source in videos:
        name = source.stem
        if stems.count(name.lower()) > 1:  # e.g. talk.mov and talk.mp4
            name += "_" + source.suffix[1:].lower()
        targets = {"edited": args.output / f"{name}_edited.mp4"}
        if args.vertical != "off":
            targets["vertical"] = args.output / f"{name}_vertical.mp4"
        yield source, targets


def is_done(source, targets):
    changed = source.stat().st_mtime
    return all(t.exists() and t.stat().st_mtime >= changed for t in targets.values())


def process(source, targets, args):
    print(f"Editing {source.name} ...", flush=True)
    try:
        edit(source, targets, args)
        return True
    except (EditError, OSError) as error:
        print(f"  FAILED: {error}", file=sys.stderr)
        return False


def watch(args):
    print(f"Watching {args.input} (press Ctrl+C to stop)", flush=True)
    seen, failed = {}, {}
    while True:
        for source, targets in list(find_jobs(args)):
            try:
                stat = source.stat()
                state = (stat.st_size, stat.st_mtime)
                # Wait until the size stops changing: the copy may still be running.
                if seen.get(source) != state:
                    seen[source] = state
                elif not is_done(source, targets) and failed.get(source) != state:
                    if not process(source, targets, args):
                        failed[source] = state
            except FileNotFoundError:
                continue
        time.sleep(args.interval)


def main(argv=None):
    p = argparse.ArgumentParser(description="Cut silences, level audio and make a 9:16 copy.")
    p.add_argument("--input", type=Path, default=ROOT / "input", help="folder with raw videos")
    p.add_argument("--output", type=Path, default=ROOT / "output", help="folder for results")
    p.add_argument("--watch", action="store_true", help="keep running and edit new videos as they arrive")
    p.add_argument("--force", action="store_true", help="edit again even if results exist")
    p.add_argument("--noise", type=float, default=-35, help="quieter than this many dB is silence (default -35)")
    p.add_argument("--min-silence", type=float, default=0.6, help="shortest pause to cut, in seconds (default 0.6)")
    p.add_argument("--padding", type=float, default=0.15, help="pause left on each side of a cut (default 0.15)")
    p.add_argument("--loudness", type=float, default=-14, help="target loudness in LUFS (default -14)")
    p.add_argument("--vertical", choices=["blur", "crop", "off"], default="blur",
                   help="9:16 copy: whole picture on a blurred background, centre crop, or none")
    p.add_argument("--quality", type=int, default=20, help="lower is better and bigger (default 20)")
    p.add_argument("--interval", type=float, default=5, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.min_silence <= 0 or args.padding < 0:
        p.error("--min-silence must be above 0 and --padding cannot be negative")
    if args.watch and args.force:
        p.error("use --force without --watch")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            p.error(f"{tool} is not installed. See README.md")
    args.input.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    if args.input.resolve() == args.output.resolve():
        p.error("--input and --output must be different folders")
    if args.watch:
        try:
            watch(args)
        except KeyboardInterrupt:
            print("\nStopped.")
            return 0

    jobs = list(find_jobs(args))
    if not jobs:
        print(f"No videos found. Put some in {args.input}")
        return 0
    ok = True
    for source, targets in jobs:
        if not args.force and is_done(source, targets):
            print(f"Already edited: {source.name} (use --force to redo)")
        else:
            ok = process(source, targets, args) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
