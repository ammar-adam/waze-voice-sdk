"""Synthesis backend selection and the skip-it-entirely path.

Synthesis is the one step with a heavy optional dependency, so what happens when
it is *not* installed matters as much as what happens when it is. None of these
tests require a backend to be present.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fixtures

from waze_voice import config as config_module
from waze_voice import console, media, paths
from waze_voice import phrases as phrases_module
from waze_voice.steps import synth

HAVE_FFMPEG = media.find_tool("ffmpeg") is not None and media.find_tool("ffprobe") is not None


class BackendAvailabilityTests(unittest.TestCase):
    def test_chatterbox_is_the_default(self) -> None:
        self.assertEqual(config_module.PipelineConfig().synth.backend, "chatterbox")
        self.assertEqual(config_module.load().synth.backend, "chatterbox")

    def test_unknown_backend_is_reported(self) -> None:
        available, reason = synth.is_available("telepathy")
        self.assertFalse(available)
        self.assertIn("telepathy", reason)

    def test_missing_chatterbox_gives_install_instructions(self) -> None:
        with mock.patch.object(synth, "_module_present", return_value=False):
            available, reason = synth.is_available("chatterbox")
        self.assertFalse(available)
        self.assertIn("requirements-tts.txt", reason)

    def test_missing_coqui_names_the_right_package(self) -> None:
        """The archived `TTS` package and the maintained `coqui-tts` fork differ."""
        with mock.patch.object(synth, "_module_present", return_value=False):
            available, reason = synth.is_available("xtts")
        self.assertFalse(available)
        self.assertIn("coqui-tts", reason)

    def test_available_when_modules_present(self) -> None:
        with mock.patch.object(synth, "_module_present", return_value=True):
            self.assertEqual(synth.is_available("chatterbox"), (True, ""))
            self.assertEqual(synth.is_available("xtts"), (True, ""))

    def test_load_backend_rejects_unknown(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            synth.load_backend(config_module.PipelineConfig(), "telepathy")
        self.assertIn("telepathy", str(caught.exception))

    def test_every_advertised_variant_has_a_loader(self) -> None:
        self.assertEqual(set(synth.CHATTERBOX_MODELS), set(synth._CHATTERBOX_VARIANTS))


class SignatureProbeTests(unittest.TestCase):
    """Chatterbox's README and its shipped API have already disagreed once.

    0.1.7 documents `from_pretrained(device=..., nano=True)` and a `t3_model`
    argument, and accepts neither. Loading is signature-driven so that drift
    produces a clear message rather than a TypeError from inside the library.
    """

    def test_accepted_kwargs_reads_a_signature(self) -> None:
        def example(device, nano=False):
            return None

        self.assertEqual(synth._accepted_kwargs(example), {"device", "nano"})

    def test_var_keyword_means_anything_goes(self) -> None:
        def permissive(device, **kwargs):
            return None

        self.assertEqual(synth._accepted_kwargs(permissive), set())

    def test_unsupported_variant_names_the_problem(self) -> None:
        import sys
        import types

        class FakeTurbo:
            sr = 24000

            @classmethod
            def from_pretrained(cls, device):  # no `nano` parameter
                return cls()

            def generate(self, text, audio_prompt_path=None):
                return None

        module = types.ModuleType("chatterbox.tts_turbo")
        module.ChatterboxTurboTTS = FakeTurbo  # type: ignore[attr-defined]

        config = config_module.PipelineConfig(synth=config_module.SynthConfig(model="nano"))
        stubs = {"chatterbox.tts_turbo": module, "torchaudio": types.ModuleType("torchaudio")}
        with mock.patch.dict(sys.modules, stubs), self.assertRaises(SystemExit) as caught:
            synth._load_chatterbox(config)

        message = str(caught.exception)
        self.assertIn("nano", message)
        self.assertIn("--model turbo", message)

    def test_unknown_generate_option_is_rejected_up_front(self) -> None:
        import sys
        import types

        class FakeTurbo:
            sr = 24000

            @classmethod
            def from_pretrained(cls, device):
                return cls()

            def generate(self, text, audio_prompt_path=None, exaggeration=0.0):
                return None

        module = types.ModuleType("chatterbox.tts_turbo")
        module.ChatterboxTurboTTS = FakeTurbo  # type: ignore[attr-defined]

        config = config_module.PipelineConfig(
            synth=config_module.SynthConfig(model="turbo", generate_options={"emotion": 0.5})
        )
        stubs = {"chatterbox.tts_turbo": module, "torchaudio": types.ModuleType("torchaudio")}
        with mock.patch.dict(sys.modules, stubs), self.assertRaises(SystemExit) as caught:
            synth._load_chatterbox(config)

        message = str(caught.exception)
        self.assertIn("emotion", message)
        self.assertIn("exaggeration", message, "the error should list what is supported")


class ConsentGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_gate_blocks_without_acknowledgement(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            synth.check_consent(accepted=False, repo_root=self.root)
        self.assertIn("--accept-voice-terms", str(caught.exception))

    def test_receipt_is_written_once_and_then_honoured(self) -> None:
        synth.check_consent(accepted=True, repo_root=self.root)
        receipt = self.root / synth.CONSENT_RECEIPT
        self.assertTrue(receipt.is_file())
        # A later run without the flag passes because the receipt exists.
        synth.check_consent(accepted=False, repo_root=self.root)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is required")
class DegradationTests(unittest.TestCase):
    """The pipeline must stay useful with no synthesis backend installed."""

    def setUp(self) -> None:
        console.set_quiet(True)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.previous = os.environ.get(paths.AUDIO_ROOT_ENV)
        os.environ[paths.AUDIO_ROOT_ENV] = str(self.root / "audio")
        paths.ensure_dirs()

        self.config = config_module.PipelineConfig()
        self.phrases_path = fixtures.make_phrases_json(self.root / "phrases.json")
        source = fixtures.make_source_media(self.root / "episode.wav")
        self.sources_path = fixtures.make_sources_csv(self.root / "sources.csv", source)

    def tearDown(self) -> None:
        if self.previous is None:
            os.environ.pop(paths.AUDIO_ROOT_ENV, None)
        else:
            os.environ[paths.AUDIO_ROOT_ENV] = self.previous
        console.set_quiet(False)
        self.tmp.cleanup()

    def test_dry_run_lists_gaps_without_a_backend(self) -> None:
        with mock.patch.object(synth, "_module_present", return_value=False):
            result = synth.run(
                config=self.config,
                phrases_path=self.phrases_path,
                dry_run=True,
            )
        # The fixture's one core phrase with no source row.
        self.assertIn(fixtures.MISSING_PHRASE[0], result.gaps)
        self.assertEqual(result.synthesized, [])

    def test_missing_backend_exits_with_guidance_not_a_traceback(self) -> None:
        with (
            mock.patch.object(synth, "_module_present", return_value=False),
            self.assertRaises(SystemExit) as caught,
        ):
            synth.run(
                config=self.config,
                phrases_path=self.phrases_path,
                accept_voice_terms=True,
            )
        message = str(caught.exception)
        self.assertIn("not installed", message)
        self.assertIn("requirements-tts.txt", message)

    def test_full_run_completes_and_exports_without_a_backend(self) -> None:
        """The headline degradation guarantee, end to end."""
        from waze_voice import cli
        from waze_voice.steps import export

        with mock.patch.object(synth, "_module_present", return_value=False):
            code = cli.main(
                [
                    "run",
                    "--sources",
                    str(self.sources_path),
                    "--phrases",
                    str(self.phrases_path),
                    "--allow-missing",
                    "--quiet",
                ]
            )

        self.assertEqual(code, 0, "a missing synthesis backend must not fail the run")

        export_dir = paths.export_dir()
        self.assertTrue((export_dir / export.CHECKLIST_NAME).is_file())
        clips = list((export_dir / export.PACK_DIRNAME).glob("*.mp3"))
        self.assertEqual(len(clips), len(fixtures.SEGMENTS))

        # The phrase synthesis would have filled is handed to the user instead.
        checklist = (export_dir / export.CHECKLIST_NAME).read_text(encoding="utf-8")
        self.assertIn("Missing, and worth fixing", checklist)
        self.assertIn(fixtures.MISSING_PHRASE[1], checklist)

    def _run_to_synth(self, *flags: str) -> mock.Mock:
        """Run the pipeline up to synthesis; returns the availability probe."""
        from waze_voice import cli

        command = ["run", "--sources", str(self.sources_path), "--phrases", str(self.phrases_path)]
        with mock.patch.object(synth, "is_available", return_value=(False, "stubbed")) as probe:
            code = cli.main([*command, "--to", "synth", "--quiet", *flags])
        self.assertEqual(code, 0)
        return probe

    def test_no_tts_flag_skips_without_probing(self) -> None:
        self._run_to_synth("--no-tts").assert_not_called()

    def test_synthesis_is_probed_without_the_flag(self) -> None:
        """The control: the test above proves nothing if this range never
        reaches the synth step."""
        self._run_to_synth().assert_called_once()

    def test_run_says_that_it_ignores_a_preset(self) -> None:
        with mock.patch.object(console, "warn") as warned:
            self._run_to_synth("--no-tts", "--preset", "eeyore")
        said = " ".join(str(call.args[0]) for call in warned.call_args_list)
        self.assertIn("quickstart --preset eeyore", said)

    def test_a_missing_api_key_does_not_suggest_installing_a_model(self) -> None:
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            self.assertRaises(SystemExit) as caught,
        ):
            os.environ.pop("OPENAI_API_KEY", None)
            synth.run(
                config=self.config,
                phrases_path=self.phrases_path,
                backend="openai",
                accept_voice_terms=True,
            )
        message = str(caught.exception)
        self.assertIn("OPENAI_API_KEY", message)
        self.assertNotIn("requirements-tts.txt", message)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is required")
class ForceRegeneratesTests(unittest.TestCase):
    """--force has to mean regenerate, including on a pack with no gaps.

    This is the bug that shipped seven voice packs with a day-old script. The
    preset was rewritten, the build ran with --force, synthesis reported "no
    gaps to fill" and returned, and export repackaged the previous clips into
    files with fresh timestamps. Every check downstream passed, because the
    audio was real, correctly named and the right length. It was only audible.
    """

    def setUp(self) -> None:
        console.set_quiet(True)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.previous = os.environ.get(paths.AUDIO_ROOT_ENV)
        os.environ[paths.AUDIO_ROOT_ENV] = str(self.root / "audio")
        paths.ensure_dirs()
        self.config = config_module.PipelineConfig()
        self.phrases_path = fixtures.make_phrases_json(self.root / "phrases.json")

        # A pack with audio for every phrase: find_gaps returns nothing.
        for phrase in phrases_module.load(self.phrases_path):
            (paths.synthesized_dir() / f"{phrase.id}.wav").write_bytes(b"RIFF-stale")

    def tearDown(self) -> None:
        if self.previous is None:
            os.environ.pop(paths.AUDIO_ROOT_ENV, None)
        else:
            os.environ[paths.AUDIO_ROOT_ENV] = self.previous
        console.set_quiet(False)
        self.tmp.cleanup()

    def _gaps(self, **kwargs) -> list[str]:
        with mock.patch.object(synth, "_module_present", return_value=False):
            result = synth.run(
                config=self.config,
                phrases_path=self.phrases_path,
                dry_run=True,
                **kwargs,
            )
        return result.gaps

    def test_without_force_a_complete_pack_has_no_work(self) -> None:
        self.assertEqual(self._gaps(), [])

    def test_force_selects_every_phrase_even_with_no_gaps(self) -> None:
        gaps = self._gaps(force=True)
        self.assertTrue(gaps, "--force on a complete pack must still regenerate")

    def test_force_without_only_is_not_a_no_op(self) -> None:
        """The exact shape of the bug: force was honoured only alongside
        `only`, so `--force` by itself quietly did nothing."""
        self.assertEqual(self._gaps(force=True, only=["turn_left"]), ["turn_left"])
        self.assertGreater(
            len(self._gaps(force=True)),
            0,
            "force without only regenerated nothing",
        )

    def test_force_still_respects_the_optional_filter(self) -> None:
        """Regenerating everything must not quietly widen the pack."""
        required = {p.id for p in phrases_module.load(self.phrases_path) if p.required}
        self.assertTrue(set(self._gaps(force=True)) <= required)
        self.assertTrue(
            len(self._gaps(force=True, include_optional=True)) >= len(self._gaps(force=True))
        )


class DatasetTests(unittest.TestCase):
    def test_clips_come_from_the_folder_that_was_named(self) -> None:
        """--source-dir only ever reached the error message; the clips always
        came from the default folder."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            phrases_path = fixtures.make_phrases_json(root / "phrases.json")
            default, custom = root / "audio" / "processed", root / "mine"
            for folder, payload in ((default, b"default"), (custom, b"custom")):
                folder.mkdir(parents=True)
                (folder / "turn_left__take2.wav").write_bytes(payload)

            for source, expected in ((custom, b"custom"), (None, b"default")):
                with (
                    self.subTest(source=source),
                    mock.patch.dict(os.environ, {paths.AUDIO_ROOT_ENV: str(root / "audio")}),
                ):
                    out = synth.prepare_dataset(
                        phrases_path=phrases_path,
                        source_dir=source,
                        destination=root / f"out-{expected.decode()}",
                    )
                    clip = out / "wavs" / "turn_left__take2.wav"
                    self.assertEqual(clip.read_bytes(), expected)


