"""Tests for the shortened paired.md, shipped references, templates, and init_pairing.py.

Run from the repo root:  python -B -m unittest tests.test_docs_and_init -v
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAIRED = ROOT / "paired.md"
SKILL_DIR = ROOT / "skills" / "paired-programming"
SKILL_MD = SKILL_DIR / "SKILL.md"
REFS_DIR = SKILL_DIR / "references"
TEMPLATES_DIR = ROOT / "templates"
INSTALLER = ROOT / "scripts" / "init_pairing.py"

# Normalized LF byte baselines at 1f604fb (git blob sizes), so Windows and Linux enforce the same cap.
SKILL_MAX_LF_BYTES = 7438
AGENTS_TEMPLATE_MAX_LINES = 12
AGENTS_TEMPLATE_MAX_LF_BYTES = 1369
CLAUDE_TEMPLATE_MAX_LINES = 7
CLAUDE_TEMPLATE_MAX_LF_BYTES = 837

# Every flag mailcache.py accepts at 1f604fb plus the frozen Stage 1-2/3 contract (spec section 12).
ALLOWED_MAILCACHE_FLAGS = frozenset(
    {
        "--cache-dir",
        # serve
        "--capacity-mb",
        "--flush-at",
        "--keep",
        "--max-message-kb",
        "--max-chat-kb",
        "--checkpoint-minutes",
        "--codec",
        "--level",
        "--skip-gitignore-check",
        "--no-keeper",
        # post
        "--from",
        "--to",
        "--fyi",
        "--type",
        "--subject",
        "--repo-state",
        "--read-through",
        "--expecting-reply",
        "--blocking",
        "--body",
        "--body-file",
        # watch / read / join
        "--agent",
        "--since",
        "--all-traffic",
        "--ids-only",
        "--headlines",
        "--id",
        "--last",
        "--once",
        "--replace",
        "--include-self",
        "--print-body",
        "--resume",
        # status / flush / stop / export / closed / keep
        "--json",
        "--user-confirmed",
        "--out",
        "--daemon-pid",
        "--wait-seconds",
        "--reason",
        "--memory",
        "--capacity",
        "--ask",
        "--hidden",
        "--tty",
        "--detach",
    }
)


def _lf_bytes(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8"))


def _shipped_markdown_files() -> list[Path]:
    files = [
        PAIRED,
        ROOT / "README.md",
        ROOT / "pairing-guide.md",
        ROOT / "CLAUDE.md",
        SKILL_MD,
        TEMPLATES_DIR / "AGENTS.md",
        TEMPLATES_DIR / "CLAUDE.md",
    ]
    files.extend(sorted(REFS_DIR.glob("*.md")))
    return files


def _mailcache_flags_in_text(text: str) -> list[str]:
    """Return every --flag occurring after `mailcache.py` on a line (including `\\` continuations)."""
    found: list[str] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        idx = line.find("mailcache.py")
        if idx < 0:
            i += 1
            continue
        chunk = line[idx + len("mailcache.py") :]
        while chunk.rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            chunk = chunk.rstrip()[:-1] + " " + lines[i]
        found.extend(re.findall(r"(?<![A-Za-z0-9_-])(--[a-z][a-z0-9-]*)", chunk))
        i += 1
    return found


class ProtocolDocs(unittest.TestCase):
    def test_paired_md_has_at_most_60_lines(self):
        lines = PAIRED.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 60, f"paired.md has {len(lines)} lines (limit 60)")

    def test_paired_md_keeps_every_section_number(self):
        lines = PAIRED.read_text(encoding="utf-8").splitlines()
        for num in range(1, 8):
            prefix = f"## {num}."
            matches = [ln for ln in lines if ln.startswith(prefix)]
            self.assertEqual(len(matches), 1, f"Expected exactly one heading starting with {prefix!r}, got {matches}")
        for sub in ("2.1", "2.2", "2.3", "2.4"):
            prefix = f"### {sub}"
            matches = [ln for ln in lines if ln.startswith(prefix)]
            self.assertEqual(len(matches), 1, f"Expected exactly one heading starting with {prefix!r}, got {matches}")

    def test_every_reference_file_paired_md_names_is_shipped(self):
        text = PAIRED.read_text(encoding="utf-8")
        named = sorted(set(re.findall(r"references/([a-z0-9_-]+\.md)", text)))
        self.assertGreaterEqual(len(named), 6, f"Expected at least 6 topic references named in paired.md, got {named}")
        for name in named:
            with self.subTest(reference=name):
                path = REFS_DIR / name
                self.assertTrue(path.is_file(), f"Missing shipped reference file: {path}")
                self.assertGreater(path.stat().st_size, 0, f"Empty reference file: {path}")

    def test_skill_md_did_not_grow(self):
        size = _lf_bytes(SKILL_MD)
        self.assertLessEqual(size, SKILL_MAX_LF_BYTES, f"SKILL.md is {size} LF bytes (limit {SKILL_MAX_LF_BYTES})")

    def test_both_templates_keep_the_heading(self):
        expected = "## Shared Mailbox (Auto-Listen on Startup)"
        for name in ("AGENTS.md", "CLAUDE.md"):
            with self.subTest(template=name):
                lines = (TEMPLATES_DIR / name).read_text(encoding="utf-8").splitlines()
                self.assertIn(expected, lines)

    def test_the_startup_block_did_not_get_longer(self):
        checks = (
            ("AGENTS.md", AGENTS_TEMPLATE_MAX_LINES, AGENTS_TEMPLATE_MAX_LF_BYTES),
            ("CLAUDE.md", CLAUDE_TEMPLATE_MAX_LINES, CLAUDE_TEMPLATE_MAX_LF_BYTES),
        )
        for name, max_lines, max_bytes in checks:
            with self.subTest(template=name):
                path = TEMPLATES_DIR / name
                text = path.read_text(encoding="utf-8")
                self.assertLessEqual(len(text.splitlines()), max_lines)
                self.assertLessEqual(_lf_bytes(path), max_bytes)

    def test_the_templates_name_join_for_a_ram_mailbox(self):
        for name in ("AGENTS.md", "CLAUDE.md"):
            with self.subTest(template=name):
                text = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
                self.assertIn("mailcache.py join --cache-dir <mailbox> --agent <your-id>", text)
                self.assertIn("pause/shutdown", text.lower())

    def test_no_document_names_a_flag_the_contract_does_not_have(self):
        # Negative control: verify the parser catches an invented flag.
        self.assertIn("--not-a-real-flag", _mailcache_flags_in_text("run `mailcache.py join --agent a --not-a-real-flag`"))
        unknown: list[tuple[str, str]] = []
        for path in _shipped_markdown_files():
            text = path.read_text(encoding="utf-8")
            for flag in _mailcache_flags_in_text(text):
                if flag not in ALLOWED_MAILCACHE_FLAGS:
                    unknown.append((str(path.relative_to(ROOT)), flag))
        self.assertEqual(unknown, [], f"Unknown mailcache.py flags in shipped docs: {unknown}")


class InstallerRules(unittest.TestCase):
    def _run_installer(self, target: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(INSTALLER),
                str(target),
                "--env-var",
                "TEST_AGENT_CACHE",
                "--ensure-gitignore",
                "--write-rules",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def _init_temp_repo(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=30)
        return repo

    def test_the_installer_adds_the_block_to_a_file_that_only_quotes_the_heading(self):
        repo = self._init_temp_repo()
        claude_md = repo / "CLAUDE.md"
        agents_md = repo / "AGENTS.md"
        claude_md.write_text(
            "# Notes\n\nThe installer checks for the heading `## Shared Mailbox` in target files.\n",
            encoding="utf-8",
            newline="\n",
        )
        agents_md.write_text(
            "# Agent notes\n\nSee the `## Shared Mailbox (Auto-Listen on Startup)` section once installed.\n",
            encoding="utf-8",
            newline="\n",
        )

        res = self._run_installer(repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("AGENTS.md: appended", res.stdout)
        self.assertIn("CLAUDE.md: appended", res.stdout)
        for path in (agents_md, claude_md):
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertIn("## Shared Mailbox (Auto-Listen on Startup)", lines)

        # Rerun after an append must be idempotent.
        rerun = self._run_installer(repo)
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertIn("AGENTS.md: unchanged", rerun.stdout)
        self.assertIn("CLAUDE.md: unchanged", rerun.stdout)

    def test_the_installer_leaves_a_file_that_has_the_block_unchanged(self):
        repo = self._init_temp_repo()
        first = self._run_installer(repo)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("AGENTS.md: created", first.stdout)
        self.assertIn("CLAUDE.md: created", first.stdout)
        agents_before = (repo / "AGENTS.md").read_text(encoding="utf-8")
        claude_before = (repo / "CLAUDE.md").read_text(encoding="utf-8")

        second = self._run_installer(repo)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("AGENTS.md: unchanged", second.stdout)
        self.assertIn("CLAUDE.md: unchanged", second.stdout)
        self.assertEqual((repo / "AGENTS.md").read_text(encoding="utf-8"), agents_before)
        self.assertEqual((repo / "CLAUDE.md").read_text(encoding="utf-8"), claude_before)

    def test_the_installer_handles_bom_crlf_inline_code_and_unclosed_fence(self):
        cases = (
            ("utf8_bom_heading_line1", "\ufeff## Shared Mailbox (Auto-Listen on Startup)\n\nAlready here.\n", "unchanged"),
            ("crlf_heading", "# Notes\r\n\r\n## Shared Mailbox (Auto-Listen on Startup)\r\n\r\nBody.\r\n", "unchanged"),
            ("inline_triple_backtick_before_heading", "```code``` inline\n\n## Shared Mailbox (Auto-Listen on Startup)\n", "unchanged"),
            ("unclosed_fence_before_heading", "# Doc\n\n```text\nunclosed\n\n## Shared Mailbox (Auto-Listen on Startup)\n", "unchanged"),
            ("four_space_indented_heading", "# Doc\n\n    ## Shared Mailbox (Auto-Listen on Startup)\n", "appended"),
        )
        for label, content, expected_status in cases:
            with self.subTest(case=label):
                repo = self._init_temp_repo()
                target = repo / "CLAUDE.md"
                target.write_bytes(content.encode("utf-8"))
                first = self._run_installer(repo)
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertIn(f"CLAUDE.md: {expected_status}", first.stdout)
                second = self._run_installer(repo)
                self.assertEqual(second.returncode, 0, second.stderr)
                self.assertIn("CLAUDE.md: unchanged", second.stdout)

    def test_the_installer_ignores_heading_inside_fenced_code_and_ships_all_references(self):
        repo = self._init_temp_repo()
        claude_md = repo / "CLAUDE.md"
        claude_md.write_text(
            "# Repo\n\nExample block:\n```markdown\n## Shared Mailbox (Auto-Listen on Startup)\n```\n",
            encoding="utf-8",
            newline="\n",
        )
        res = self._run_installer(repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("CLAUDE.md: appended", res.stdout)
        self.assertIn("TEST_AGENT_CACHE", claude_md.read_text(encoding="utf-8"))
        self.assertIn("<PROJECT>_AGENT_CACHE", (repo / ".cache" / "paired.md").read_text(encoding="utf-8"))
        expected_refs = {p.name for p in REFS_DIR.glob("*.md")}
        for skill_root in (repo / ".agents" / "skills" / "paired-programming", repo / ".claude" / "skills" / "paired-programming"):
            installed = {p.name for p in (skill_root / "references").glob("*.md")}
            self.assertEqual(installed, expected_refs)

    def test_the_installer_presents_the_ram_mailbox_as_default(self):
        repo = self._init_temp_repo()
        res = self._run_installer(repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("mailcache.py", res.stdout)
        self.assertIn("serve --cache-dir", res.stdout)
        self.assertNotIn("Optional RAM mailbox", res.stdout)
        self.assertIn("optional zero-daemon file mailbox", res.stdout.lower())


if __name__ == "__main__":
    unittest.main()
