#!/usr/bin/env python3
"""Regression checks for Go toolchain and release image security alignment."""
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILDER_PATHS = (
    "apps/work-items/api/Dockerfile",
    "apps/work-items/worker/Dockerfile",
)
DEPENDENCIES = {
    "golang.org/x/crypto": "v0.60.0",
    "golang.org/x/net": "v0.64.0",
    "golang.org/x/sync": "v0.25.0",
    "golang.org/x/sys": "v0.50.0",
    "golang.org/x/text": "v0.44.0",
}
BUILDER_RE = re.compile(
    r"(?m)^FROM\s+golang:(\d+\.\d+\.\d+)-alpine@sha256:([0-9a-f]{64})\s+AS\s+build\s*$"
)


def check_alignment(root=ROOT):
    module = (root / "apps/work-items/go.mod").read_text()
    match = re.search(r"(?m)^toolchain\s+go(\d+\.\d+\.\d+)\s*$", module)
    if not match:
        raise ValueError("apps/work-items/go.mod must pin an exact Go toolchain")
    expected = match.group(1)
    images = []
    for relative in BUILDER_PATHS:
        text = (root / relative).read_text()
        image = BUILDER_RE.search(text)
        if not image:
            raise ValueError(f"{relative} must pin a versioned Go Alpine builder by digest")
        images.append((relative, image.group(1), image.group(2)))
    errors = [f"{path}: Go {version} does not match module toolchain {expected}"
              for path, version, _ in images if version != expected]
    if len({digest for _, _, digest in images}) != 1:
        errors.append("API and worker builders must use the same Go image digest")
    if errors:
        raise ValueError("\n".join(errors))
    return expected, images[0][2]


def check_runtime_bases(root=ROOT):
    bases = set()
    for relative in BUILDER_PATHS:
        found = re.search(r"(?m)^FROM\s+(alpine:\d+\.\d+@sha256:[0-9a-f]{64})\s+AS\s+runtime\s*$",
                          (root / relative).read_text())
        if not found:
            raise ValueError(f"{relative} must pin its Alpine runtime base by digest")
        bases.add(found.group(1))
    if len(bases) != 1:
        raise ValueError("API and worker must share one runtime base image")
    return bases.pop()


def check_dependency_pins(root=ROOT):
    module = (root / "apps/work-items/go.mod").read_text()
    sums = (root / "apps/work-items/go.sum").read_text().splitlines()
    for name, version in DEPENDENCIES.items():
        if not re.search(rf"(?m)^\s*{re.escape(name)}\s+{re.escape(version)}(?:\s|$)", module):
            raise ValueError(f"go.mod must pin {name} {version}")
        for suffix in ("", "/go.mod"):
            prefix = f"{name} {version}{suffix} h1:"
            if not any(line.startswith(prefix) for line in sums):
                raise ValueError(f"go.sum is missing the checksum for {name} {version}{suffix}")
    if any(line.startswith("golang.org/x/net v0.62.0 h1:") for line in sums):
        raise ValueError("go.sum still contains the vulnerable x/net v0.62.0 content checksum")


def check_runtime_image_gates(root=ROOT):
    workflow = (root / ".github/workflows/work-items-ci.yml").read_text()
    gate = (root / "tools/delivery-image-gate").read_text()
    required_images = (
        'tools/delivery-image-gate "zero-to-prod-work-items-api:',
        'tools/delivery-image-gate "zero-to-prod-work-items-worker:',
    )
    missing = [image for image in required_images if image not in workflow]
    if missing:
        raise ValueError("CI must scan both release images with delivery-image-gate")
    if "'--scanners','vuln'" not in gate or "'--severity','HIGH,CRITICAL'" not in gate or "'--exit-code','1'" not in gate:
        raise ValueError("delivery-image-gate must fail on HIGH/CRITICAL vulnerabilities")
    return True


def check_ci_working_directory(root=ROOT):
    workflow = (root / ".github/workflows/work-items-ci.yml").read_text()
    step = re.search(
        r"(?ms)^\s*- name: Verify Go toolchain alignment\n"
        r"\s+working-directory:\s*([^\n]+)\n"
        r"\s+run:\s*python3 scripts/test-go-toolchain-alignment\.py\s*$",
        workflow,
    )
    if not step or step.group(1).strip() != ".":
        raise ValueError("alignment test must run from the repository root (a step working-directory is relative to the workspace)")
    if "working-directory: apps/work-items" not in workflow:
        raise ValueError("expected the backend job default working directory to be apps/work-items")
    for command in ("go mod tidy -diff", "go mod download", "go mod verify"):
        if command not in workflow:
            raise ValueError(f"CI must run {command} to validate Go module metadata")


