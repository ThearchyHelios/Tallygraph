"""Exercise the command line and actual Git hooks in disposable repositories."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts/check-engineering.py"
SUBJECT = "Preserve published reports after a restart"


def planning_code(number=10, revision=5):
    return f"M{number}.{revision}"


class EngineeringChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "test repository"
        self.repo.mkdir()
        # A parent Git process can export its index and work tree to child processes.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.org",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.org")
        self.git("init", "-q", "-b", "main")

    def command(self, *args, success=True):
        result = subprocess.run(args, cwd=self.repo, env=self.env, capture_output=True,
                                text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0 if success else 1, result.stdout + result.stderr)
        return result

    def git(self, *args, success=True):
        return self.command("git", *args, success=success).stdout.strip()

    def check(self, *args, success=True):
        return self.command(sys.executable, CHECKER, *args, success=success).stderr

    def stage(self, name, text):
        path = self.repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text, encoding="utf-8")
        self.git("add", "--", name)
        return path

    def commit(self, message=SUBJECT):
        self.git("commit", "--allow-empty", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def ci(self, event, *, success=True):
        path = self.repo / "event.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        self.env["GITHUB_EVENT_PATH"] = str(path)
        return self.check("--ci", success=success)

    def test_index_and_staged_checks_read_the_blobs_git_will_commit(self):
        path = self.stage("文档/操作 指引.md", f"Overview\n{planning_code()}\n")
        path.write_text("Safe copy\n", encoding="utf-8")
        self.assertIn("操作 指引.md:2", self.check("--staged", success=False))
        self.assertIn("操作 指引.md:2", self.check(success=False))
        self.git("add", "--", "文档")
        path.write_text(planning_code(), encoding="utf-8")
        self.check("--staged")
        self.check()

    def test_staged_check_allows_removing_a_bad_file_and_ignores_untouched_files(self):
        first = self.stage("old.md", planning_code())
        self.stage("other.md", planning_code())
        self.commit()
        self.git("rm", "--", first)
        self.stage("current.md", "Document the reporting period.")
        self.check("--staged")
        errors = self.check(success=False)
        self.assertIn("other.md", errors)
        self.assertNotIn("old.md", errors)

    def test_release_names_reject_internal_labels_but_allow_semantic_versions(self):
        self.check("--version-name", "release-2.4.7-amd64")
        self.check("--version-name", f"trial-{planning_code()}-arm64", success=False)

    def test_filenames_are_checked_even_for_binary_content(self):
        for name in (f"docs/{planning_code()}/guide.md", f"tests/test_p{3}.py",
                     f"notes/wave_{2}.bin"):
            self.stage(name, "\0binary")
            with self.subTest(name=name):
                self.assertIn(name, self.check("--staged", success=False))
            self.git("rm", "-f", "--", name)

    def test_message_subject_body_and_unicode_normalization(self):
        path = self.repo / "message with spaces"
        path.write_text(f"{SUBJECT}\n\nRetain the approved data version.\n", encoding="utf-8")
        self.check("--message", path)
        fullwidth = "".join(chr(ord(char) + 0xFEE0) for char in planning_code())
        for message in ("", "fix", "update", "wip save the work", "fixup! " + SUBJECT,
                        "x" * 121, SUBJECT + "\nMissing blank line", f"{fullwidth} {SUBJECT}",
                        f"{SUBJECT}\n\nNotes for M{6}", f"{SUBJECT}\n\n第{2}波"):
            with self.subTest(message=message):
                path.write_text(message, encoding="utf-8")
                self.assertIn(path.name, self.check("--message", path, success=False))

    def test_git_commit_invokes_both_checked_in_hooks(self):
        shutil.copytree(ROOT / ".githooks", self.repo / ".githooks")
        (self.repo / "scripts").mkdir()
        shutil.copy2(CHECKER, self.repo / "scripts" / CHECKER.name)
        self.git("config", "core.hooksPath", ".githooks")
        self.stage("report.md", planning_code())
        failed = self.command("git", "commit", "-qm", SUBJECT, success=False)
        self.assertIn("report.md", failed.stderr)
        self.stage("report.md", "Published report\n")
        failed = self.command("git", "commit", "-qm", SUBJECT, "-m", planning_code(), success=False)
        self.assertIn("COMMIT_EDITMSG", failed.stderr)
        self.commit()
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")

    def test_business_periods_formulas_and_graphics_do_not_hide_other_text(self):
        column = "M"
        point = f"M{10}"
        svg = f'<svg><path d="{point},2 4,7 Z"/><path d="{point}.5 8.1V12"/></svg>'
        self.stage("report.svg", svg)
        self.stage("workbook.csv", f"=SUM({column}1:{column}10)\n=SUM({column}10:{column}25)\n")
        self.stage("metrics.md", "第 2 期（2026 年 9 月），本期 3 家门店停业，低于上周同期 3pp。")
        self.check()
        self.stage("report.svg", svg + f"<!-- {planning_code()} -->")
        self.assertIn("report.svg:1", self.check(success=False))

    def test_range_finds_a_merged_commit_even_when_both_tips_are_clean(self):
        base = self.commit()
        self.git("checkout", "-qb", "topic")
        bad = self.commit(SUBJECT + "\n\n" + planning_code())
        self.commit()
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "Merge report changes", "topic")
        errors = self.check("--range", f"{base}..HEAD", success=False)
        self.assertIn(bad[:7], errors)
        self.check("--range", "topic..HEAD")

    def test_push_and_pull_request_check_only_incoming_commits(self):
        base = self.commit(planning_code() + " " + SUBJECT)
        clean = self.commit()
        self.ci({"before": base, "after": clean})
        bad = self.commit(SUBJECT + "\n\n" + planning_code())
        tip = self.commit()
        for event in ({"before": clean, "after": tip},
                      {"pull_request": {"base": {"sha": clean}, "head": {"sha": tip}}}):
            with self.subTest(event=event):
                errors = self.ci(event, success=False)
                self.assertIn(bad[:7], errors)
                self.assertNotIn(base[:7], errors)

    def test_ci_handles_created_rewritten_and_deleted_branches(self):
        base = self.commit(planning_code() + " " + SUBJECT)
        self.git("update-ref", "refs/remotes/origin/main", base)
        head = self.commit()
        zeros = "0" * len(base)
        event = {"repository": {"default_branch": "main"}, "ref": "refs/heads/topic",
                 "before": zeros, "after": head}
        self.ci(event)
        self.ci(dict(event, before="f" * len(base), forced=True))
        self.ci(dict(event, before=head, after=zeros, deleted=True))
        self.assertIn(base[:7], self.ci(dict(event, ref="refs/heads/main"), success=False))
        bad = self.commit(planning_code() + " " + SUBJECT)
        self.assertIn(bad[:7], self.ci(dict(event, after=bad), success=False))

    def test_archive_names_members_and_text_are_checked_separately(self):
        clean = self.repo / "report.zip"
        with zipfile.ZipFile(clean, "w") as archive:
            archive.writestr("report.md", "Overview")
            archive.writestr("assets/photo.bin", b"\0" + planning_code().encode())
        self.check("--archive", clean)
        for name, member, content, expected in (
            (f"{planning_code()}.zip", "guide.md", "Safe", ".zip"),
            ("bundle.zip", f"docs/{planning_code()}.txt", "Safe", ".txt"),
            ("export.zip", "nested/guide.md", "Overview\n" + planning_code(), "guide.md:2"),
        ):
            with self.subTest(name=name):
                path = self.repo / name
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr(member, content)
                errors = self.check("--archive", clean, "--archive", path, success=False)
                self.assertIn(expected, errors)


if __name__ == "__main__":
    unittest.main()
