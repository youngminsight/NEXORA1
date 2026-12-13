"""
Automatic video editor (portrait 1080x1920).
Steps: listen to the video -> cut long pauses -> loudness fix ->
CapCut-style captions -> emoji / text pop-ups when trigger words are said.
Change the SETTINGS below if you want a different look.
"""
import bisect
import os
import re
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

# =============== SETTINGS (edit these) ===============
INPUT = "input.mp4"

# Pause remover
MIN_PAUSE = 0.5        # pauses longer than this (seconds) get cut
PAD_BEFORE = 0.12      # breathing room kept before each phrase
PAD_AFTER = 0.15       # breathing room kept after each phrase

# Captions
WORDS_PER_CAPTION = 3
MAX_CAPTION_CHARS = 18
CAPTION_FONT = "Montserrat"
CAPTION_SIZE = 76
CAPTION_BOTTOM_MARGIN = 560   # higher number = captions sit higher
HIGHLIGHT = "&H00D7FF&"       # gold. White would be &HFFFFFF&

# Pop-ups: when you say the word, the picture shows for a moment
POPUP_SECONDS = 1.3
POPUP_MIN_GAP = 4.0           # at least this many seconds between pop-ups
POPUP_MAX = 40
POPUP_Y = 380                 # distance from top of screen
POPUPS = {
    "money": "💰", "cash": "💰", "dollars": "💰", "naira": "💰",
    "fire": "🔥", "love": "❤️", "idea": "💡",
    "important": "⚠️", "warning": "⚠️",
    "win": "🏆", "success": "🏆", "phone": "📱",
    "wow": "😮", "free": "🎁",
    "subscribe": "SUBSCRIBE_BUTTON",
}
# =====================================================

W, H = 1080, 1920
EMOJI_FONT = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"
BOLD_FONTS = [
    "/usr/share/fonts/truetype/montserrat/Montserrat-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def run(cmd):
    print("RUN:", " ".join(str(c) for c in cmd)[:250], flush=True)
    subprocess.run([str(c) for c in cmd], check=True)


def get_duration(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", path])
    return float(out.decode().strip())


def get_words(path):
    """Listen to the video. Returns [(start, end, word), ...]."""
    from faster_whisper import WhisperModel
    run(["ffmpeg", "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
         "audio.wav"])
    model = WhisperModel("small.en", device="cpu", compute_type="int8")
    segments, _ = model.transcribe(
        "audio.wav", language="en", word_timestamps=True, vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=300),
        condition_on_previous_text=False, beam_size=5)
    words = []
    for seg in segments:
        for w in seg.words or []:
            t = w.word.strip()
            if t:
                words.append((float(w.start), float(w.end), t))
    return words


def clean_words(words, duration):
    fixed = []
    prev_start = 0.0
    for s, e, t in words:
        s = max(s, prev_start, 0.0)
        e = min(max(e, s + 0.05), duration)
        fixed.append((s, e, t))
        prev_start = s
    return fixed


def build_segments(words, duration):
    segs = []
    cs = max(0.0, words[0][0] - PAD_BEFORE)
    last_end = words[0][1]
    for s, e, _ in words[1:]:
        if s - last_end > MIN_PAUSE:
            segs.append((cs, min(duration, last_end + PAD_AFTER)))
            cs = max(segs[-1][1], s - PAD_BEFORE)
        last_end = max(last_end, e)
    segs.append((cs, min(duration, last_end + PAD_AFTER)))
    return segs


def cut_video(segs):
    lines = []
    for i, (a, b) in enumerate(segs):
        lines.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},"
                     f"setpts=PTS-STARTPTS[v{i}];")
        lines.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},"
                     f"asetpts=PTS-STARTPTS[a{i}];")
    joined = "".join(f"[v{i}][a{i}]" for i in range(len(segs)))
    lines.append(f"{joined}concat=n={len(segs)}:v=1:a=1[vc][ac];")
    lines.append("[vc]scale=1080:1920:force_original_aspect_ratio=decrease,"
                 "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,"
                 "format=yuv420p[v];")
    lines.append("[ac]loudnorm=I=-16:TP=-1.5:LRA=11[a]")
    with open("cut_graph.txt", "w") as f:
        f.write("\n".join(lines))
    run(["ffmpeg", "-y", "-i", INPUT, "-filter_complex_script",
         "cut_graph.txt", "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
         "-c:a", "aac", "-b:a", "192k", "cut.mp4"])


def make_timeline(segs):
    starts = [a for a, _ in segs]
    offsets = []
    total = 0.0
    for a, b in segs:
        offsets.append(total)
        total += b - a

    def newtime(t):
        i = max(bisect.bisect_right(starts, t) - 1, 0)
        a, b = segs[i]
        t = min(max(t, a), b)
        return offsets[i] + (t - a)

    return newtime, total


