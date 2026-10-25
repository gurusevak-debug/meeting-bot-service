"""Guard tests: the caption -> LLM -> TTS path and the STT fallback are gone for good.

LiveKit is the only voice path (Req 1.1, 1.3, 1.4, 1.10, 2.10). These tests read source files
and the import system only; they need no database and no network. Paths are resolved from this
file, so the result does not depend on the current working directory.
"""

from __future__ import annotations

import importlib.util
import io
import re
import tokenize
from pathlib import Path

from django.test import SimpleTestCase

THIS_FILE = Path(__file__).resolve()
BOTS_DIR = THIS_FILE.parent
PROJECT_DIR = BOTS_DIR.parent  # meet_bot/ (holds manage.py)
REPO_ROOT = PROJECT_DIR.parent
SETTINGS_FILE = PROJECT_DIR / "meet_bot" / "settings.py"
REQUIREMENTS_FILE = REPO_ROOT / "requirements.txt"

REMOVED_MODULES = (
    "bots.ai",
    "bots.tts",
    "bots.stt",
    "bots.bot_controller.ai_responder",
    "bots.bot_controller.turn_taking",
)

# Absolute and relative spellings of the removed modules, plus the AIResponder class name.
REMOVED_REFERENCE_PATTERNS = (
    re.compile(r"\bbots\.(?:ai|tts|stt)\b"),
    re.compile(r"\bfrom\s+\.\.(?:ai|tts|stt)\b"),
    re.compile(r"\bfrom\s+bots\s+import\s+[^\n]*\b(?:ai|tts|stt)\b"),
    re.compile(r"\.(?:ai_responder|turn_taking)\b"),
    re.compile(r"\bfrom\s+\.\s+import\s+[^\n]*\b(?:ai_responder|turn_taking)\b"),
    re.compile(r"\bAIResponder\b"),
)

# Req 1.3 settings plus the STT settings from the design's removal inventory.
REMOVED_SETTINGS = (
    "VOICE_MODE",
    "AI_RESPONSE_PROVIDER",
    "TTS_PROVIDER",
    "TTS_FALLBACK_PROVIDERS",
    "TURN_SILENCE_SECONDS",
    "DEEPGRAM_API_KEY",
    "DEEPGRAM_TTS_MODEL",
    "DEEPGRAM_STT_MODEL",
    "STT_PROVIDER",
    "WHISPER_MODEL",
    "STT_CHUNK_SECONDS",
    "CYGNUS_BASE_URL",
    "CYGNUS_WORKFLOW",
    "CYGNUS_AUTH_TOKEN",
    "CYGNUS_COOKIE",
    "CYGNUS_MOBILE_NUMBER",
)
REMOVED_SETTING_PREFIXES = ("GEMINI_", "OPENAI_")
KEPT_SETTINGS = ("CYGNUS_API_URL", "CYGNUS_API_KEY")

REQUIRED_PINS = ("livekit==1.1.14", "livekit-api==1.2.0", "numpy==2.2.6")


def _is_importable(name: str) -> bool:
    """True when the import system can locate ``name`` (without executing it)."""
    try:
        return importlib.util.find_spec(name) is not None
    except ImportError:
        return False


def _python_files_to_scan() -> list[Path]:
    files = []
    for path in PROJECT_DIR.rglob("*.py"):
        parts = path.relative_to(PROJECT_DIR).parts
        if "__pycache__" in parts or "migrations" in parts:
            continue
        if path.resolve() == THIS_FILE:
            continue
        files.append(path)
    return sorted(files)


def _source_without_comments(path: Path) -> str:
    """Code of ``path`` with comments dropped, so a historical note cannot trip the guard."""
    source = path.read_text(encoding="utf-8")
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    kept = [tok for tok in tokens if tok.type != tokenize.COMMENT]
    return tokenize.untokenize(kept)


def _requirement_lines() -> list[str]:
    lines = []
    for raw in REQUIREMENTS_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            lines.append(line)
    return lines


def _package_name(requirement: str) -> str:
    name = re.split(r"[\[=<>!~;\s]", requirement, maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", name).lower()


class RemovedModulesTests(SimpleTestCase):
    def test_removed_modules_are_not_importable(self) -> None:
        still_importable = [name for name in REMOVED_MODULES if _is_importable(name)]
        self.assertEqual(still_importable, [], "legacy voice modules must be deleted")

    def test_no_source_references_removed_modules_or_ai_responder(self) -> None:
        offenders = []
        for path in _python_files_to_scan():
            text = path.read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), start=1):
                if any(pattern.search(line) for pattern in REMOVED_REFERENCE_PATTERNS):
                    rel = path.relative_to(PROJECT_DIR)
                    offenders.append(f"{rel}:{number}: {line.strip()}")
        self.assertEqual(offenders, [], "references to removed voice code remain")


