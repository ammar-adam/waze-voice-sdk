"""Step 6: build a pack Waze will actually accept.

The creation device and the consumption device are decoupled. Waze stores custom
voice packs server-side and hands out a share link; opening that link on a phone
pulls the pack down. So a pack can be built on a PC from MP3 files and never
touch the in-app recorder.

Two things decide whether that works, and both fail quietly:

**Exact filenames.** Waze matches on filename. Anything not on its list is
ignored without complaint, so a near-miss produces a pack that is silently
missing that prompt.

**The aggregate size budget.** Roughly 0.8 MB across every MP3 in the pack.
Exceeding it is rejected server-side, which surfaces as a share button that greys
out after saving, or a link that downloads and then plays silence. Neither says
"too big". So this step measures the finished pack against the budget and says so
before the user attempts an upload.

Sources for both: https://github.com/pipeeeeees/waze-voicepack-links
(``mp3_upload/``), and that repository's discussion #31.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .. import budget as budget_module
from .. import console, media, paths, wazepack
from .. import manifest as manifest_module
from .. import phrases as phrases_module
from .. import presets as presets_module
from ..config import PipelineConfig

PACK_DIRNAME = "pack"
CHECKLIST_NAME = "UPLOAD_CHECKLIST.md"
GUIDE_NAME = "HOW-TO-UPLOAD.md"
MANIFEST_NAME = "pack-manifest.json"
README_NAME = "README.md"

# How many encode-measure-reduce passes before giving up. Each pass removes one
# ladder rung from one clip, so this is generous.
MAX_CORRECTION_PASSES = 40


@dataclass
class PackFile:
    slot: wazepack.WazeSlot
    phrase: phrases_module.Phrase
    source: Path
    destination: Path
    allocation: budget_module.Allocation
    # Read from the build manifest, not from the phrase's status: normalization
    # rewrites every status to "final", so by export time the inventory can no
    # longer tell a synthesized clip from a cut one.
    origin: str = ""

    @property
    def bytes(self) -> int:
        return self.allocation.bytes

    @property
    def is_synthesized(self) -> bool:
        return self.origin == manifest_module.ORIGIN_SYNTHESIZED

    @property
    def origin_label(self) -> str:
        return {
            manifest_module.ORIGIN_SYNTHESIZED: "synthesized",
            manifest_module.ORIGIN_EXTRACTED: "source media",
            manifest_module.ORIGIN_MANUAL: "manual",
        }.get(self.origin, "unknown")


@dataclass
class ExportResult:
    files: list[PackFile] = field(default_factory=list)
    plan: budget_module.AllocationPlan | None = None
    missing_core: list[phrases_module.Phrase] = field(default_factory=list)
    missing_optional: list[phrases_module.Phrase] = field(default_factory=list)
    dropped_for_budget: list[str] = field(default_factory=list)
    encode_failures: list[str] = field(default_factory=list)
    # Set when a preset was used: how far the measured pack drifted from what
    # the pre-flight estimate predicted.
    estimate_drift: float | None = None
    estimated_bytes: int = 0
    units: str = "both"
    preset: presets_module.Preset | None = None
    checklist: Path | None = None
    guide: Path | None = None
    pack_manifest: Path | None = None
    corrections: int = 0

    @property
    def total_bytes(self) -> int:
        return sum(item.bytes for item in self.files)

    @property
    def over_budget(self) -> bool:
        """Too close to the cap to ship, whether or not it technically fits.

        A pack at 97% may upload today and fail tomorrow when a prompt is
        re-recorded a beat slower. Waze reports neither case, so the build
        refuses both.
        """
        return self.plan is not None and self.plan.too_close_to_the_cap

    @property
    def tight(self) -> bool:
        """Past the target but under the fail threshold. Ships, with a warning."""
        return self.plan is not None and not self.plan.within_target and not self.over_budget

    @property
    def ok(self) -> bool:
        return not self.missing_core and not self.over_budget and not self.encode_failures


# --------------------------------------------------------------------------
# Gathering
# --------------------------------------------------------------------------


def _wanted_slots(units: str) -> list[wazepack.WazeSlot]:
    if units == "both":
        return list(wazepack.SLOTS)
    return list(wazepack.slots_for_units(units))


# Everything this step is allowed to delete when rebuilding an export. Anything
# else in the directory belongs to the user.
_OWNED_NAMES = frozenset(
    {
        PACK_DIRNAME,
        CHECKLIST_NAME,
        GUIDE_NAME,
        MANIFEST_NAME,
        README_NAME,
        ".gitkeep",
        "record-progress.json",
    }
)


def _clear(export_dir: Path, *, force: bool = False) -> None:
    """Empty a previous export, without touching anything we did not create.

    ``--export-dir`` is a user-supplied path, and this function deletes
    recursively. Wiping whatever it is pointed at would make a single typo
    (``--export-dir ~/Documents``) destructive, so unrecognised entries stop the
    run instead. ``force`` is the explicit opt-out.
    """
    if not export_dir.exists():
        export_dir.mkdir(parents=True, exist_ok=True)
        return

    if not export_dir.is_dir():
        raise SystemExit(f"Export path exists and is not a directory: {export_dir}")

    unexpected = sorted(path.name for path in export_dir.iterdir() if path.name not in _OWNED_NAMES)
    if unexpected and not force:
        listed = ", ".join(unexpected[:8]) + (" ..." if len(unexpected) > 8 else "")
        raise SystemExit(
            f"{export_dir} contains files this step did not create: {listed}\n"
            "Refusing to delete them. Point --export-dir at an empty or "
            "previously-exported directory, or pass --force to overwrite."
        )

    for path in export_dir.iterdir():
        if path.name == ".gitkeep":
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink()


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------


def _encode(item: PackFile) -> int:
    """Encode one clip at its allocated bitrate. Returns the size on disk."""
    media.render(
        item.source,
        item.destination,
        sample_rate=item.allocation.sample_rate,
        channels=1,
        codec="libmp3lame",
        bitrate=f"{item.allocation.bitrate_kbps}k",
        # Waze reads these files by name; tags are pure overhead against a
        # budget measured in hundreds of kilobytes.
        extra_output_args=("-map_metadata", "-1", "-write_xing", "0", "-id3v2_version", "0"),
    )
    size = item.destination.stat().st_size
    item.allocation.actual_bytes = size
    return size


def _encode_all(files: list[PackFile], result: ExportResult) -> int:
    """Encode every clip, dropping any that ffmpeg cannot produce.

    One bad master file should cost you that prompt, not the whole pack. Every
    other step reports per-clip failures and carries on; this one used to let the
    error escape as a traceback.
    """
    total = 0
    survivors: list[PackFile] = []
    for item in files:
        try:
            total += _encode(item)
        except (media.MediaError, OSError) as error:
            console.error(f"{item.slot.filename}: could not encode ({error})")
            result.encode_failures.append(item.slot.filename)
            continue
        survivors.append(item)

    if result.encode_failures:
        failed = set(result.encode_failures)
        files[:] = survivors
        if result.plan is not None:
            result.plan.allocations = [
                a for a in result.plan.allocations if a.filename not in failed
            ]
    return total


def _correct_overshoot(
    files: list[PackFile],
    plan: budget_module.AllocationPlan,
    config: PipelineConfig,
) -> int:
    """Bring the measured pack under budget after encoding overshoot.

    Predicted size is bitrate times duration; the real file also carries frame
    headers and padding. That gap is small but it is always in the wrong
    direction, so the pack is measured and then walked down until it fits.
    """
    by_name = {item.allocation.filename: item for item in files}
    passes = 0

    while plan.total_bytes > plan.target_bytes and passes < MAX_CORRECTION_PASSES:
        reduced = budget_module.reduce_to_fit(plan, min_kbps=config.export.min_kbps)
        if reduced is None:
            break
        item = by_name.get(reduced.filename)
        if item is None:
            break
        try:
            _encode(item)
        except (media.MediaError, OSError) as error:
            console.error(f"{reduced.filename}: re-encode failed ({error})")
            break
        passes += 1

    return passes


# --------------------------------------------------------------------------
# Written output
# --------------------------------------------------------------------------


def _fmt_kb(value: int) -> str:
    return f"{value / 1000:.1f} kB"


def _voice_used(preset: presets_module.Preset, config: PipelineConfig) -> tuple[str, str, bool]:
    """The provider and voice that spoke this pack, and whether it is licensed.

    A preset can be built with another voice (``--provider``, ``--voice``), so
    its own voice is only the default. Only a public-domain preset on its own
    catalogue voice may claim a licensed voice that clones nobody; the
    in-copyright presets name community models that do the opposite.
    """
    provider, voice = preset.provider, preset.voice
    if config.synth.voice:
        provider, voice = config.synth.backend, config.synth.voice
    own = (provider, voice) == (preset.provider, preset.voice)
    return provider, voice, preset.rights.public_domain and own


def _checklist(result: ExportResult, config: PipelineConfig) -> str:
    plan = result.plan
    assert plan is not None

    lines = [
        "# Waze voice pack upload checklist",
        "",
        f"Generated {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        "",
    ]

    if result.preset is not None:
        preset = result.preset
        rights = preset.rights
        provider, voice, licensed = _voice_used(preset, config)
        if licensed:
            voice_lines = [
                f"- Generated from the licensed `{provider}` voice "
                f"`{voice}` with written delivery direction.",
                "- **Not a clone of any voice performance.**",
            ]
        else:
            voice_lines = [f"- Generated with the `{provider}` voice `{voice}`."]
        lines += [
            f"## Voice: {preset.label}",
            "",
            preset.description,
            "",
            f"- Source work: **{rights.attribution}**",
            f"- Rights status: **{rights.status}**",
            f"- Public domain basis: {rights.pd_basis}",
            *voice_lines,
            "",
            "### Covered",
            "",
            *[f"- {item}" for item in rights.covered],
            "",
            "### Not covered",
            "",
            *[f"- {item}" for item in rights.not_covered],
            "",
        ]

    lines += [
        "## Size budget",
        "",
        f"- Pack total: **{_fmt_kb(result.total_bytes)}** across {len(result.files)} file(s)",
        f"- Waze cap: {_fmt_kb(plan.budget_bytes)}",
        "- Sizes below are **measured from the encoded files**, not estimated.",
        f"- Utilisation: **{plan.utilisation * 100:.1f}%** "
        f"(target {plan.target_utilisation * 100:.0f}%, "
        f"fails above {plan.fail_above_utilisation * 100:.0f}%)",
        f"- Headroom: {_fmt_kb(plan.headroom_bytes)}",
        f"- Allocation strategy: `{plan.strategy}`",
        "",
    ]

    if result.over_budget:
        lines += [
            "> **Do not upload this pack.** It sits above the fail threshold, and",
            "> Waze rejects an oversized pack silently: the share button greys out",
            "> after saving, or the link downloads and plays nothing. Neither says",
            "> why. Shorten the longest clips, drop optional prompts, or export a",
            "> single unit system. See the size table below.",
            "",
        ]
    elif result.tight:
        lines += [
            "> This pack is above the target but under the fail threshold. It will",
            "> probably upload. A slightly slower re-record of any prompt might not,",
            "> so there is not much room to change anything.",
            "",
        ]
    else:
        lines += [
            "This pack has comfortable headroom under Waze's cap.",
            "",
        ]

    lines += [
        "## Upload",
        "",
        f"1. Read `{GUIDE_NAME}` first if you have not done this before.",
        f"2. Upload the contents of `{PACK_DIRNAME}/` using the community tool at",
        "   <https://github.com/pipeeeeees/waze-voicepack-links> (`mp3_upload/`).",
        "3. It returns a share link of the form `https://waze.com/ul?acvp=<UUID>`.",
        "4. Open that link on the phone you navigate with. Waze downloads the pack.",
        "5. Drive or simulate a route and confirm the prompts fire.",
        "",
        "Keep the UUID. The pack can be re-downloaded later from",
        "`https://voice-prompts-ipv6.waze.com/<UUID>.tar.gz`.",
        "",
        "## Files in this pack",
        "",
        "| Waze file | Phrase | Say | Length | kbps | Size | Source |",
        "| --------- | ------ | --- | ------ | ---- | ---- | ------ |",
    ]

    ordered = sorted(
        result.files, key=lambda item: wazepack.FILENAME_ORDER.get(item.slot.filename, 999)
    )
    for item in ordered:
        rate = f"{item.allocation.bitrate_kbps}"
        if item.allocation.sample_rate != budget_module.SAMPLE_RATE_FULL:
            rate += f" @{item.allocation.sample_rate // 1000}k"
        lines.append(
            f"| `{item.slot.filename}` | {item.phrase.label} | "
            f'"{item.phrase.speech_text}" | {item.allocation.duration:.2f}s | '
            f"{rate} | {_fmt_kb(item.bytes)} | {item.origin_label} |"
        )

    if result.missing_core:
        lines += [
            "",
            "## Missing, and worth fixing",
            "",
            "Waze accepts an incomplete pack and falls back to its default voice for",
            "anything absent, which is more jarring mid-drive than it sounds. These are",
            "the ones that matter:",
            "",
        ]
        for phrase in result.missing_core:
            lines.append(
                f'- [ ] `{phrase.waze_filename}` - {phrase.label} ("{phrase.speech_text}")'
            )

    if result.missing_optional:
        lines += ["", "## Missing, optional", ""]
        for phrase in result.missing_optional:
            lines.append(f"- `{phrase.waze_filename}` - {phrase.label}")

    synthetic = [item for item in result.files if item.is_synthesized]
    if synthetic:
        lines += [
            "",
            "## Synthesized prompts",
            "",
            "These were not in your source media and were generated to match your",
            "voice. Listen to each one before uploading: synthetic lines drift in pace",
            "and emphasis more than cut audio does.",
            "",
        ]
        for item in synthetic:
            lines.append(f"- {item.phrase.label} (`{item.slot.filename}`)")

    if result.dropped_for_budget:
        lines += [
            "",
            "## Dropped to fit the budget",
            "",
        ]
        for name in result.dropped_for_budget:
            lines.append(f"- `{name}`")

    if result.units != "both":
        lines += [
            "",
            f"## Single unit system: {result.units}",
            "",
            f"This pack carries only the {result.units} distance callouts. On a phone set",
            "to the other unit system, distance prompts fall back to the default Waze",
            "voice while everything else uses yours. Export with `--units both` to cover",
            "both, budget permitting.",
        ]

    lines.append("")
    return "\n".join(lines)


def _guide() -> str:
    return """# How to get this pack onto a phone

