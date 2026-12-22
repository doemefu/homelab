#!/usr/bin/env python3
"""Unit tests for scripts/check-image-pins.py (homelab#273, homelab#84).

Run: python3 -m unittest discover -s scripts/tests
"""

import importlib.util
import pathlib
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "check-image-pins.py"
spec = importlib.util.spec_from_file_location("check_image_pins", SCRIPT)
pins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pins)

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64


def deployment(image, comment="# a comment", trailing=""):
    return f"""kind: Deployment
spec:
  template:
    spec:
      containers:
        - name: app
          {comment}
          image: {image}{trailing}
          args: [x]
"""


class CheckTextTest(unittest.TestCase):
    def check(self, text):
        return pins.check_text(text)

    def assert_ok(self, text, count=1):
        self.assertEqual(self.check(text), (count, []))

    def assert_bad(self, text, part):
        _, problems = self.check(text)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(part, problems[0][1])

    # --- digest (#84) ---
    def test_tag_and_digest(self):
        self.assert_ok(deployment(f"repo/app:1.2.3@{A}"))

    def test_quoted_reference(self):
        self.assert_ok(deployment(f'"repo/app:1.2.3@{A}"'))

    def test_missing_digest(self):
        self.assert_bad(deployment("repo/app:1.2.3"), "repo:tag@sha256")

    def test_digest_without_tag(self):
        self.assert_bad(deployment(f"repo/app@{A}"), "repo:tag@sha256")

    def test_short_digest(self):
        self.assert_bad(deployment("repo/app:1.2.3@sha256:abc"), "repo:tag@sha256")

    def test_registry_port_is_not_a_tag(self):
        self.assert_bad(deployment(f"registry:5000/app@{A}"), "repo:tag@sha256")
        self.assert_ok(deployment(f"registry:5000/app:1.0@{A}"))

    def test_templated_reference_cannot_be_checked(self):
        self.assert_bad(deployment('"{{ app_image }}"'), "repo:tag@sha256")

    def test_flux_image_repository_is_ignored(self):
        self.assert_ok("kind: ImageRepository\nspec:\n  image: ghcr.io/x/app\n", count=0)

    def test_only_the_flux_document_is_ignored(self):
        text = "kind: ImageRepository\nspec:\n  image: ghcr.io/x/app\n---\n" + deployment("repo/app:1")
        self.assert_bad(text, "repo:tag@sha256")

    def test_helm_values(self):
        self.assert_ok(f'image:\n  tag: "1.2@{A}"\n')
        self.assert_ok(f"image:\n  repository: r/a\n  tag: 1.2@{A}\n")
        self.assert_bad('image:\n  tag: "1.2"\n', "repo:tag@sha256")
        self.assert_ok("image:\n  pullPolicy: Always\n", count=0)

    def test_image_in_ansible_task_with_custom_tag(self):
        text = f"- hosts: x\n  vars:\n    a: !unsafe 'x'\n  tasks:\n    - k8s:\n        definition:\n          image: r/a:1@{A}\n"
        self.assert_ok(text)

    # --- "Pinned" comment (#273) ---
    def test_matching_comment(self):
        for tag, comment in [
            ("v1.2.3", "# Pinned v1.2.3 (#1, 2026-01-01): text"),
            ("1.2.3", "# Pinned v1.2.3."),
            ("v1.2.3", "# Pinned version: 1.2.3 (PR)"),
            ("2.1.2-alpine", "# Pinned 2.1.2-alpine (2026-06-22). The bare tag 2.1.2 does not exist"),
        ]:
            with self.subTest(comment=comment):
                self.assert_ok(deployment(f"r/a:{tag}@{A}", comment))

    def test_stale_comment(self):
        for comment in ["# Pinned v1.2.3 (#1)", "# Pinned version: v1.2.3", "# pinned 1.2.3", "# Pinned 1.2"]:
            with self.subTest(comment=comment):
                self.assert_bad(deployment(f"r/a:1.2.4@{A}", comment), "Pinned")

    def test_comment_higher_up_in_the_same_block(self):
        block = "# Pinned v1.2.3 (x)\n          # more text\n          #\n          # end"
        self.assert_bad(deployment(f"r/a:v1.2.4@{A}", block), "Pinned")

    def test_trailing_comment(self):
        self.assert_bad(deployment(f"r/a:v1.2.4@{A}", trailing="  # Pinned v1.2.3"), "Pinned")

    def test_comment_of_another_key_is_not_used(self):
        text = f"env:\n  # Pinned 1.0.0 defaults\n  - name: X\nimage: r/a:2.0.0@{A}\n"
        self.assert_ok(text)

    def test_comments_without_a_version(self):
        for comment in ["# pinned — never latest", "# Pinned to the 2.46.4 defaults", "# since v1.0.0: x"]:
            with self.subTest(comment=comment):
                self.assert_ok(deployment(f"r/a:v9@{A}", comment))

    def test_digest_in_comment(self):
        self.assert_ok(deployment(f"r/a:v1@{A}", f"# index digest {A}"))
        self.assert_bad(deployment(f"r/a:v1@{A}", f"# index digest {B}"), "digest")

    def test_helm_tag_comment(self):
        self.assert_bad(f'image:\n  # Pinned 1.1\n  tag: "1.2@{A}"\n', "Pinned")

    def test_line_number(self):
        _, problems = self.check(deployment("repo/app:1.2.3"))
        self.assertEqual(problems[0][0], 8)


class MainTest(unittest.TestCase):
    def run_main(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for name, text in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            return pins.main([str(root)])

    def test_exit_codes(self):
        good, bad = deployment(f"r/a:1@{A}"), deployment("r/a:1")
        self.assertEqual(self.run_main({"a.yaml": good}), 0)
        self.assertEqual(self.run_main({"a.yaml": good, "sub/b.yml": bad}), 1)
        self.assertEqual(self.run_main({"a.yaml": good, "b.yaml": "a: [\n"}), 1)

    def test_no_image_found_fails(self):
        self.assertEqual(self.run_main({"a.yaml": "a: 1\n"}), 1)

    def test_generated_flux_bundle_is_skipped(self):
        files = {"a.yaml": deployment(f"r/a:1@{A}"), "flux-system/gotk.yaml": deployment("r/a:1")}
        self.assertEqual(self.run_main(files), 0)

    def test_file_with_a_second_suffix_is_never_opened(self):
        files = {"a.yaml": deployment(f"r/a:1@{A}"), "values.encrypted.yaml": "a: [\n"}
        self.assertEqual(self.run_main(files), 0)

    def test_missing_directory(self):
        self.assertEqual(pins.main(["/does/not/exist"]), 2)


if __name__ == "__main__":
    unittest.main()
