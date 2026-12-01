#!/usr/bin/env python3
"""Makes the recitation audio for a sutra chapter with ElevenLabs.

The chapter is sent in small parts, because one long request can come back cut
off. Part 0 is the chapter title and the rest is the text. Each part returns the start time of every character.

  python3 scripts/make-audio-elevenlabs.py 1            list the parts and costs (free)
  python3 scripts/make-audio-elevenlabs.py 1 --part 1   make one part (uses credits)
  python3 scripts/make-audio-elevenlabs.py 1 --all      make the missing parts, then join

Use "dedication" in place of the number for the closing verse.

Parts are kept in .tts/elevenlabs/ and are never made twice unless the text
changes. Joining writes src/audio/chapter-N.mp3 and chapter-N.json; the files
they replace are copied to the same folder first.

The pages play the MP3 from the Cloudflare R2 bucket "sutra" (address in
src/_data/media.json), so upload it after joining. Upload remade audio under a
new name, so that saved copies of the old file are never played with the new
timings, and list that name under "files" in media.json:

  wrangler r2 object put sutra/chapter-N.CODE.mp3 --file src/audio/chapter-N.mp3 \\
      --content-type audio/mpeg --cache-control "public, max-age=86400" --remote

Do not open a new address before the upload: the "not found" answer is saved
for some hours.

The timings stay in the repository. Commit them with the matching upload.

The key is read from ELEVENLABS_API_KEY in .env or ~/.config/elevenlabs/.env.
It needs access to Text to Speech. Only the Python standard library is used.
"""
import argparse
import base64
import hashlib
import html
import json
import re
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".tts/elevenlabs"

VOICE = "4AfodMgwXps9oZFhHzoj"  # Yun, Prime Mandarin Broadcast Anchor
MODEL = "eleven_v4"
FORMAT = "mp3_44100_128"
VERSE = "dedication"  # src/dedication.md
PART_CHARS = 300  # a part holds whole paragraphs, up to about this many characters
TITLE_GAP = 38  # silent frames after the title, about one second
SLOWEST, FASTEST = 1.5, 5.0  # believable Chinese characters per second

HAN = re.compile(r"[㐀-䶿一-鿿\U00020000-\U0003ffff]")


def stem(chapter):
    """The name of a page's audio files."""
    return VERSE if chapter == VERSE else f"chapter-{chapter}"


def source(chapter):
    return ROOT / ("src/dedication.md" if chapter == VERSE else f"src/sutra/chapter-{chapter}.md")


def paragraphs(chapter):
    body = source(chapter).read_text(encoding="utf-8").split("---", 2)[2]
    if chapter == VERSE:
        # The verse is shown without punctuation. It is added to the spoken text
        # so that the reader pauses after each line.
        lines = re.findall(r"<p>(.*?)</p>", body)
        return ["".join(line + ("。" if n % 2 else "，") for n, line in enumerate(lines))]
    return [re.sub(r"[\s*「」『』]", "", line) for line in body.split("\n") if HAN.search(line)]


def split_parts(lines):
    parts = []
    for line in lines:
        if parts and len(parts[-1]) + 1 + len(line) <= PART_CHARS:
            parts[-1] += "\n" + line
        else:
            parts.append(line)
    return parts


def title(chapter):
    path = source(chapter)
    head = path.read_text(encoding="utf-8").split("---", 2)[1]
    found = re.search(r"^title:\s*(.+?)\s*$", head, re.M)
    if not found or not HAN.search(found.group(1)):
        sys.exit(f"No Chinese title in {path}")
    return found.group(1).strip("\"'") + "。"


def part_paths(chapter, number, text):
    digest = hashlib.sha256(f"{VOICE}|{MODEL}|{FORMAT}|{text}".encode()).hexdigest()[:10]
    part = CACHE / stem(chapter) / f"part-{number:02d}-{digest}"
    return part.with_suffix(".mp3"), part.with_suffix(".json")