## The short version

Waze stores custom voice packs on its servers, not on the device. You build the
pack anywhere, upload it, get a share link, and open that link on the phone. The
in-app recorder is one way to create a pack; it is not the only way, and it is
not the one that preserves your audio quality.

## What is confirmed

- **The Waze mobile app is record-only.** There is no MP3 upload in the app, on
  either iOS or Android. Looking for one is a dead end.
- **Packs live server-side and travel as links.** The share link format is
  `https://waze.com/ul?acvp=<UUID>`. Opening it on a phone with Waze installed
  makes Waze fetch the pack.
- **Any pack can be downloaded as a tarball** from
  `https://voice-prompts-ipv6.waze.com/<UUID>.tar.gz`. Useful for backing up your
  own pack, and for inspecting how existing packs are built.
- **MP3 files can be uploaded** using the community tooling at
  <https://github.com/pipeeeeees/waze-voicepack-links>, in `mp3_upload/`. The
  advantage over the in-app recorder is that the recorder compresses heavily and
  captures through the phone microphone, whereas an uploaded file arrives intact.
- **There is a hard aggregate size limit** of roughly 0.8 MB across all MP3s in
  a pack.

## The size limit is the thing that will catch you

It is aggregate, not per-file, and Waze enforces it server-side without an error
message. Two symptoms:

