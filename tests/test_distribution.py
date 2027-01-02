"""Offline checks for the distributed package. Run python3 -B tests/run.py."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/plostack"
ROOT_NAME = "plostack"
SKILLS = PLUGIN / "skills"
HARNESS = SKILLS / "orchestration-harness"
SHORTS = SKILLS / "kpop-shortform-autopilot"
ROLES = {"designer", "developer-junior", "developer-senior", "researcher", "reviewer"}
NAMES = {"orchestration-harness", "design-harness", "project-qa", "daily-work-log",
         "blog-post-autopilot", "kpop-shortform-autopilot"}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Distribution(unittest.TestCase):
    def test_catalogs_and_versions(self):
        versions = set()
        for runtime in ("codex", "claude"):
            manifest = read_json(PLUGIN / f".{runtime}-plugin/plugin.json")
            self.assertEqual(manifest["name"], PLUGIN.name)
            versions.add(manifest["version"])
            self.assertEqual(PLUGIN / manifest.get("skills", "skills"), SKILLS)
        for folder in (".agents/plugins", ".claude-plugin", ".opencode"):
            catalog = read_json(ROOT / folder / "marketplace.json")
            self.assertEqual(catalog["name"], ROOT_NAME)
            entry, = catalog["plugins"]
            self.assertEqual(entry["name"], PLUGIN.name)
            source = entry["source"]
            if isinstance(source, dict):
                self.assertEqual(source["source"], "local")
                source = source["path"]
            else:
                versions.add(entry["version"])
            self.assertEqual(ROOT / source, PLUGIN)
        self.assertEqual(len(versions), 1)

    def test_single_harness_and_specialists(self):
        paths = list(PLUGIN.rglob("SKILL.md"))
        self.assertEqual(len(paths), len(NAMES))
        self.assertEqual({p.parent.name for p in paths}, NAMES)
        for path in paths:
            text = path.read_text()
            self.assertIn(f"\nname: {path.parent.name}\n", text)
            self.assertIn("description:", text.split("---")[1])
            self.assertIn(f"plostack:{path.parent.name}", (PLUGIN / "README.md").read_text())
        main = (HARNESS / "SKILL.md").read_text()
        for term in ("PM", "직원", "프로젝트 세션", "서버 자체", "Todo",
                     "result.settings.runtime", "기존 세션", "비강제", "명시 승인"):
            self.assertIn(term, main)
        for name in NAMES - {HARNESS.name}:
            self.assertIn(f"../{name}/SKILL.md", main)
        self.assertIn("../orchestration-harness/", (SKILLS / "daily-work-log/SKILL.md").read_text())

    def test_installed_links(self):
        for path in PLUGIN.rglob("*.md"):
            for target in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", path.read_text()):
                if "://" in target:
                    continue
                dest = (path.parent / target).resolve()
                self.assertTrue(dest.is_relative_to(PLUGIN) and dest.is_file(), (path, target))

    def test_role_adapters(self):
        agents = PLUGIN / "agents"
        for ext in ("md", "toml"):
            self.assertEqual({p.stem for p in agents.glob(f"*.{ext}")}, ROLES)
        for name in ROLES:
            claude = (agents / f"{name}.md").read_text()
            codex = tomllib.loads((agents / f"{name}.toml").read_text())
            self.assertEqual(codex["name"], name)
            self.assertIn(f"\nname: {name}\n", claude)
            for instructions in (codex["developer_instructions"], claude):
                self.assertIn("orchestration-harness", instructions)
                self.assertIn("roles.md", instructions)
            if name in {"researcher", "reviewer"}:
                self.assertEqual(codex["sandbox_mode"], "read-only")
                self.assertNotRegex(claude.split("---")[1], r"\b(Edit|Write)\b")
        self.assertTrue((HARNESS / "references/roles.md").is_file())

    def test_payload_has_no_local_state(self):
        for path in PLUGIN.rglob("*"):
            self.assertFalse(path.is_symlink(), path)
            if path.is_file() and "__pycache__" not in path.parts:
                self.assertIn(path.suffix, {"", ".py", ".md", ".toml", ".mjs", ".yaml",
                                            ".json", ".html"}, path)
                if path.suffix == ".json":
                    self.assertIn(path.name, {"plugin.json", "shortform.example.json"})
                text = path.read_text()
                self.assertNotRegex(text, r"(?i)(?:/home/[^/<\s]+/|[a-z]:\\users\\|"
                                          r"-----BEGIN [A-Z ]*PRIVATE KEY|UC[\w-]{22}\b|"
                                          r"[\w.-]+@[\w.-]+\.[a-z]{2,}\b)")

    def test_cli_help_in_unrelated_cwd(self):
        for script in ("python_pipeline", "python_full_pipeline", "publish_existing",
                       "kpop_runtime_config", "youtube_oauth_profiles", "generate_editorial_cards"):
            with self.subTest(script=script):
                result = subprocess.run([sys.executable, "-B", str(SHORTS / f"scripts/{script}.py"),
                                         "--help"], capture_output=True, text=True, cwd=ROOT, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)

    def test_no_implicit_upload(self):
        result = subprocess.run([sys.executable, "-B", str(SHORTS / "scripts/publish_existing.py"),
                                 "--input", "unused", "--article-fixture", "unused", "--video", "unused",
                                 "--targets", "youtube", "--youtube-state-dir", "unused",
                                 "--tiktok-state-dir", "unused", "--receipt", "unused"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertIs(json.loads(result.stdout)["published"], False)
