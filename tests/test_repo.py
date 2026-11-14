"""Structural checks: frontmatter, manifests, README coverage, license, changelog, line endings."""
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO_NAME = "migration-guard-skill"
PREFIX = "migguard-"
TEXT_SUFFIXES = {".md", ".py", ".json", ".yml", ".yaml", ".sql", ".js", ".mmd", ".txt"}
SKILLS = ["migguard-diff", "migguard-lint", "migguard-plan", "migguard-rollback", "migguard-schema"]
AGENTS = ["lock-risk-reviewer", "rollback-planner"]


def frontmatter(path: Path) -> dict:
    """Parse simple YAML frontmatter by hand: `key: value` and folded (>-) blocks."""
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 4)
    if end == -1:
        return {}
    data, key = {}, None
    for line in text[4:end].split("\n"):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if m and not line.startswith((" ", "\t")):
            key, value = m.group(1), m.group(2).strip()
            data[key] = "" if value in {">-", ">", "|", "|-"} else value.strip('"').strip("'")
        elif key is not None:
            data[key] = (data[key] + " " + line.strip()).strip()
    return data


def skill_dirs():
    return sorted(p for p in (ROOT / "skills").iterdir() if p.is_dir() and not p.name.startswith("_"))


def agent_files():
    return sorted((ROOT / "agents").glob("*.md"))


def plugin_json() -> dict:
    return json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))


def line_count(path: Path) -> int:
    return path.read_text(encoding="utf-8").count("\n") + 1


