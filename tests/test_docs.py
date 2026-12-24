import re
import subprocess
import unittest
from pathlib import Path

import yaml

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


def commands(script, pattern=r"^  ([a-z][a-z|-]*)\)"):
    """The words a script takes, from its `case`."""
    text = (ROOT / script).read_text(encoding="utf-8")
    return {word for found in re.findall(pattern, text, re.M) for word in found.split("|")}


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

    def test_pages_named_in_code_exist(self):
        for name in FILES:
            if name.endswith((".md", ".lock", ".png")):
                continue
            text = (ROOT / name).read_text(encoding="utf-8", errors="ignore")
            for page, anchor in re.findall(r"\b(docs/[a-z-]+\.md)(?:#([a-z0-9-]+))?", text):
                with self.subTest(file=name, page=page):
                    self.assertIn(page, DOCS)
                    if anchor:
                        self.assertIn(anchor, anchors(DOCS[page]))

    def test_commands_exist(self):
        setup = (ROOT / "setup.sh").read_text(encoding="utf-8")
        known = {
            "setup.sh": set(re.search(r"case \$action in ([a-z|-]+)\)", setup)[1].split("|"))
            | {"restore", "template-password", "starting-config"},
            "automation/foundation.sh": commands("automation/foundation.sh"),
            "automation/openbao.sh": commands("automation/openbao.sh"),
        }
        for name, text in DOCS.items():
            for script, words in known.items():
                for word in re.findall(rf"sh {re.escape(script)} ([a-z][a-z-]*)", text):
                    with self.subTest(page=name, command=f"{script} {word}"):
                        self.assertIn(word, words)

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


if __name__ == "__main__":
    unittest.main()
