"""Discover complete Windows build toolchains without relying on the host."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.checks import dev_environment


LLVM = ("clang.exe", "llvm-rc.exe", "lld-link.exe")
JDK = ("java.exe", "javac.exe")


def install(directory, *names):
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).touch()
    return directory


class DevEnvironmentTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        programs = self.root / "Program Files"
        studio = programs / "Huawei/DevEco Studio"
        self.studio_llvm = studio / "sdk/default/openharmony/native/llvm/bin"
        self.studio_jdk = studio / "jbr/bin"
        self.path_bin = self.root / "path"
        stack.enter_context(patch("sys.platform", "win32"))
        stack.enter_context(patch("os.environ", {"PATH": str(self.path_bin)}))
        stack.enter_context(patch("shutil.which", side_effect=self.which))
        stack.enter_context(patch.object(dev_environment, "_windows_roots", return_value=[programs]))

    def which(self, name):
        executable = self.path_bin / Path(name).with_suffix(".exe")
        return str(executable) if executable.is_file() else None

    def tearDown(self):
        self.assertEqual(os.environ.get("PATH"), str(self.path_bin))

    def test_explicit_toolchains_take_priority_over_path(self):
        install(self.path_bin, *LLVM, *JDK)
        llvm = install(self.root / "custom llvm", *LLVM)
        jdk = install(self.root / "custom jdk/bin", *JDK)
        os.environ["PERFCOLLECT_LLVM_BIN"] = str(llvm)
        os.environ["JAVA_HOME"] = str(jdk.parent)
        self.assertEqual(dev_environment.find_llvm_bin(), llvm)
        self.assertEqual(dev_environment.find_jdk_bin(), jdk)

    def test_complete_path_toolchains_take_priority_over_studio(self):
        install(self.studio_llvm, *LLVM)
        install(self.studio_jdk, *JDK)
        partial = install(self.root / "incomplete/bin", "llvm-rc.exe", "lld-link.exe", "java.exe")
        os.environ["PERFCOLLECT_LLVM_BIN"] = str(partial)
        os.environ["JAVA_HOME"] = str(partial.parent)
        install(self.path_bin, *LLVM, *JDK)
        self.assertEqual(dev_environment.find_llvm_bin(), self.path_bin)
        self.assertEqual(dev_environment.find_jdk_bin(), self.path_bin)

    def test_incomplete_path_toolchains_fall_back_to_deveco_studio(self):
        install(self.studio_llvm, *LLVM)
        install(self.studio_jdk, *JDK)
        install(self.path_bin, "javac.exe", "clang.exe")
        self.assertEqual(dev_environment.find_jdk_bin(), self.studio_jdk)
        for companion in ("llvm-rc.exe", "lld-link.exe"):
            with self.subTest(companion=companion):
                tool = self.path_bin / companion
                tool.touch()
                self.assertEqual(dev_environment.find_llvm_bin(), self.studio_llvm)
                tool.unlink()

    def test_java_and_javac_must_belong_to_the_same_installation(self):
        runtime = install(self.root / "runtime/bin", "java.exe")
        os.environ["JAVA_HOME"] = str(runtime.parent)
        install(self.path_bin, "javac.exe")
        self.assertIsNone(dev_environment.find_jdk_bin())

    def test_no_tools_available(self):
        self.assertIsNone(dev_environment.find_llvm_bin())
        self.assertIsNone(dev_environment.find_jdk_bin())