- The share button greys out immediately after saving.
- The link works, the pack downloads, and every prompt plays silence, or plays
  the placeholder audio from whatever pack you started from.

This SDK sizes the pack for you and prints the total against the budget before
you upload, so neither symptom should be your first warning. If
`UPLOAD_CHECKLIST.md` says the pack is over budget, fix that before uploading.

Ways to claw back space, roughly in order of what costs you least:

1. Trim silence and dead air from the longest clips. The drive-start greetings
   are usually the worst offenders.
2. Drop `TickerPoints.mp3`, the reroute chime. It is the most omittable file in
   the pack.
3. Drop the roundabout ordinals you will never hear, `Fifth` through `Seventh`.
4. Export a single unit system with `--units metric` or `--units imperial`.
5. Lower `export.max_kbps` in `config/pipeline.json`.

## Uploading

```
python scripts/wvs.py export
```

Then follow the community tool's instructions, pointing it at the `pack/`
directory this step produced. The filenames are already exactly what Waze
expects, and the files are already inside the size budget.

You will get a UUID back. Keep it: it is the only handle on the pack.

**Treat the UUID as a secret.** Anyone who has it can download every MP3 in your
pack from the backup URL above. There is nothing else protecting it. That matters
most if you are filming a demo: a share sheet, an address bar, or a QR code on
screen publishes the pack, not just a video of it. See `docs/demo-video-plan.md`.

