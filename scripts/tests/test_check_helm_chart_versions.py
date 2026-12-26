#!/usr/bin/env python3
"""Unit tests for the GitHub release check in scripts/check-helm-chart-versions.py (homelab#420).

Run: python3 -m unittest discover -s scripts/tests
"""

import http.client
import importlib.util
import pathlib
import re
import unittest
import urllib.error
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "check-helm-chart-versions.py"
spec = importlib.util.spec_from_file_location("check_helm_chart_versions", SCRIPT)
freshness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(freshness)


def release(tag, published="2026-01-10", prerelease=False, draft=False):
    return {"tag_name": tag, "published_at": f"{published}T12:00:00Z", "prerelease": prerelease, "draft": draft}


class GitHubReleasesTest(unittest.TestCase):
    def check(self, runner, arc=None):
        """Run the check with pins 2.339.1 and 0.15.1. A list is the API's answer, an exception is raised."""
        answers = {
            "actions/runner": runner,
            "actions/actions-runner-controller": arc or [release("gha-runner-scale-set-0.15.1")],
        }

        def fetch(repository):
            if isinstance(answers[repository], Exception):
                raise answers[repository]
            return answers[repository]

        pins = [
            (name, repository, prefix, lambda pin=pin: pin)
            for (name, repository, prefix, _), pin in zip(freshness.GITHUB_RELEASES, ("2.339.1", "0.15.1"))
        ]
        outdated, current, errors = [], [], []
        with mock.patch.object(freshness, "fetch_releases", fetch), \
                mock.patch.object(freshness, "GITHUB_RELEASES", pins):
            reminder = freshness.check_github_releases(outdated, current, errors)
        return outdated, current, errors, reminder

    def test_current(self):
        outdated, current, errors, reminder = self.check([release("v2.339.1"), release("v2.99.0")])
        self.assertEqual((outdated, errors, reminder), ([], [], ""))
        self.assertEqual(current, [("actions-runner image", "2.339.1"), ("ARC charts", "0.15.1")])

    def test_runner_behind_counts_from_the_first_newer_release(self):
        outdated, _, errors, reminder = self.check(
            [release("v2.341.0", "2026-02-20"), release("v2.340.0", "2026-01-31"), release("v2.339.1")]
        )
        self.assertEqual(outdated, [("actions-runner image", "2.339.1", "2.341.0", "https://github.com/actions/runner")])
        self.assertEqual(errors, [])
        self.assertIn("by 2026-03-02", reminder)
        # A new issue is created from the report alone, so the date must be in there.
        self.assertIn("by 2026-03-02", freshness.build_report(outdated, [], [], reminder))

    def test_prereleases_and_drafts_do_not_count(self):
        outdated, _, _, reminder = self.check(
            [release("v2.340.0", prerelease=True), release("v2.341.0", draft=True), release("v2.339.1")]
        )
        self.assertEqual((outdated, reminder), ([], ""))

    def test_arc_ignores_other_tags_and_has_no_reminder(self):
        outdated, _, _, reminder = self.check(
            [release("v2.339.1")], [release("v9.9.9"), release("gha-runner-scale-set-0.16.0")]
        )
        self.assertEqual([row[:3] for row in outdated], [("ARC charts", "0.15.1", "0.16.0")])
        self.assertEqual(reminder, "")

    def test_failures_are_reported(self):
        for answer in (urllib.error.URLError("down"), TimeoutError("slow"), http.client.IncompleteRead(b""),
                       {"message": "rate limit"}, [], [release("other-1")], [{"tag_name": "v3.0.0"}]):
            with self.subTest(answer=answer):
                outdated, current, errors, reminder = self.check(answer)
                self.assertEqual([row[0] for row in errors], ["actions-runner image"])
                self.assertEqual(outdated, [])
                self.assertEqual([row[0] for row in current], ["ARC charts"])
                self.assertIn("could not be checked", reminder)
                self.assertNotIn("latest available version", freshness.build_report(outdated, current, errors, reminder))

    def test_pins_are_read_from_the_repository(self):
        for _, _, _, read_pin in freshness.GITHUB_RELEASES:
            self.assertTrue(re.fullmatch(r"\d+\.\d+\.\d+", read_pin()))


if __name__ == "__main__":
    unittest.main()
