import re
import subprocess
import unittest
from importlib import import_module
from pathlib import Path

import yaml

from netops import cli

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    name
    for name in subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    if not name.startswith("catalog/") and (ROOT / name).is_file()
]
DOCS = {name: (ROOT / name).read_text(encoding="utf-8") for name in FILES if name.endswith(".md")}
# Made at work or by a run. automation/export.sh leaves them out, so the tests must pass without them.
OWN = (
    "inventory/",
    "changes/",
    "state/",
    "lab/generated/",
    "automation/access.yml",
    "gitops/migrations.private.yml",
    "standards/contexts/site-",
)


def anchors(text):
    """GitHub's and Gitea's names for the headings of a page."""
    text = re.sub(r"^```.*?^```", "", text, flags=re.M | re.S)
    names = set()
    for heading in re.findall(r"^#+ (.+)$", text, re.M):
        plain = re.sub(r"[^\w\- ]", "", re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", heading).lower())
        names.add(plain.strip().replace(" ", "-"))
    return names


def words(script):
    """What a script takes as its first word, from its `case`. Empty when it takes none."""
    text = (ROOT / script).read_text(encoding="utf-8")
    found = re.findall(r"(?:^ *|\bin |;; +)([a-z][a-z|-]*)\)", text, re.M)
    return {word for some in found for word in some.split("|")}


class Documents(unittest.TestCase):
    """What a page names must exist: a wrong command in a guide costs more than a missing one."""

    def test_links_lead_somewhere(self):
        for name, text in DOCS.items():
            for target in re.findall(r"\]\(([^)\s]+)\)", text):
                if re.match(r"[a-z]+:", target):
                    continue
                path, _, anchor = target.partition("#")
                page = (ROOT / name).parent / path if path else ROOT / name
                with self.subTest(page=name, link=target):
                    self.assertTrue(page.exists())
                    if anchor:
                        self.assertIn(anchor, anchors(page.read_text(encoding="utf-8")))

    def test_pages_named_elsewhere_exist(self):
        for name in FILES:
            if name.endswith((".lock", ".png")):
                continue
            text = (ROOT / name).read_text(encoding="utf-8", errors="ignore")
            for page, anchor in re.findall(r"\b(docs/[a-z-]+\.md)(?:#([a-z0-9-]+))?", text):
                with self.subTest(file=name, page=page):
                    self.assertIn(page, DOCS)
                    if anchor:
                        self.assertIn(anchor, anchors(DOCS[page]))

    def test_commands_exist(self):
        for name, text in DOCS.items():
            for script, word in re.findall(r"\bsh ([\w./-]+\.sh) ([a-z][a-z-]*)", text):
                if script in FILES and (known := words(script)):
                    with self.subTest(page=name, command=f"{script} {word}"):
                        self.assertIn(word, known)

    def test_python_commands_exist(self):
        tops = [ROOT, ROOT / "apps/automation", ROOT / "packages/inventory"]
        jobs = {name for part in cli.MODULES for name in import_module(f"netops.commands.{part}").NAMES}
        for name, text in DOCS.items():
            for module in re.findall(r"python3? -m ([\w.]+)", text):
                path = module.replace(".", "/")
                if not any((top / path.split("/")[0]).is_dir() for top in tops):
                    continue  # not ours
                files = [top / file for top in tops for file in (f"{path}.py", f"{path}/__main__.py")]
                with self.subTest(page=name, module=module):
                    self.assertTrue(any(file.is_file() for file in files))
            for word in re.findall(r"(?:^|`)netops (?:--inventory \S+ )?([a-z][a-z-]*)", text, re.M):
                with self.subTest(page=name, command=f"netops {word}"):
                    self.assertIn(word, jobs)

    def test_every_tool_can_be_loaded(self):
        """Some run only by hand or in the installer: there a name that moved elsewhere would show too late."""
        for name in FILES:
            if name.startswith("tools/") and name.endswith(".py"):
                with self.subTest(file=name):
                    import_module(name.removesuffix(".py").replace("/", "."))

    def test_files_and_scripts_exist(self):
        tops = {name.split("/")[0] for name in FILES if "/" in name}
        # What Git has: a file that only exists on this PC helps nobody.
        shipped = {
            name[: i or None] for name in FILES for i in [0, *(m.end() for m in re.finditer("/", name))]
        }
        shipped |= {name.rstrip("/") for name in shipped}
        for name, text in DOCS.items():
            for path in re.findall(r"`(?:sh )?([\w.-]+/[\w./-]+)[^`]*`", text):
                if (
                    path.split("/")[0] not in tops
                    or path.startswith(OWN)
                    or re.search(r"[A-Z]{4}|-$", path)
                ):
                    continue
                with self.subTest(page=name, path=path):
                    self.assertIn(path, shipped)

    def test_jobs_exist_and_each_is_explained_somewhere(self):
        jobs = set(
            yaml.safe_load((ROOT / "automation/catalog.yml").read_text(encoding="utf-8"))["jobs"]
        )
        table = DOCS["docs/jobs.md"].split("## ")[0]
        listed = {
            job
            for row in re.findall(r"^\| (`[^|]+) \|", table, re.M)
            for job in re.findall(r"`(\w+)`", row)
        }
        self.assertLessEqual(listed, jobs)
        everything = "\n".join(DOCS.values())
        self.assertEqual({job for job in jobs if f"`{job}`" not in everything}, set())

    def test_each_kind_of_job_has_a_level(self):
        """The constitution gives an operation nobody assessed no authority of its own."""
        jobs = yaml.safe_load((ROOT / "automation/catalog.yml").read_text(encoding="utf-8"))["jobs"]
        levels = DOCS["docs/acceptance.md"].split("### How far each job may go")[1].split("\n## ")[0]
        for name, job in jobs.items():
            kind = (
                "access: archive" if job["access"] == "archive" else f"approval: {job.get('approval')}"
            )
            with self.subTest(job=name):
                self.assertIn(f"`{kind}`" if "None" not in kind else "without `approval`", levels)


if __name__ == "__main__":
    unittest.main()
