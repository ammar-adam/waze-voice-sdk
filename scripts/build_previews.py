"""Cut the site's three preview clips per character from packs that exist.

No API calls. A preview that costs a request per tap is a bill that scales with
virality, and these are the same files a driver hears, which is the honest
thing to preview anyway.

Each preview is one of the pack's own files, copied unchanged.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from waze_voice import media, phrases, presets  # noqa: E402

OUT = REPO / "site" / "audio"
VOICES = REPO / "site" / "voices.json"

# The greeting leads, not a turn: the prompts heard at every junction are
# plain by design (docs/presets.md), so they are the least characterful thing
# a voice says and the worst thing to audition it on.
CLIPS = [
    ("start", "start_drive_1"),
    ("reroute", "reroute_chime"),
    ("arrive", "arrived"),
]

MIN_SECONDS = 0.8
MAX_SECONDS = 8.0
SILENT_LUFS = -60.0


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    voices = json.loads(VOICES.read_text(encoding="utf-8"))["voices"]
    filenames = {p.id: p.waze_filename for p in phrases.load()}
    problems: list[str] = []
    said_by: dict[str, dict[str, str]] = {}

    print(f"{'character':16} {'clip':9} {'secs':>5} {'LUFS':>7}  says")
    for voice in voices:
        slug = voice["slug"]
        pack = REPO / "packs" / voice["preset"] / "audio" / "export" / "pack"
        preset = presets.load(voice["preset"])
        for label, phrase_id in CLIPS:
            source = pack / filenames[phrase_id]
            if not source.is_file():
                problems.append(f"{slug}/{label}: source clip missing")
                continue
            dest = OUT / f"{slug}-{label}.mp3"
            shutil.copyfile(source, dest)

            secs = media.duration_seconds(dest)
            try:
                lufs = media.measure_loudness(
                    dest, target_lufs=-16.0, true_peak_db=-1.5, loudness_range=11.0
                ).integrated_lufs
            except media.MediaError:
                lufs = -99.0
            said = preset.lines[phrase_id]
            said_by.setdefault(slug, {})[label] = said
            print(f"{slug:16} {label:9} {secs:5.1f} {lufs:7.1f}  {said[:44]}")

            if lufs <= SILENT_LUFS:
                problems.append(f"{slug}/{label}: silent ({lufs:.0f} LUFS)")
            if not MIN_SECONDS <= secs <= MAX_SECONDS:
                problems.append(f"{slug}/{label}: {secs:.1f}s outside {MIN_SECONDS}-{MAX_SECONDS}s")

    # The words under each playing clip come from here, so the page shows what
    # the pack says rather than what someone remembers it saying.
    (OUT / "lines.json").write_text(
        json.dumps(said_by, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    total = sum(len(CLIPS) for _ in voices)
    print(f"\n{total} clips in {OUT.relative_to(REPO).as_posix()}/")
    if problems:
        print("\nPROBLEMS:")
        for line in problems:
            print(f"  {line}")
        return 1
    print("all clips present, audible, and sensibly sized")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