## Verify on a real device

Uploading successfully is not the same as the pack working. Confirm:

1. Open the share link on the phone. Waze should offer to add the voice.
2. Select it under `Settings > Voice and sound`.
3. Start a route and listen for a distance callout chained onto a maneuver.
   That single prompt exercises the two file sets most likely to be wrong.
4. If your phone is set to metric, confirm a metric route; if imperial, an
   imperial one. A pack missing one set is silent about it.

If something is wrong, `docs/waze-import-spike.md` is where findings go.

## The in-app recorder still exists

If you would rather not use third-party tooling, the recorder works:
`Settings > Voice and sound > Waze voice > Add a voice`. `scripts/record_assist.py`
walks the prompt list and plays each clip on a keypress so you can record them
into the microphone. Expect worse audio than uploading, because the recorder
compresses what it captures.
"""


def _readme(result: ExportResult, config: PipelineConfig) -> str:
    plan = result.plan
    assert plan is not None
    if result.preset is not None:
        preset = result.preset
        provider, voice, licensed = _voice_used(preset, config)
        if licensed:
            voice_line = (
                f"**{preset.label}** - an original interpretation of the character "
                f"as written in {preset.rights.attribution}, generated from the "
                f"licensed `{provider}` voice `{voice}` with "
                f"delivery direction. Not a clone of any performance. Full rights detail "
                f"is in {CHECKLIST_NAME}."
            )
        else:
            voice_line = (
                f"**{preset.label}** - after {preset.rights.attribution} "
                f"({preset.rights.status}), generated with the `{provider}` voice "
                f"`{voice}`. Read the rights detail in {CHECKLIST_NAME} before sharing."
            )
    else:
        voice_line = "Built from your own source media or chosen voice."
    return f"""# Voice pack export