class SkillTests(unittest.TestCase):
    def test_five_skills(self):
        self.assertEqual([p.name for p in skill_dirs()], SKILLS)

    def test_skill_frontmatter(self):
        for d in skill_dirs():
            with self.subTest(skill=d.name):
                fm = frontmatter(d / "SKILL.md")
                self.assertEqual(fm.get("name"), d.name)
                self.assertTrue(d.name.startswith(PREFIX))
                self.assertRegex(d.name, r"^[a-z0-9]+(-[a-z0-9]+)*$")
                self.assertTrue(fm.get("description"))
                self.assertLess(len(fm["description"]), 1024)
                self.assertIn("Use when", fm["description"])
                self.assertGreaterEqual(fm["description"].count('"'), 10, "5+ quoted trigger phrases")

    def test_skill_body(self):
        for d in skill_dirs():
            with self.subTest(skill=d.name):
                text = (d / "SKILL.md").read_text(encoding="utf-8")
                self.assertTrue(60 <= line_count(d / "SKILL.md") <= 200, f"{d.name}: {line_count(d / 'SKILL.md')} lines")
                for heading in ("## Inputs", "## Outputs", "## Steps", "## Decision rules", "## What NOT to do"):
                    self.assertIn(heading, text)
                self.assertIn("on Windows use `python`", text)
                self.assertRegex(text, r"authoriz|permission", "responsible-use rule")

    def test_referenced_scripts_exist(self):
        seen = 0
        for d in skill_dirs():
            text = (d / "SKILL.md").read_text(encoding="utf-8")
            for rel in re.findall(r"\$\{CLAUDE_SKILL_DIR\}/([\w./-]+\.py)", text):
                seen += 1
                with self.subTest(skill=d.name, script=rel):
                    self.assertTrue((d / rel).resolve().exists(), rel)
        self.assertGreaterEqual(seen, 5)

    def test_script_skills_reference_their_own_script(self):
        for skill, script in (("migguard-lint", "sql_lint.py"), ("migguard-schema", "ddl_schema.py"),
                              ("migguard-diff", "schema_diff.py")):
            text = (ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("${CLAUDE_SKILL_DIR}/" + script, text)

    def test_script_free_skills_have_no_script(self):
        for skill in ("migguard-plan", "migguard-rollback"):
            self.assertEqual(list((ROOT / "skills" / skill).glob("*.py")), [])

    def test_every_script_has_tests(self):
        scripts = sorted(ROOT.glob("skills/*/*.py")) + [ROOT / "examples" / "regenerate.py"]
        self.assertEqual(len(scripts), 4)
        for script in scripts:
            with self.subTest(script=script.name):
                name = "test_examples.py" if script.name == "regenerate.py" else f"test_{script.stem}.py"
                self.assertTrue((ROOT / "tests" / name).exists(), name)
                text = script.read_text(encoding="utf-8")
                self.assertIn("argparse", text)
                self.assertNotRegex(text, r"(?m)^\s*match .*:\s*$", "no match statements (Python 3.9)")
                self.assertNotRegex(text, r"\.write_text\([^)]*newline=", "write_text(newline=) needs Python 3.10")
                self.assertIn("from __future__ import annotations", text)
                imports = set(re.findall(r"^(?:from|import) ([\w.]+)", text, re.M))
                self.assertFalse(imports & {"requests", "yaml", "httpx", "aiohttp", "tomllib", "sqlparse",
                                            "psycopg2", "psycopg", "pymysql", "sqlalchemy", "pymysql"}, imports)

    def test_scripts_avoid_python_310_syntax(self):
        for script in sorted(ROOT.glob("skills/*/*.py")) + [ROOT / "examples" / "regenerate.py"]:
            text = script.read_text(encoding="utf-8")
            with self.subTest(script=script.name):
                self.assertNotRegex(text, r"\bint \| None\b|\bstr \| None\b|: \w+ \| \w+ =", "X | Y unions")
                self.assertNotRegex(text, r"\bzip\([^)]*strict=")
                self.assertNotRegex(text, r"\bremoveprefix\b.*\bremovesuffix\b|\bpairwise\b|\bTypeAlias\b")
                self.assertNotRegex(text, r"(?m)^\s*case .*:\s*$")

    def test_scripts_compile_and_never_open_connections(self):
        for script in sorted(ROOT.glob("skills/*/*.py")):
            text = script.read_text(encoding="utf-8")
            with self.subTest(script=script.name):
                compile(text, str(script), "exec")
                self.assertNotRegex(text, r"(?m)^\s*(?:import|from) (?:socket|urllib|http|ssl|sqlite3|subprocess)\b")


class AgentTests(unittest.TestCase):
    def test_two_agents(self):
        self.assertEqual([f.stem for f in agent_files()], AGENTS)

    def test_agent_frontmatter_and_body(self):
        for f in agent_files():
            with self.subTest(agent=f.name):
                fm = frontmatter(f)
                self.assertEqual(fm.get("name"), f.stem)
                self.assertTrue(fm.get("description"))
                tools = {t.strip() for t in fm.get("tools", "").split(",")}
                self.assertEqual(tools, {"Read", "Grep", "Glob", "Bash"}, "agents are read-only")
                self.assertTrue(40 <= line_count(f) <= 120, f"{f.name}: {line_count(f)} lines")
                text = f.read_text(encoding="utf-8")
                for heading in ("## How you work", "## Output format", "## Hard rules"):
                    self.assertIn(heading, text)
                self.assertRegex(text, r"(?i)read-only")


class ManifestTests(unittest.TestCase):
    def test_plugin_json(self):
        data = plugin_json()
        self.assertEqual(data["name"], REPO_NAME)
        self.assertRegex(data["version"], r"^\d+\.\d+\.\d+$")
        self.assertEqual(data["license"], "MIT")
        self.assertEqual(data["author"]["name"], "Vivek Bhange")
        self.assertEqual(data["homepage"], f"https://github.com/vivekbhange-hub/{REPO_NAME}")
        self.assertEqual(data["repository"], f"https://github.com/vivekbhange-hub/{REPO_NAME}")
        self.assertTrue(6 <= len(data["keywords"]) <= 10)
        self.assertIn("claude-code", data["keywords"])
        self.assertIn("claude-skills", data["keywords"])

    def test_marketplace_json(self):
        data = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(data["name"], REPO_NAME)
        self.assertEqual(data["owner"]["name"], "Vivek Bhange")
        self.assertEqual(len(data["plugins"]), 1)
        plugin = data["plugins"][0]
        self.assertEqual(plugin["name"], REPO_NAME)
        self.assertEqual(plugin["source"], "./")
        self.assertEqual(plugin["category"], "development")
        self.assertTrue(plugin["homepage"].endswith("/" + REPO_NAME))


class DocsTests(unittest.TestCase):
    def setUp(self):
        self.readme = (ROOT / "README.md").read_text(encoding="utf-8")

    def test_readme_mentions_every_skill_and_agent(self):
        for d in skill_dirs():
            self.assertIn(d.name, self.readme)
        for f in agent_files():
            self.assertIn(f.stem, self.readme)
        self.assertIn(f"/plugin marketplace add vivekbhange-hub/{REPO_NAME}", self.readme)
        self.assertIn(f"/plugin install {REPO_NAME}@{REPO_NAME}", self.readme)
        self.assertIn("Review the migration before the migration reviews you.", self.readme)

    def test_readme_sections(self):
        for heading in ("## Try it in 60 seconds", "## How it works", "## Responsible use",
                        "## Principles and limits", "```mermaid", "examples/migrations"):
            self.assertIn(heading, self.readme)

    def test_readme_excerpts_match_committed_outputs_exactly_and_in_order(self):
        blocks = re.findall(r"```\w+ from=([\w.\-]+)\n(.*?)\n```", self.readme, re.S)
        self.assertGreaterEqual(len(blocks), 5, "the README quotes real output")
        files = {name for name, _ in blocks}
        self.assertEqual(files, {"lint-report.md", "schema.md", "erd.mmd", "diff-report.md"})
        for name, body in blocks:
            actual = (ROOT / "examples" / "output" / name).read_text(encoding="utf-8").split("\n")
            pos = 0
            for line in body.split("\n"):
                if not line.strip() or line.strip() == "...":
                    continue
                with self.subTest(file=name, line=line[:70]):
                    try:
                        pos = actual.index(line, pos) + 1
                    except ValueError:
                        self.fail(f"README line not found (in order) in examples/output/{name}: {line}")

    def test_readme_commands_use_real_paths(self):
        for rel in re.findall(r"python3 (skills/[\w./-]+\.py)", self.readme):
            self.assertTrue((ROOT / rel).exists(), rel)
        self.assertIn("python examples/regenerate.py --check", self.readme)

    def test_readme_local_links_exist(self):
        for target in re.findall(r"\]\(([^)#\s]+)\)", self.readme):
            if re.match(r"https?:", target):
                continue
            with self.subTest(target=target):
                self.assertTrue((ROOT / target).exists(), target)

    def test_readme_rule_count_matches_catalog(self):
        text = (ROOT / "skills" / "migguard-lint" / "sql_lint.py").read_text(encoding="utf-8")
        count = len(re.findall(r'^    Rule\("MG\d{3}"', text, re.M))
        self.assertIn(f"{count} rules", self.readme)
        self.assertIn(f"MG{count:03d}", self.readme)
        self.assertIn(f"{count} rules", (ROOT / "skills" / "migguard-lint" / "SKILL.md").read_text(encoding="utf-8"))

    def test_license(self):
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT", text)
        self.assertIn("Copyright (c) 2026 Vivek Bhange", text)

    def test_changelog_matches_version(self):
        version = plugin_json()["version"]
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn(f"## [{version}] - ", changelog, "every released version needs a CHANGELOG entry")
        self.assertIn("## [1.0.0] - 2026-11-13", changelog)
        self.assertTrue((ROOT / "CONTRIBUTING.md").exists())

    def test_ci_and_gitattributes(self):
        self.assertIn("* text=auto eol=lf", (ROOT / ".gitattributes").read_text(encoding="utf-8"))
        ci = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        for needle in ("ubuntu-latest", "windows-latest", "macos-latest", '"3.9"', '"3.12"', '"3.13"',
                       "actions/checkout@v4", "actions/setup-python@v5",
                       "python -m unittest discover -s tests -v"):
            self.assertIn(needle, ci)
        ignore = (ROOT / ".gitignore").read_text(encoding="utf-8").split()
        for entry in (".DS_Store", "__pycache__/", "*.pyc", ".venv/", "*.tmp"):
            self.assertIn(entry, ignore)

    def test_no_ai_attribution_anywhere(self):
        pattern = re.compile(r"co-authored-by|generated with|claude code\]\(https://claude\.com", re.I)
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            if path.suffix in TEXT_SUFFIXES or path.name in {"LICENSE", ".gitignore", ".gitattributes"}:
                if path == Path(__file__).resolve():
                    continue
                with self.subTest(file=str(path.relative_to(ROOT))):
                    self.assertIsNone(pattern.search(path.read_text(encoding="utf-8")))

    def test_text_files_use_lf(self):
        for path in ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            if path.suffix in TEXT_SUFFIXES or path.name in {"LICENSE", ".gitignore", ".gitattributes"}:
                with self.subTest(file=str(path.relative_to(ROOT))):
                    self.assertNotIn(b"\r\n", path.read_bytes())

    def test_expected_tree(self):
        for rel in (".claude-plugin/plugin.json", ".claude-plugin/marketplace.json", ".github/workflows/tests.yml",
                    "examples/regenerate.py", "tests/_load.py", "tests/test_sql_lint.py", "tests/test_ddl_schema.py",
                    "tests/test_schema_diff.py", "tests/test_examples.py", "tests/test_repo.py"):
            self.assertTrue((ROOT / rel).exists(), rel)


if __name__ == "__main__":
    unittest.main()