class RemovedSettingsTests(SimpleTestCase):
    def setUp(self) -> None:
        self.code = _source_without_comments(SETTINGS_FILE)

    def test_settings_define_no_removed_voice_settings(self) -> None:
        found = [
            name for name in REMOVED_SETTINGS if re.search(rf"\b{name}\b", self.code)
        ]
        for prefix in REMOVED_SETTING_PREFIXES:
            found += sorted(set(re.findall(rf"\b{prefix}\w+", self.code)))
        self.assertEqual(found, [], "removed settings are still defined or read")

    def test_settings_keep_cygnus_token_endpoint_settings(self) -> None:
        for name in KEPT_SETTINGS:
            self.assertRegex(self.code, rf"\b{name}\b\s*=", f"{name} must stay defined")


class RequirementsPinsTests(SimpleTestCase):
    def setUp(self) -> None:
        self.lines = _requirement_lines()

    def test_every_requirement_is_pinned_exactly(self) -> None:
        unpinned = [line for line in self.lines if "==" not in line]
        self.assertEqual(unpinned, [])

    def test_livekit_packages_are_pinned_to_cygnus_versions(self) -> None:
        for pin in REQUIRED_PINS:
            self.assertIn(pin, self.lines)

    def test_google_genai_is_not_a_dependency(self) -> None:
        names = [_package_name(line) for line in self.lines]
        self.assertNotIn("google-genai", names)


DOC_FILES = (REPO_ROOT / "README.md", REPO_ROOT / "AGENTS.md", REPO_ROOT / ".env.example")
ENV_EXAMPLE_FILE = REPO_ROOT / ".env.example"
SUPERSEDED_DOC = REPO_ROOT / "MEETBOT-LIVEKIT-INTEGRATION.md"
LIVEKIT_SECTION_HEADER = "# ---- LiveKit voice (Cygnus agent) ----"
LIVEKIT_SECTION_KEYS = (
    "TOKEN_MODE",
    "LIVEKIT_URL",
    "LIVEKIT_API_KEY",
    "LIVEKIT_API_SECRET",
    "CYGNUS_API_URL",
    "CYGNUS_API_KEY",
    "VOICE_INTEGRATION_ID",
    "LIVEKIT_EXCLUDED_TRACKS",
    "LIVEKIT_PLAYBACK_LATENCY_MS",
    "LIVEKIT_SET_CALL_ACTIVE",
)
# Word-bounded, so the kept CYGNUS_API_URL / CYGNUS_API_KEY never match.
REMOVED_DOC_PATTERNS = tuple(
    re.compile(rf"\b{name}\b") for name in (*REMOVED_SETTINGS, "AIResponder")
) + tuple(
    re.compile(rf"\b{prefix}\w+") for prefix in (*REMOVED_SETTING_PREFIXES, "DEEPGRAM_")
)
ENV_KEY_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=")


def _livekit_section_lines(text: str) -> list[str]:
    """Lines after the LiveKit header up to the next ``# ----`` header or EOF."""
    lines = text.splitlines()
    start = lines.index(LIVEKIT_SECTION_HEADER) + 1
    section = []
    for line in lines[start:]:
        if line.startswith("# ----"):
            break
        section.append(line)
    return section


class DocGuardTests(SimpleTestCase):
    """Req 10.8, 10.9, 10.11: the docs describe only the LiveKit voice path."""

    def test_docs_mention_no_removed_voice_settings_or_ai_responder(self) -> None:
        offenders = []
        for path in DOC_FILES:
            text = path.read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), start=1):
                if any(pattern.search(line) for pattern in REMOVED_DOC_PATTERNS):
                    offenders.append(f"{path.name}:{number}: {line.strip()}")
        self.assertEqual(offenders, [], "docs still reference the removed voice path")

    def test_env_example_has_exactly_one_livekit_section(self) -> None:
        lines = ENV_EXAMPLE_FILE.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines.count(LIVEKIT_SECTION_HEADER), 1)

    def test_env_example_livekit_section_lists_exactly_the_voice_keys(self) -> None:
        section = _livekit_section_lines(ENV_EXAMPLE_FILE.read_text(encoding="utf-8"))
        keys = [m.group(1) for line in section if (m := ENV_KEY_LINE.match(line))]
        self.assertCountEqual(keys, LIVEKIT_SECTION_KEYS)
        self.assertEqual(len(keys), len(set(keys)), "each key must appear once")

    def test_superseded_doc_starts_with_notice(self) -> None:
        text = SUPERSEDED_DOC.read_text(encoding="utf-8")
        paragraphs = [block for block in re.split(r"\n\s*\n", text) if block.strip()]
        first = paragraphs[0]
        self.assertIn("superseded", first.lower())
        self.assertIn("docs/livekit-integration/", first)
        self.assertIn(".kiro/specs/livekit-only-voice/", first)