def ass_time(t):
    cs = int(round(max(0.0, t) * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def build_captions(words, newtime):
    disp = []
    for _, _, t in words:
        d = re.sub(r'[.,;:"“”()\[\]{}\\]', "", t).upper()
        disp.append(d if d else t.upper())

    chunks, cur = [], []
    for i, (s, e, t) in enumerate(words):
        cur.append(i)
        chars = sum(len(disp[j]) + 1 for j in cur)
        end_punct = t[-1] in ".?!;:"
        gap = (words[i + 1][0] - e) if i + 1 < len(words) else 99
        if (len(cur) >= WORDS_PER_CAPTION or chars >= MAX_CAPTION_CHARS
                or end_punct or gap > MIN_PAUSE):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)

    ns = [newtime(s) for s, _, _ in words]
    ne = [newtime(e) for _, e, _ in words]

    hl_on = "{\\c" + HIGHLIGHT + "}"
    hl_off = "{\\c&HFFFFFF&}"
    pop = "{\\fscx88\\fscy88\\t(0,110,\\fscx100\\fscy100)}"

    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {W}\nPlayResY: {H}\nWrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,{CAPTION_FONT},{CAPTION_SIZE},&H00FFFFFF,&H000000FF,"
        f"&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,2,2,70,70,"
        f"{CAPTION_BOTTOM_MARGIN},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n")

    events = []
    for ci, chunk in enumerate(chunks):
        next_start = ns[chunks[ci + 1][0]] if ci + 1 < len(chunks) else None
        for k, j in enumerate(chunk):
            start = ns[j]
            if k + 1 < len(chunk):
                end = ns[chunk[k + 1]]
            else:
                end = ne[j] + 0.15
            if next_start is not None:
                end = min(end, next_start)
            if end <= start:
                end = start + 0.05
            text = " ".join(
                (hl_on + disp[x] + hl_off) if x == j else disp[x]
                for x in chunk)
            if k == 0:
                text = pop + text
            events.append(
                f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Cap,,"
                f"0,0,0,,{text}")
    with open("captions.ass", "w", encoding="utf-8") as f:
        f.write(header + "\n".join(events) + "\n")
    return len(chunks)


def load_bold_font(size):
    for p in BOLD_FONTS:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def make_popup_png(kind, path):
    try:
        if kind == "SUBSCRIBE_BUTTON":
            w, h = 760, 170
            img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle((0, 0, w - 1, h - 1), radius=85,
                                fill=(230, 28, 28, 255))
            d.text((w / 2, h / 2), "SUBSCRIBE", font=load_bold_font(80),
                   fill=(255, 255, 255, 255), anchor="mm")
        else:
            font = ImageFont.truetype(EMOJI_FONT, 109)
            img = Image.new("RGBA", (220, 160), (0, 0, 0, 0))
            ImageDraw.Draw(img).text((10, 10), kind, font=font,
                                     embedded_color=True)
            box = img.getbbox()
            if not box:
                return False
            img = img.crop(box)
            scale = 300 / img.height
            img = img.resize((max(1, int(img.width * scale)), 300),
                             Image.LANCZOS)
        img.save(path)
        return True
    except Exception as err:
        print("Pop-up image failed for", kind, "->", err)
        return False


def plan_popups(words, newtime):
    events, last = [], -999.0
    for s, _, t in words:
        key = re.sub(r"[^a-z]", "", t.lower())
        if key in POPUPS:
            start = newtime(s)
            if start > 0.3 and start - last >= POPUP_MIN_GAP \
                    and len(events) < POPUP_MAX:
                events.append((max(0.0, start - 0.05), POPUPS[key], key))
                last = start
    made, kinds = [], {}
    for start, kind, key in events:
        if kind not in kinds:
            path = f"popup_{len(kinds)}.png"
            kinds[kind] = path if make_popup_png(kind, path) else None
        if kinds[kind]:
            made.append((start, start + POPUP_SECONDS, kinds[kind], key))
    return made


def render_final(popups):
    cmd = ["ffmpeg", "-y", "-i", "cut.mp4"]
    for st, et, png, _ in popups:
        cmd += ["-loop", "1", "-framerate", "30",
                "-t", f"{et - st + 0.2:.2f}", "-i", png]
    graph = ["[0:v]ass=captions.ass[b0];"]
    for i, (st, et, _, _) in enumerate(popups, start=1):
        graph.append(
            f"[{i}:v]format=rgba,setpts=PTS+{st:.3f}/TB,"
            f"fade=t=in:st={st:.3f}:d=0.15:alpha=1,"
            f"fade=t=out:st={et - 0.15:.3f}:d=0.15:alpha=1[p{i}];")
        graph.append(
            f"[b{i - 1}][p{i}]overlay=x=(W-w)/2:y={POPUP_Y}:"
            f"eof_action=pass:enable='between(t,{st:.3f},{et:.3f})'"
            f"[b{i}];")
    last = f"b{len(popups)}"
    graph_text = "".join(graph).rstrip(";")
    cmd += ["-filter_complex", graph_text, "-map", f"[{last}]",
            "-map", "0:a", "-c:v", "libx264", "-preset", "medium",
            "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "copy",
            "-movflags", "+faststart", "output.mp4"]
    run(cmd)


def main():
    duration = get_duration(INPUT)
    print(f"Original length: {duration:.1f}s")
    words = clean_words(get_words(INPUT), duration)
    if not words:
        sys.exit("No speech found in the video.")
    print(f"Heard {len(words)} words")
    with open("transcript.txt", "w", encoding="utf-8") as f:
        f.write(" ".join(t for _, _, t in words))

    segs = build_segments(words, duration)
    newtime, total = make_timeline(segs)
    print(f"Kept {len(segs)} parts. New length: {total:.1f}s "
          f"(removed {duration - total:.1f}s of pauses)")

    cut_video(segs)
    n_caps = build_captions(words, newtime)
    popups = plan_popups(words, newtime)
    print(f"{n_caps} captions, {len(popups)} pop-ups")
    render_final(popups)
    print("Done:", os.path.getsize("output.mp4") // 1024 // 1024, "MB")


if __name__ == "__main__":
    main()