class ReferenceAudioTests(unittest.TestCase):
    def setUp(self) -> None:
        console.set_quiet(True)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.processed = self.root / "processed"
        self.processed.mkdir()

    def tearDown(self) -> None:
        console.set_quiet(False)
        self.tmp.cleanup()

    def test_reference_is_one_continuous_file_of_the_longest_clips(self) -> None:
        for index, seconds in enumerate((1.0, 3.0, 2.0), start=1):
            media.run_ffmpeg(
                [
                    "-f",
                    "lavfi",
                    "-i",
                    f"sine=frequency={200 + index * 60}:duration={seconds}:sample_rate=44100",
                    "-ac",
                    "1",
                    str(self.processed / f"clip{index}.wav"),
                ]
            )

        destination = self.root / "reference.wav"
        synth.build_reference(
            config=config_module.PipelineConfig(),
            source_dir=self.processed,
            destination=destination,
        )

        self.assertTrue(destination.is_file())
        # 6 s of clips plus the inter-clip gaps, in one file.
        self.assertGreater(media.duration_seconds(destination), 6.0)

    def test_missing_clips_gives_an_actionable_error(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            synth.build_reference(
                config=config_module.PipelineConfig(),
                source_dir=self.processed,
                destination=self.root / "reference.wav",
            )
        self.assertIn("extract and clean", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
