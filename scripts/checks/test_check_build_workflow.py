#!/usr/bin/env python3
"""Behavior tests for the privileged build-workflow guard."""

from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts/checks/check_build_workflow.py"
WORKFLOW = ROOT / ".github/workflows/build.yml"
SETUP_FLUTTER_GIT = ROOT / ".github/actions/setup-flutter-git/action.yml"
WINDOWS_CMAKE = ROOT / "windows/CMakeLists.txt"


class BuildWorkflowGuardTest(unittest.TestCase):
    def _run(
        self,
        workflow: str,
        action: str | None = None,
        cmake: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="plezy-build-workflow-test-") as directory:
            # The checker resolves the shared bootstrap and the Windows CMake
            # file beside the workflow, so the fixture has to mirror the real
            # repository layout.
            github = Path(directory) / ".github"
            fixture = github / "workflows/build.yml"
            fixture.parent.mkdir(parents=True)
            fixture.write_text(workflow, encoding="utf-8")
            bootstrap = github / "actions/setup-flutter-git/action.yml"
            bootstrap.parent.mkdir(parents=True)
            bootstrap.write_text(action if action is not None else self._action(), encoding="utf-8")
            cmake_fixture = Path(directory) / "windows/CMakeLists.txt"
            cmake_fixture.parent.mkdir(parents=True)
            cmake_fixture.write_text(cmake if cmake is not None else self._cmake(), encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(CHECKER), str(fixture)],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
            )

    def _workflow(self) -> str:
        return WORKFLOW.read_text(encoding="utf-8")

    def _workflow_with_platforms(self) -> str:
        """The workflow with the commented-out Windows jobs restored.

        This fork builds no Windows, so those jobs are commented out between
        BEGIN/END markers. The fixtures below mutate assertions that only exist
        when the job does, so they start from the restored text. Markers keep
        this independent of git remotes, which a CI checkout does not have.
        """
        workflow = self._workflow()
        begin = workflow.find("  # BEGIN-WINDOWS")
        end = workflow.find("  # END-WINDOWS")
        if begin < 0 or end < 0:
            return workflow
        block = workflow[begin:end]
        restored = "\n".join(
            line[2:] if line.startswith("# ") else ("" if line == "#" else line)
            for line in block.split("\n")
        )
        # drop the marker/comment header, keep the restored jobs
        restored = restored[restored.index("  build-windows:") :] if "  build-windows:" in restored else restored
        merged = workflow[:begin] + restored + workflow[end:]
        # create-release must again list and gate the jobs we just restored,
        # exactly as the shared workflow does.
        merged = merged.replace(
            "    # build-windows / package-windows are commented out in this fork.\n"
            "    needs: [validate-trusted-ref, build-android, build-ios, build-macos, build-linux]",
            "    needs: [validate-trusted-ref, build-android, build-ios, build-macos, build-windows, package-windows, build-linux]",
        )
        merged = merged.replace(
            "needs['build-macos'].result == 'success' && needs['build-linux'].result == 'success' &&",
            "needs['build-macos'].result == 'success' && needs['build-linux'].result == 'success' && "
            "(needs['build-windows'].result == 'success' || needs['build-windows'].result == 'skipped') && "
            "(inputs.build_windows || startsWith(github.ref, 'refs/tags/v')) &&",
        )
        return merged

    def _action(self) -> str:
        return SETUP_FLUTTER_GIT.read_text(encoding="utf-8")

    def _cmake(self) -> str:
        return WINDOWS_CMAKE.read_text(encoding="utf-8")

    def test_locked_root_signer_passes(self) -> None:
        result = self._run(self._workflow_with_platforms())

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("architecture matrix checks passed", result.stdout)

    def test_windows_arm_flutter_without_release_tag_is_rejected(self) -> None:
        action = self._action().replace(
            'git -C $root fetch --depth 1 origin "refs/tags/${version}:refs/tags/${version}"',
            "git -C $root fetch --depth 1 origin 6655482ec06e547f90abf8ae7590466f4415978d",
            1,
        )
        self.assertNotEqual(action, self._action(), "fixture mutation no longer matches the action")

        result = self._run(self._workflow(), action)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refs/tags/${version}", result.stderr)

    def test_mutable_download_in_signing_step_is_rejected(self) -> None:
        workflow = self._workflow_with_platforms().replace(
            "          try {\n",
            "          Invoke-WebRequest -Uri https://raw.githubusercontent.com/example/main/sign.dart -OutFile sign.dart\n"
            "          try {\n",
            1,
        )

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mutable or ad-hoc input: raw.githubusercontent.com", result.stderr)
        self.assertIn("mutable or ad-hoc input: invoke-webrequest", result.stderr)

    def test_inline_dependency_resolution_in_signing_step_is_rejected(self) -> None:
        workflow = self._workflow_with_platforms().replace(
            "          try {\n",
            "          Set-Content -Path pubspec.yaml -Value 'dependencies: {}'\n"
            "          dart pub get\n"
            "          try {\n",
            1,
        )

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mutable or ad-hoc input: pubspec.yaml", result.stderr)
        self.assertIn("mutable or ad-hoc input: dart pub get", result.stderr)

    def test_downloaded_signer_execution_is_rejected(self) -> None:
        workflow = self._workflow_with_platforms().replace(
            "dart run auto_updater:sign_update plezy-windows-installer.exe $keyPath",
            "dart run sign.dart plezy-windows-installer.exe $keyPath",
            1,
        )

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must execute the locked auto_updater package", result.stderr)

    def test_unlocked_install_is_rejected(self) -> None:
        prefix, package_and_after = self._workflow_with_platforms().split("  package-windows:\n", 1)
        workflow = prefix + "  package-windows:\n" + package_and_after.replace(
            "flutter pub get --enforce-lockfile --no-example",
            "flutter pub get",
            1,
        )

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("enforced root dependency lock", result.stderr)

    def test_missing_finally_cleanup_is_rejected(self) -> None:
        workflow = self._workflow_with_platforms().replace("          } finally {\n", "          }\n", 1)

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cleanup must run from a finally block", result.stderr)

    def test_libmpv_cache_without_lock_identity_is_rejected(self) -> None:
        workflow = self._workflow_with_platforms().replace(
            "hashFiles('mpv-build.lock.json')",
            "hashFiles('linux/packaging/native-inputs.json')",
            1,
        )

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mpv-build lock", result.stderr)

    def test_windows_native_cache_without_lock_identity_is_rejected(self) -> None:
        workflow = self._workflow_with_platforms().replace(
            "hashFiles('windows/CMakeLists.txt', 'mpv-build.lock.json')",
            "hashFiles('windows/CMakeLists.txt')",
            1,
        )

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Windows native cache identity", result.stderr)

    def test_windows_cmake_with_literal_checksum_is_rejected(self) -> None:
        cmake = self._cmake().replace(
            'string(JSON MPV_SHA256 GET "${MPV_LOCK}" artifacts windows assets "${MPV_ARCH}" checksum)',
            'set(MPV_SHA256 "94c0e4d27794fb3bb754b0c62409c6b0cf17161fbafa16c3213d0239821a6836")',
            1,
        )
        self.assertNotEqual(cmake, self._cmake())

        result = self._run(self._workflow_with_platforms(), cmake=cmake)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a literal", result.stderr)

    def test_linux_fetch_without_shared_script_is_rejected(self) -> None:
        workflow = self._workflow().replace(
            "python3 scripts/fetch_linux_libmpv.py --dest libmpv-prefix",
            "tar --zstd -xf libmpv.tar.zst -C libmpv-prefix",
            1,
        )

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fetch_linux_libmpv.py", result.stderr)

    def test_draft_release_without_explicit_tag_is_rejected(self) -> None:
        # A release must be gated on an explicit tag - the dispatch input, or a
        # `v*` ref in a tree that also publishes from tag pushes. Drop whichever
        # form the workflow uses and publication has no tag requirement at all.
        workflow, removed = re.subn(
            r" && \(inputs\.release_tag != ''( \|\| startsWith\(github\.ref, 'refs/tags/v'\))?\)",
            "",
            self._workflow(),
            count=1,
        )
        if removed == 0:
            workflow, removed = re.subn(r" && inputs\.release_tag != ''", "", self._workflow(), count=1)
        self.assertEqual(removed, 1, "fixture mutation no longer matches workflow")

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must require an explicit release tag", result.stderr)

    def test_release_run_without_tagged_name_is_rejected(self) -> None:
        # A release must be named after the tag it publishes, from the dispatch
        # input. Strip that and a run is only identified by its SHA.
        workflow = re.sub(
            r"(?m)^run-name: .*$",
            "run-name: Build ${{ github.sha }}",
            self._workflow(),
            count=1,
        )
        self.assertNotEqual(workflow, self._workflow(), "fixture mutation no longer matches workflow")

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must expose their tag in the run name", result.stderr)

    def test_release_tag_without_exact_target_is_rejected(self) -> None:
        workflow = self._workflow().replace(
            "          target_commitish: ${{ github.sha }}\n",
            "",
            1,
        )
        self.assertNotEqual(workflow, self._workflow(), "fixture mutation no longer matches workflow")

        result = self._run(workflow)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must target the exact build commit", result.stderr)



if __name__ == "__main__":
    unittest.main()