Generated {datetime.now(timezone.utc).isoformat(timespec="seconds")} by waze-voice-sdk.

## Contents

- `{PACK_DIRNAME}/` - {len(result.files)} MP3(s), named exactly as Waze expects. This is
  the directory you upload.
- `{CHECKLIST_NAME}` - size report and per-file breakdown.
- `{GUIDE_NAME}` - **read first**: how packs actually get onto a phone.
- `{MANIFEST_NAME}` - machine-readable pack description.

## Size

{_fmt_kb(result.total_bytes)} of {_fmt_kb(plan.budget_bytes)} budget
({plan.utilisation * 100:.1f}%), allocated with the `{plan.strategy}` strategy.

## Voice

{voice_line}

## Rights

This folder may contain audio derived from your source media and voices
synthesized from it. Whether you may use, upload, or share it is your
responsibility. Uploading publishes it to Waze's servers behind a shareable
link. See `LEGAL.md` in the repository root.
"""


def _pack_manifest(result: ExportResult, config: PipelineConfig) -> dict:
    plan = result.plan
    assert plan is not None
    provider, voice, licensed = (
        _voice_used(result.preset, config) if result.preset is not None else ("", "", False)
    )
    return {
        "schema_version": 2,
        "generator": "waze-voice-sdk",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # Which pack built this. Several exports look identical otherwise, and
        # they all carry the same Waze filenames by design.
        "pack": paths.active_pack(),
        "units": result.units,
        "preset": (
            {
                "name": result.preset.name,
                "label": result.preset.label,
                "provider": provider,
                "voice": voice,
                # null when nobody can vouch for it, which is every voice other
                # than a public-domain preset's own licensed one.
                "cloned_performance": False if licensed else None,
                "rights": {
                    "status": result.preset.rights.status,
                    "source_work": result.preset.rights.source_work,
                    "author": result.preset.rights.author,
                    "year": result.preset.rights.year,
                    "pd_basis": result.preset.rights.pd_basis,
                    "covered": list(result.preset.rights.covered),
                    "not_covered": list(result.preset.rights.not_covered),
                },
            }
            if result.preset is not None
            else None
        ),
        "budget": {
            "limit_bytes": plan.budget_bytes,
            "total_bytes": result.total_bytes,
            "headroom_bytes": plan.headroom_bytes,
            "utilisation": round(plan.utilisation, 4),
            "target_utilisation": plan.target_utilisation,
            "fail_above_utilisation": plan.fail_above_utilisation,
            "verdict": plan.verdict,
            "within_budget": not result.over_budget,
            "measured": True,
            "estimate_drift": (
                round(result.estimate_drift, 4) if result.estimate_drift is not None else None
            ),
            "strategy": plan.strategy,
            "correction_passes": result.corrections,
        },
        "share_link_template": wazepack.SHARE_LINK_TEMPLATE,
        "backup_download_template": wazepack.BACKUP_DOWNLOAD_TEMPLATE,
        "clips": [
            {
                "waze_filename": item.slot.filename,
                "phrase_id": item.phrase.id,
                "label": item.phrase.label,
                "text": item.phrase.speech_text,
                "units": item.slot.units,
                "core": item.slot.core,
                "file": f"{PACK_DIRNAME}/{item.slot.filename}",
                "duration_seconds": round(item.allocation.duration, 3),
                "bitrate_kbps": item.allocation.bitrate_kbps,
                "sample_rate": item.allocation.sample_rate,
                "bytes": item.bytes,
                "weight": item.phrase.weight,
                "origin": item.origin_label,
            }
            for item in sorted(
                result.files,
                key=lambda entry: wazepack.FILENAME_ORDER.get(entry.slot.filename, 999),
            )
        ],
        "missing": [
            {
                "waze_filename": phrase.waze_filename,
                "phrase_id": phrase.id,
                "label": phrase.label,
                "core": phrase.required,
            }
            for phrase in [*result.missing_core, *result.missing_optional]
        ],
    }


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def run(
    *,
    config: PipelineConfig,
    phrases_path: Path | None = None,
    master_dir: Path | None = None,
    export_dir: Path | None = None,
    units: str | None = None,
    strategy: str | None = None,
    allow_missing: bool = False,
    force: bool = False,
    preset: presets_module.Preset | None = None,
) -> ExportResult:
    console.step("Export")

    # Explicit --units beats the preset, which beats the config default.
    units = units or (preset.units if preset is not None else None) or config.export.units
    if units not in ("both", wazepack.UNITS_METRIC, wazepack.UNITS_IMPERIAL):
        raise SystemExit(f"--units must be both, metric, or imperial; got {units!r}")

    strategy = strategy or config.export.strategy
    if strategy not in budget_module.STRATEGIES:
        raise SystemExit(
            f"Unknown strategy {strategy!r}. Choose one of: {', '.join(budget_module.STRATEGIES)}"
        )

    inventory = phrases_module.load(phrases_path)
    master_dir = master_dir or paths.master_dir()
    export_dir = export_dir or paths.export_dir()
    build = manifest_module.Manifest.load()

    result = ExportResult(units=units, preset=preset)

    wanted = {slot.filename: slot for slot in _wanted_slots(units)}
    by_waze = {phrase.waze_filename: phrase for phrase in inventory if phrase.in_waze_pack}

    unmapped = [phrase.id for phrase in inventory if not phrase.in_waze_pack]
    if unmapped:
        console.warn(
            f"{len(unmapped)} phrase(s) have no waze_filename and cannot be part of a "
            f"pack: {', '.join(sorted(unmapped)[:6])}" + (" ..." if len(unmapped) > 6 else "")
        )

    _clear(export_dir, force=force)
    pack_dir = export_dir / PACK_DIRNAME
    pack_dir.mkdir(parents=True, exist_ok=True)

    # -- gather what actually exists ---------------------------------------
    specs: list[budget_module.ClipSpec] = []
    pending: list[tuple[wazepack.WazeSlot, phrases_module.Phrase, Path]] = []

    for filename, slot in wanted.items():
        phrase = by_waze.get(filename)
        if phrase is None:
            continue
        source = master_dir / phrase.filename
        if not source.is_file():
            (result.missing_core if slot.core else result.missing_optional).append(phrase)
            continue

        try:
            duration = media.duration_seconds(source)
        except media.MediaError as error:
            console.error(f"{phrase.id}: could not probe {source.name} ({error})")
            (result.missing_core if slot.core else result.missing_optional).append(phrase)
            continue

        pending.append((slot, phrase, source))
        specs.append(
            budget_module.ClipSpec(
                filename=filename,
                source=source,
                duration=duration,
                weight=phrase.weight,
            )
        )

    if not specs:
        console.warn("No master clips map to Waze prompts. Run the normalize step first.")
        result.plan = budget_module.AllocationPlan(
            budget_bytes=config.export.budget_bytes, strategy=strategy
        )
        _write_docs(result, config, export_dir)
        return result

    # -- allocate ----------------------------------------------------------
    allocation_budget = max(
        0,
        int(config.export.budget_bytes * config.export.target_utilisation)
        - config.export.overhead_reserve_bytes,
    )
    plan = budget_module.allocate(
        specs,
        budget_bytes=allocation_budget,
        strategy=strategy,
        min_kbps=config.export.min_kbps,
        max_kbps=config.export.max_kbps,
        sample_rate_policy=config.export.sample_rate_policy,
    )
    # Measurement and reporting are against the real limit, not the reserved
    # figure, because the cap is the number Waze enforces.
    plan.budget_bytes = config.export.budget_bytes
    plan.target_utilisation = config.export.target_utilisation
    plan.fail_above_utilisation = config.export.fail_above_utilisation
    result.plan = plan

    for slot, phrase, source in pending:
        allocation = plan.get(slot.filename)
        if allocation is None:
            continue
        record = build.get(phrase.id)
        result.files.append(
            PackFile(
                slot=slot,
                phrase=phrase,
                source=source,
                destination=pack_dir / slot.filename,
                allocation=allocation,
                origin=record.origin if record else "",
            )
        )

    console.detail(
        f"Allocating {_fmt_kb(plan.budget_bytes)} across {len(result.files)} clip(s) "
        f"({plan.total_duration:.1f}s of audio) using the '{strategy}' strategy"
    )

    # -- encode, measure, correct -----------------------------------------
    _encode_all(result.files, result)
    result.corrections = _correct_overshoot(result.files, plan, config)
    if result.corrections:
        console.detail(
            f"Re-encoded {result.corrections} clip(s) a rung lower to absorb "
            "MP3 container overhead."
        )

    _compare_with_estimate(result, config)
    _report(result, plan)
    _write_docs(result, config, export_dir)

    if result.over_budget:
        if plan.fits:
            console.error(
                f"Pack is only {_fmt_kb(plan.headroom_bytes)} under Waze's budget, at "
                f"{plan.utilisation * 100:.1f}%. Above {plan.fail_above_utilisation * 100:.0f}% "
                "is too close to the cap to ship."
            )
        else:
            console.error(
                f"Pack is {_fmt_kb(-plan.headroom_bytes)} over Waze's budget. "
                "Uploading it will be rejected silently."
            )
        console.detail(f"See {GUIDE_NAME} for what to cut.")
    if result.encode_failures:
        console.bullets(
            "Clips that could not be encoded and are missing from the pack:",
            result.encode_failures,
        )
    if result.missing_core:
        console.bullets(
            "Missing prompts a pack really wants:",
            [f"{phrase.waze_filename}: {phrase.label}" for phrase in result.missing_core],
        )
        if not allow_missing:
            console.warn(
                "The pack was written without them. Pass --allow-missing to accept that "
                "and exit successfully."
            )

    return result


def _compare_with_estimate(result: ExportResult, config: PipelineConfig) -> None:
    """Measure what was built against what the pre-flight estimate promised.

    The estimate is a character count and an assumed speech rate. If a voice
    turns out to speak much slower than assumed, a pre-flight that said "fits"
    was wrong, and the person who trusted it should hear about it here rather
    than discover it on the next preset.
    """
    if result.preset is None or result.plan is None or not result.files:
        return

    inventory = phrases_module.load()
    padding = (config.trim.lead_in_ms + config.trim.lead_out_ms) / 1000.0
    estimates = presets_module.estimate_durations(result.preset, inventory, padding=padding)

    estimated_total = 0.0
    measured_total = 0.0
    for item in result.files:
        estimate = estimates.get(item.slot.filename)
        if estimate is None:
            continue
        estimated_total += estimate
        measured_total += item.allocation.duration

    if estimated_total <= 0:
        return

    result.estimate_drift = (measured_total - estimated_total) / estimated_total
    # What the pack would have weighed at the estimated durations, for context.
    if measured_total > 0:
        result.estimated_bytes = int(result.total_bytes * estimated_total / measured_total)


def _report(result: ExportResult, plan: budget_module.AllocationPlan) -> None:
    biggest = plan.in_size_order()[:5]
    rows = [
        (
            item.filename,
            f"{item.duration:.2f}s",
            f"{item.bitrate_kbps}k",
            f"{item.sample_rate // 1000}k",
            _fmt_kb(item.bytes),
        )
        for item in biggest
    ]
    console.info("")
    console.info("Largest files:")
    console.table(rows, headers=("File", "Length", "Rate", "SR", "Size"))

    console.info("")
    console.info(
        f"Pack total: {_fmt_kb(result.total_bytes)} of {_fmt_kb(plan.budget_bytes)} "
        f"({plan.utilisation * 100:.1f}% of Waze's cap)"
    )
    console.detail(
        f"target {plan.target_utilisation * 100:.0f}%  |  "
        f"fails above {plan.fail_above_utilisation * 100:.0f}%"
    )

    if plan.verdict == "over":
        console.error(
            f"TOO CLOSE TO THE CAP. Waze rejects an oversized pack silently: the "
            f"share button greys out, or the link plays nothing. Get under "
            f"{_fmt_kb(plan.target_bytes)}."
        )
    elif plan.verdict == "tight":
        console.warn(
            f"Above the {plan.target_utilisation * 100:.0f}% target but under the "
            f"fail threshold. This will probably upload; a slightly slower "
            f"re-record would not."
        )
    else:
        console.ok(f"Comfortable. {_fmt_kb(plan.headroom_bytes)} of headroom.")

    if result.estimate_drift is not None:
        drift = result.estimate_drift
        line = (
            f"Measured audio is {abs(drift) * 100:.0f}% "
            f"{'longer' if drift > 0 else 'shorter'} than the pre-flight estimate."
        )
        if abs(drift) > presets_module.ESTIMATE_TOLERANCE:
            console.warn(
                line + " The estimate assumes a generic speech rate; this voice differs "
                "enough that `wvs preflight` will read low for it."
            )
        else:
            console.detail(line + " Pre-flight was accurate.")

    for note in plan.notes:
        console.warn(note)


def _write_docs(result: ExportResult, config: PipelineConfig, export_dir: Path) -> None:
    checklist = export_dir / CHECKLIST_NAME
    checklist.write_text(_checklist(result, config), encoding="utf-8")
    result.checklist = checklist

    guide = export_dir / GUIDE_NAME
    guide.write_text(_guide(), encoding="utf-8")
    result.guide = guide

    pack_manifest = export_dir / MANIFEST_NAME
    pack_manifest.write_text(
        json.dumps(_pack_manifest(result, config), indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    result.pack_manifest = pack_manifest

    (export_dir / README_NAME).write_text(_readme(result, config), encoding="utf-8")

    console.detail(f"Pack:      {export_dir / PACK_DIRNAME}")
    console.detail(f"Checklist: {checklist.name}")
    console.detail(f"Read first: {guide.name}")
