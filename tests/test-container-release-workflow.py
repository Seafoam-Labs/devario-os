#!/usr/bin/env python3
# Copyright (c) 2026 respective contributors
# SPDX-FileCopyrightText: Copyright (c) respective contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# This module stays on unittest because scripts/validate.sh runs test files
# directly. ANN and PT are therefore intentional. RUF100 keeps editors with a
# narrower Ruff profile from flagging these suppressions as unused.
# ruff: noqa: ANN001, ANN002, ANN003, ANN201, ANN202, PLR0913, PLR0917
# ruff: noqa: PT009, PT027, RUF100
"""Security contract for the publisher-only GHCR workflow.

The workflow must verify a signed release and publish the image; it must never
assemble the rootfs, hold the production signing key, or write releases. These
tests pin that shape so a later edit cannot quietly widen the lane.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import yaml

PROJECT = Path(__file__).resolve().parents[1]
WORKFLOW = PROJECT / ".github/workflows/container-images.yml"
CHECKOUT_PIN = "11bd71901bbe5b1630ceea73d27597364c9af683"
COSIGN_INSTALLER_PIN = "881c63bd87e38389154debd8331404ce7ca8a3ab"


class ContainerReleaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        # PyYAML parses the YAML 1.1 `on` key as the boolean True.
        if True in cls.document:
            cls.document["on"] = cls.document.pop(True)
        cls.job = cls.document["jobs"]["publish"]
        cls.steps = cls.job["steps"]
        cls.text = json.dumps(cls.document, sort_keys=True)

    def step_using(self, prefix):
        return next(
            step for step in self.steps if step.get("uses", "").startswith(prefix)
        )

    def test_triggers_are_release_published_and_dispatch_only(self):
        triggers = self.document["on"]
        self.assertEqual(set(triggers), {"release", "workflow_dispatch"})
        self.assertEqual(triggers["release"]["types"], ["published"])
        release_tag = triggers["workflow_dispatch"]["inputs"]["release_tag"]
        self.assertTrue(release_tag["required"] is True)
        self.assertEqual(release_tag["type"], "string")

    def test_permissions_are_exactly_the_publisher_set(self):
        self.assertEqual(
            self.document["permissions"],
            {"contents": "read", "packages": "write", "id-token": "write"},
        )
        self.assertNotIn("permissions", self.job)

    def test_concurrency_serializes_without_cancelling(self):
        concurrency = self.document["concurrency"]
        self.assertEqual(concurrency["group"], "container-images-publish")
        self.assertTrue(concurrency["cancel-in-progress"] is False)

    def test_actions_are_pinned_to_the_reviewed_commits(self):
        pins = {}
        for step in self.steps:
            uses = step.get("uses", "")
            if not uses or uses.startswith("./"):
                continue
            self.assertRegex(uses, r"^[^@]+@[0-9a-f]{40}$")
            name, sha = uses.split("@")
            pins[name] = sha
        self.assertEqual(pins["actions/checkout"], CHECKOUT_PIN)
        self.assertEqual(pins["sigstore/cosign-installer"], COSIGN_INSTALLER_PIN)
        installer = self.step_using("sigstore/cosign-installer@")
        self.assertEqual(installer["with"]["cosign-release"], "v3.1.6")

    def test_checkout_uses_the_default_branch_without_credentials(self):
        checkout = self.step_using("actions/checkout@")
        self.assertEqual(
            checkout["with"]["ref"], "${{ github.event.repository.default_branch }}"
        )
        self.assertTrue(checkout["with"]["persist-credentials"] is False)

    def test_job_guard_and_runner(self):
        self.assertEqual(
            self.job["if"],
            "github.event_name == 'workflow_dispatch' || "
            "startsWith(github.event.release.tag_name, 'bootstrap-')",
        )
        self.assertEqual(self.job["runs-on"], "ubuntu-24.04")

    def test_publish_path_verifies_signs_and_gates_aliases(self):
        for needle in (
            "verify-container-release-assets.sh",
            "skopeo copy",
            "--preserve-digests",
            "cosign sign",
            "cosign verify",
            "--certificate-identity-regexp",
            "--certificate-oidc-issuer",
            "https://token.actions.githubusercontent.com",
            "bootstrap-[0-9]{8}",
            "startsWith(github.event.release.tag_name, 'bootstrap-')",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)

    def test_registry_credentials_reach_skopeo_and_cosign(self):
        login = next(step for step in self.steps if step.get("name") == "Log in to GHCR")
        self.assertEqual(login["env"]["DOCKER_CONFIG"], "${{ runner.temp }}/docker")
        # skopeo reads REGISTRY_AUTH_FILE; cosign (go-containerregistry) reads
        # DOCKER_CONFIG, so exporting only the former leaves cosign anonymous.
        self.assertIn('echo "DOCKER_CONFIG=$DOCKER_CONFIG" >> "$GITHUB_ENV"', login["run"])
        self.assertIn(
            'echo "REGISTRY_AUTH_FILE=$DOCKER_CONFIG/config.json" >> "$GITHUB_ENV"',
            login["run"],
        )

    def test_job_never_builds_or_holds_signing_material(self):
        for needle in (
            "build-container-base.py",
            "buildah",
            "sudo unshare",
            "DEVARIO_GNUPGHOME",
            "DEVARIO_SIGNING_KEY",
            "--sign",
        ):
            with self.subTest(needle=needle):
                self.assertNotIn(needle, self.text)


if __name__ == "__main__":
    unittest.main()
