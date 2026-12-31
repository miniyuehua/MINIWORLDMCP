"""Setuptools hook: bundle ships a Windows x64 native DLL, so wheels must be tagged win_amd64.

Without this, setuptools emits a ``py3-none-any`` wheel that pip happily installs on
Linux/macOS where ``mw_bridge.dll`` and the ctypes Win32 layer cannot run. Keeping the
standard flat (pure-layout) wheel layout while overriding ``get_tag`` ensures package files
land directly in site-packages / ``--target`` with no ``.data/purelib`` indirection.
"""
from __future__ import annotations

from setuptools import setup

try:
    from setuptools.command.bdist_wheel import bdist_wheel as _bdist_wheel
except ImportError:  # older setuptools / wheel package
    from wheel.bdist_wheel import bdist_wheel as _bdist_wheel


class bdist_wheel(_bdist_wheel):
    def get_tag(self):
        # Pure Python code (py3, not cp313, so other Python 3 versions can install it),
        # but platform-specific because of bundled mw_bridge.dll.
        return "py3", "none", "win_amd64"


setup(cmdclass={"bdist_wheel": bdist_wheel})