def api_key():
    for path in (ROOT / ".env", Path.home() / ".config/elevenlabs/.env"):
        if path.exists():
            found = re.search(
                r"""^\s*(?:export\s+)?ELEVENLABS_API_KEY\s*=\s*["']?([^"'\s]+)""",
                path.read_text(encoding="utf-8"),
                re.M,
            )
            if found:
                return found.group(1)
    sys.exit("ELEVENLABS_API_KEY was not found in .env or ~/.config/elevenlabs/.env")


def frames(data):
    """The MPEG-1 Layer III frames of an MP3, without tags or the information frame."""
    at = 0
    if data[:3] == b"ID3":
        size = 0
        for byte in data[6:10]:
            size = (size << 7) | byte
        at = 10 + size
    rates = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
    found = []
    while at + 4 <= len(data):
        a, b, c = data[at], data[at + 1], data[at + 2]
        rate_index, sample_index = c >> 4, (c >> 2) & 3
        if a != 0xFF or b & 0xFE != 0xFA or rate_index in (0, 15) or sample_index != 0:
            at += 1
            continue
        length = 144 * rates[rate_index] * 1000 // 44100 + ((c >> 1) & 1)
        frame = data[at : at + length]
        if len(frame) == length and not (not found and (b"Xing" in frame[:64] or b"Info" in frame[:64])):
            found.append(frame)
        at += length
    return found


def seconds(data):
    return len(frames(data)) * 1152 / 44100


def timed_characters(text, alignment, duration):
    """Start time of each Chinese character, after checking that nothing is missing."""
    chars, times = [], []
    for char, start in zip(alignment["characters"], alignment["character_start_times_seconds"]):
        for han in HAN.findall(char):
            chars.append(han)
            times.append(round(start, 2))
    expected = "".join(HAN.findall(text))
    problems = []
    if "".join(chars) != expected:
        problems.append(f"timings cover {len(chars)} of {len(expected)} characters or differ from the text")
    if times:
        if times != sorted(times):
            problems.append("start times go backwards")
        if times[-1] >= duration:
            problems.append("the audio ends before the last character")
        if any(times[i] == times[i + 5] for i in range(len(times) - 5)):
            problems.append("several characters share one start time, a sign of cut-off audio")
    rate = len(expected) / duration if duration else 0
    if not SLOWEST <= rate <= FASTEST:
        problems.append(f"{rate:.1f} characters per second is outside {SLOWEST} to {FASTEST}")
    return "".join(chars), times, problems


def make_part(chapter, number, text):
    mp3, timing = part_paths(chapter, number, text)
    if not (mp3.exists() and timing.exists()):
        key = api_key()
        request = urllib.request.Request(
            f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE}/with-timestamps?output_format={FORMAT}",
            data=json.dumps({"text": text, "model_id": MODEL}).encode(),
            headers={"xi-api-key": key, "Content-Type": "application/json"},
        )
        print(f"part {number}: requesting {len(text)} characters", flush=True)
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                reply = json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace").replace(key, "[key]")
            sys.exit(f"ElevenLabs refused part {number}: HTTP {error.code} {detail[:600]}")
        # Saved before any check, so that a paid reply is never lost.
        mp3.parent.mkdir(parents=True, exist_ok=True)
        mp3.write_bytes(base64.b64decode(reply["audio_base64"]))
        timing.write_text(json.dumps(reply.get("alignment"), ensure_ascii=False), encoding="utf-8")
    else:
        print(f"part {number}: already made, no credits used")

    alignment = json.loads(timing.read_text(encoding="utf-8"))
    if not alignment:
        sys.exit(f"Part {number} came back without timings. The audio is in {mp3}")
    duration = seconds(mp3.read_bytes())
    chars, times, problems = timed_characters(text, alignment, duration)
    count = len(HAN.findall(text))
    print(f"part {number}: {duration:.1f} s, {len(chars)} of {count} characters timed")
    if problems:
        sys.exit(f"Part {number} failed the check: {'; '.join(problems)}. Files are in {mp3.parent}")
    return mp3, chars, times