class GoAlignmentTests(unittest.TestCase):
    def fixture(self):
        temp = tempfile.TemporaryDirectory()
        root = Path(temp.name)
        (root / "apps/work-items/api").mkdir(parents=True)
        (root / "apps/work-items/worker").mkdir(parents=True)
        (root / ".github/workflows").mkdir(parents=True)
        (root / "tools").mkdir()
        module_lines = ["module example.test/app", "toolchain go1.27.5", "require ("]
        sum_lines = []
        for name, version in DEPENDENCIES.items():
            module_lines.append(f"  {name} {version}")
            sum_lines.extend((f"{name} {version} h1:abc=", f"{name} {version}/go.mod h1:def="))
        module_lines.append(")")
        (root / "apps/work-items/go.mod").write_text("\n".join(module_lines) + "\n")
        (root / "apps/work-items/go.sum").write_text("\n".join(sum_lines) + "\n")
        for relative in BUILDER_PATHS:
            (root / relative).write_text(
                "FROM golang:1.27.5-alpine@sha256:" + "a" * 64 + " AS build\n"
            )
        (root / ".github/workflows/work-items-ci.yml").write_text(
            "defaults:\n  run:\n    working-directory: apps/work-items\n"
            "      - name: Verify Go toolchain alignment\n"
            "        working-directory: .\n"
            "        run: python3 scripts/test-go-toolchain-alignment.py\n"
            "      - name: Verify Go module metadata\n"
            "        run: |\n"
            "          go mod tidy -diff\n"
            "          go mod download\n"
            "          go mod verify\n"
            '          tools/delivery-image-gate "zero-to-prod-work-items-api:${GITHUB_SHA}" /tmp/api\n'
            '          tools/delivery-image-gate "zero-to-prod-work-items-worker:${GITHUB_SHA}" /tmp/worker\n'
        )
        (root / "tools/delivery-image-gate").write_text(
            "scan('--scanners','vuln','--severity','HIGH,CRITICAL','--exit-code','1')\n"
        )
        return temp, root

    def test_current_toolchain_builders_and_runtime_gates_are_aligned(self):
        version, _digest = check_alignment()
        self.assertEqual(version, "1.27.5")
        check_dependency_pins()
        self.assertTrue(check_runtime_image_gates())

    def test_rejects_builder_toolchain_drift(self):
        temp, root = self.fixture()
        with temp:
            (root / BUILDER_PATHS[1]).write_text(
                "FROM golang:1.27.4-alpine@sha256:" + "a" * 64 + " AS build\n"
            )
            with self.assertRaisesRegex(ValueError, "does not match module toolchain"):
                check_alignment(root)

    def test_runtime_bases_are_pinned_and_shared(self):
        check_runtime_bases()
        temp, root = self.fixture()
        with temp:
            for relative, digest in zip(BUILDER_PATHS, "cd"):
                (root / relative).write_text(f"FROM alpine:3.25@sha256:{digest * 64} AS runtime\n")
            with self.assertRaisesRegex(ValueError, "share one runtime base"):
                check_runtime_bases(root)
            (root / BUILDER_PATHS[0]).write_text("FROM alpine:3.25 AS runtime\n")
            with self.assertRaisesRegex(ValueError, "by digest"):
                check_runtime_bases(root)

    def test_rejects_stale_x_net_pin_or_missing_checksum(self):
        temp, root = self.fixture()
        with temp:
            module = root / "apps/work-items/go.mod"
            module.write_text(module.read_text() + "require golang.org/x/net v0.64.0\n")
            check_dependency_pins(root)
            module.write_text(module.read_text().replace("v0.64.0", "v0.62.0"))
            with self.assertRaisesRegex(ValueError, "must pin golang.org/x/net v0.64.0"):
                check_dependency_pins(root)
            module.write_text(module.read_text().replace("v0.62.0", "v0.64.0"))
            sums = root / "apps/work-items/go.sum"
            sums.write_text("\n".join(line for line in sums.read_text().splitlines()
                                       if not line.startswith("golang.org/x/net v0.64.0/go.mod ")) + "\n")
            with self.assertRaisesRegex(ValueError, "missing the checksum"):
                check_dependency_pins(root)

    def test_rejects_unpinned_or_different_builder_digest(self):
        temp, root = self.fixture()
        with temp:
            (root / BUILDER_PATHS[0]).write_text("FROM golang:1.27.5-alpine AS build\n")
            with self.assertRaisesRegex(ValueError, "pin.*by digest"):
                check_alignment(root)
            (root / BUILDER_PATHS[0]).write_text(
                "FROM golang:1.27.5-alpine@sha256:" + "b" * 64 + " AS build\n"
            )
            with self.assertRaisesRegex(ValueError, "same Go image digest"):
                check_alignment(root)

    def test_runtime_gate_covers_both_images_with_unchanged_severity_bar(self):
        temp, root = self.fixture()
        with temp:
            self.assertTrue(check_runtime_image_gates(root))
            workflow = root / ".github/workflows/work-items-ci.yml"
            original_workflow = workflow.read_text()
            workflow.write_text(original_workflow.replace(
                "zero-to-prod-work-items-worker:", "zero-to-prod-work-items-worker-removed:", 1
            ))
            with self.assertRaisesRegex(ValueError, "scan both release images"):
                check_runtime_image_gates(root)
            workflow.write_text(original_workflow)
            gate = root / "tools/delivery-image-gate"
            gate.write_text("scan('--scanners','vuln','--severity','HIGH','--exit-code','1')\n")
            with self.assertRaisesRegex(ValueError, "HIGH/CRITICAL"):
                check_runtime_image_gates(root)

    def test_ci_alignment_step_runs_at_repository_root(self):
        temp, root = self.fixture()
        with temp:
            check_ci_working_directory(root)
            workflow = root / ".github/workflows/work-items-ci.yml"
            workflow.write_text(workflow.read_text().replace("working-directory: .\n", "working-directory: ../..\n"))
            with self.assertRaisesRegex(ValueError, "repository root"):
                check_ci_working_directory(root)

    def test_ci_module_integrity_checks_cannot_be_removed(self):
        temp, root = self.fixture()
        with temp:
            check_ci_working_directory(root)
            workflow = root / ".github/workflows/work-items-ci.yml"
            workflow.write_text(workflow.read_text().replace("go mod verify", "go mod list"))
            with self.assertRaisesRegex(ValueError, "go mod verify"):
                check_ci_working_directory(root)


if __name__ == "__main__":
    unittest.main()