def preview(mp3, text, times):
    """A page that plays one part and highlights it as the sutra page would."""
    spans = "".join(
        f"<span>{c}</span>" if HAN.match(c) else ("<br>" if c == "\n" else html.escape(c)) for c in text
    )
    page = f"""<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><title>Part preview</title>
<style>body{{font:26px/2 serif;max-width:640px;margin:32px auto;padding:0 16px}}audio{{width:100%;position:sticky;top:8px}}
span{{cursor:pointer;border-radius:.2em}}span[data-on]{{background:#7f1d1d;color:#fff}}</style>
<audio controls src="{mp3.name}"></audio><p>{spans}</p>
<script>
var a=document.querySelector('audio'),s=document.querySelectorAll('span'),t={json.dumps(times)},on=null;
a.preservesPitch=true;a.defaultPlaybackRate=a.playbackRate=0.9;
(function loop(){{var i=-1;while(i+1<t.length&&t[i+1]<=a.currentTime+0.03)i++;
var n=a.currentTime&&!a.ended?s[i]:null;if(n!==on){{if(on)on.removeAttribute('data-on');if(n)n.setAttribute('data-on','');on=n}}
requestAnimationFrame(loop)}})();
s.forEach(function(e,i){{e.onclick=function(){{a.currentTime=t[i];a.play()}}}});
</script></html>"""
    path = mp3.with_suffix(".html")
    path.write_text(page, encoding="utf-8")
    return path


def join(chapter, made):
    audio, text, times, offset = [], "", [], 0.0
    for number, (mp3, chars, starts) in enumerate(made):
        block = frames(mp3.read_bytes())
        if number == 0:  # a pause between the title and the text
            header = block[0][:2] + bytes([block[0][2] & 0xFD]) + block[0][3:4]
            length = 144 * 128 * 1000 // 44100
            block = block + [header + bytes(length - 4)] * TITLE_GAP
        audio.extend(block)
        text += chars
        times += [round(offset + t, 2) for t in starts]
        offset += len(block) * 1152 / 44100
    out = ROOT / "src/audio"
    backup = CACHE / stem(chapter) / "replaced"
    backup.mkdir(parents=True, exist_ok=True)
    for name in (f"{stem(chapter)}.mp3", f"{stem(chapter)}.json"):
        if (out / name).exists() and not (backup / name).exists():
            shutil.copy2(out / name, backup / name)
    (out / f"{stem(chapter)}.mp3").write_bytes(b"".join(audio))
    (out / f"{stem(chapter)}.json").write_text(
        json.dumps({"text": text, "times": times}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    print(f"{stem(chapter)}: {len(text)} characters, {offset / 60:.1f} minutes, written to {out}")


def main():
    parser = argparse.ArgumentParser(description="Sutra audio from ElevenLabs.")
    parser.add_argument(
        "chapter",
        type=lambda value: value if value == VERSE else int(value),
        help=f'a chapter number, or "{VERSE}" for the closing verse',
    )
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--part", type=int, help="make one part (uses credits)")
    choice.add_argument("--all", action="store_true", help="make missing parts and join them")
    options = parser.parse_args()

    # Part 0 is the title, so that the text keeps its part numbers.
    parts = [title(options.chapter)] + split_parts(paragraphs(options.chapter))

    if options.part is not None:
        if not 0 <= options.part < len(parts):
            sys.exit(f"Choose a part from 0 to {len(parts) - 1}")
        text = parts[options.part]
        mp3, _, times = make_part(options.chapter, options.part, text)
        print(f"preview: {preview(mp3, text, times)}")
    elif options.all:
        join(options.chapter, [make_part(options.chapter, n, text) for n, text in enumerate(parts)])
    else:
        to_make = 0
        for n, text in enumerate(parts):
            made = all(path.exists() for path in part_paths(options.chapter, n, text))
            to_make += 0 if made else len(text)
            print(f"part {n:2d}: {len(text):4d} characters{'  (made)' if made else ''}  {text[:12]}")
        print(f"{len(parts)} parts, {sum(map(len, parts))} characters, {to_make} still to make")


if __name__ == "__main__":
    main()
