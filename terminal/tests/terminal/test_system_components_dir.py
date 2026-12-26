"""Read-only system component roots (STRATA_SYSTEM_COMPONENTS_DIR) beside the writable user components folder."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strata_control import components, engine_component as ec, shape_engine  # noqa: E402

WINDOWS = os.name == "nt"
HERE = components.host_platform()
PC = "linux-x86_64" if HERE == "macos-arm64" else HERE
EXE = "strata.exe" if WINDOWS else "strata"


def _make_package(
    dest_dir: Path,
    *,
    version: str = "0.1.96",
    platform: str = PC,
    backend: str = "hip",
    archs: tuple[str, ...] = ("gfx1201",),
    shape: str = "",
    entry: str = EXE,
    build_id: str = "nix-test-build",
    variant: str = "",
    min_runtime: str | None = None,
    features: list[str] | None = None,
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        entry: f"fake-{shape or 'main'}-{version}-{backend}".encode("utf-8"),
        "BUILD.json": json.dumps({"version": version, "archs": list(archs), "portable": True}).encode("utf-8"),
    }
    files = []
    for rel, data in payload.items():
        path = dest_dir / rel
        path.write_bytes(data)
        files.append({"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
    if not WINDOWS:
        (dest_dir / entry).chmod(0o755)
    comp_id = shape_engine.component_id(shape) if shape else ec.COMPONENT_ID
    manifest: dict = {
        "schema_version": ec.SCHEMA_VERSION,
        "id": comp_id,
        "name": comp_id,
        "version": version,
        "platform": platform,
        "backend": backend,
        "archs": list(archs),
        "min_driver": {},
        "build_id": build_id,
        "entrypoint": entry,
        "files": files,
        "signature": None,
    }
    if shape:
        manifest["shape"] = shape
    if variant:
        manifest["variant"] = variant
    if min_runtime:
        manifest["min_runtime"] = min_runtime
    if features:
        manifest["features"] = list(features)
    (dest_dir / ec.MANIFEST).write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    return dest_dir


def _chmod_tree(root: Path, *, writable: bool) -> None:
    if WINDOWS:
        return
    entries = list(root.rglob("*")) + [root]
    if writable:
        for p in reversed(entries):
            if p.is_symlink():
                continue
            mode = p.stat().st_mode
            p.chmod(mode | stat.S_IWUSR)
    else:
        for p in entries:
            if p.is_symlink():
                continue
            mode = p.stat().st_mode
            p.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


class SystemComponentsDirTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="strata-syscomp-")
        self.root = Path(self.tmp.name)
        self.user_dir = self.root / "user-components"
        self.user_dir.mkdir()
        self.sys_root = self.root / "sys-components"
        self.sys_root.mkdir()
        self.readonly_trees: list[Path] = []
        self.addCleanup(self._cleanup)
        if PC != HERE:
            patcher = mock.patch.object(ec, "host_platform", return_value=PC)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _cleanup(self):
        for tree in self.readonly_trees:
            if tree.exists():
                _chmod_tree(tree, writable=True)
        self.tmp.cleanup()

    def _lock_readonly(self, tree: Path) -> None:
        self.readonly_trees.append(tree)
        _chmod_tree(tree, writable=False)

    def test_readonly_system_root_main_and_shape_engine(self):
        main_pkg = _make_package(
            self.sys_root / "engine" / f"0.1.96-{PC}-hip",
            version="0.1.96",
            backend="hip",
            archs=("gfx1201",),
        )
        shape_pkg = _make_package(
            self.sys_root / "shapes" / "q4_lite" / "engine" / f"0.1.96-{PC}-hip",
            version="0.1.96",
            backend="hip",
            archs=("gfx1201",),
            shape="q4_lite",
            min_runtime="0.1.84",
            features=["strata_on_main"],
        )
        self._lock_readonly(self.sys_root)

        env = {
            ec.ENV_DIR: str(self.user_dir),
            ec.ENV_SYSTEM_DIR: str(self.sys_root),
            ec.ENV_BACKEND: "hip",
            "STRATA_NO_AUTO_UPDATE": "1",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(ec, "hip_archs_present", return_value=["gfx1201"]), \
             mock.patch.object(ec, "hip_cards_present", return_value=[{"index": 0, "arch": "gfx1201", "vram_gb": 16.0, "cus": 64}]), \
             mock.patch.object(ec, "runtime_version", return_value="0.1.96"):
            found, problems = ec.scan()
            self.assertEqual(problems, [])
            self.assertEqual([item.root for item in found], [main_pkg])
            self.assertEqual(ec.newest_installed_version(), "0.1.96")

            resolved = ec.resolve(full=True, target=PC)
            self.assertEqual(resolved.root, main_pkg)
            self.assertEqual(resolved.exe, main_pkg / EXE)

            expanded_main = ec.expand("component:strata-engine", full=True)
            self.assertEqual(Path(expanded_main), main_pkg / EXE)

            expanded_shape = ec.expand("component:strata-q4-lite", full=True)
            self.assertEqual(Path(expanded_shape), shape_pkg / EXE)

            self.assertEqual(shape_engine.installed_shapes(), ["q4_lite"])
            self.assertEqual([item.root for item in shape_engine.installed("q4_lite")], [shape_pkg])
            self.assertEqual(shape_engine.find("q4_lite", full=True).root, shape_pkg)

            rep = ec.status(full=True)
            self.assertTrue(rep["usable"])
            self.assertEqual(rep["problems"], [])
            self.assertEqual(Path(rep["engine"]["root"]), main_pkg)
            self.assertEqual(len(rep.get("shapes", [])), 1)
            self.assertEqual(rep["shapes"][0]["shape"], "q4_lite")
            self.assertTrue(rep["shapes"][0]["usable"])

            ensured = shape_engine.ensure("q4_lite", "http://127.0.0.1:1/never-fetched", automatic=True)
            self.assertEqual(ensured, shape_pkg / EXE)

    @unittest.skipIf(WINDOWS, "symlink package root test targets POSIX/Nix layout")
    def test_symlinked_package_directories_verify_full(self):
        store_main = _make_package(
            self.root / "nix-store-main" / f"0.1.96-{PC}-hip",
            version="0.1.96",
            backend="hip",
            archs=("gfx1201",),
        )
        store_shape = _make_package(
            self.root / "nix-store-q4lite" / f"0.1.96-{PC}-hip",
            version="0.1.96",
            backend="hip",
            archs=("gfx1201",),
            shape="q4_lite",
        )
        (self.sys_root / "engine").mkdir(parents=True)
        (self.sys_root / "engine" / store_main.name).symlink_to(store_main)
        (self.sys_root / "shapes" / "q4_lite" / "engine").mkdir(parents=True)
        (self.sys_root / "shapes" / "q4_lite" / "engine" / store_shape.name).symlink_to(store_shape)
        self._lock_readonly(store_main.parent)
        self._lock_readonly(store_shape.parent)
        self._lock_readonly(self.sys_root)

        env = {
            ec.ENV_DIR: str(self.user_dir),
            ec.ENV_SYSTEM_DIR: str(self.sys_root),
            ec.ENV_BACKEND: "hip",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(ec, "hip_archs_present", return_value=["gfx1201"]), \
             mock.patch.object(ec, "runtime_version", return_value="0.1.96"):
            chosen = ec.resolve(full=True, target=PC)
            self.assertEqual(chosen.exe.resolve(), (store_main / EXE).resolve())
            chosen_shape = shape_engine.find("q4_lite", full=True)
            self.assertEqual(chosen_shape.exe.resolve(), (store_shape / EXE).resolve())

    def test_explicit_staging_or_custom_root_does_not_scan_system_dirs(self):
        _make_package(self.sys_root / "engine" / f"0.1.96-{PC}-hip", version="0.1.96", backend="hip", archs=("gfx1201",))
        _make_package(
            self.sys_root / "shapes" / "q4_lite" / "engine" / f"0.1.96-{PC}-hip",
            version="0.1.96",
            backend="hip",
            archs=("gfx1201",),
            shape="q4_lite",
        )
        staging = self.user_dir / ".s" / "deadbeef"
        staging.mkdir(parents=True)

        env = {
            ec.ENV_DIR: str(self.user_dir),
            ec.ENV_SYSTEM_DIR: str(self.sys_root),
            ec.ENV_BACKEND: "hip",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(ec, "hip_archs_present", return_value=["gfx1201"]):
            self.assertEqual(ec.scan(staging), ([], []))
            with self.assertRaises(ec.EngineMissing):
                ec.resolve(staging, backend="hip", target=PC)
            self.assertEqual(shape_engine.installed_shapes(staging), [])
            self.assertEqual(shape_engine.installed("q4_lite", staging), [])

    def test_multiple_system_roots_and_user_precedence(self):
        sys1 = self.root / "sys1"
        sys2 = self.root / "sys2"
        pkg_sys1 = _make_package(sys1 / "engine" / f"0.1.95-{PC}-hip", version="0.1.95", backend="hip", archs=("gfx1201",))
        pkg_sys2 = _make_package(sys2 / "engine" / f"0.1.96-{PC}-hip", version="0.1.96", backend="hip", archs=("gfx1201",))
        env = {
            ec.ENV_DIR: str(self.user_dir),
            ec.ENV_SYSTEM_DIR: os.pathsep.join([str(sys1), str(sys2), str(sys1)]),
            ec.ENV_BACKEND: "hip",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(ec, "hip_archs_present", return_value=["gfx1201"]), \
             mock.patch.object(ec, "runtime_version", return_value="0.1.96"):
            found, _ = ec.scan()
            self.assertEqual([item.root for item in found], [pkg_sys1, pkg_sys2])
            self.assertEqual(ec.resolve(full=True, target=PC).root, pkg_sys2)

            # Equal-version package in user dir takes deterministic precedence over system dir.
            pkg_user = _make_package(self.user_dir / "engine" / f"0.1.96-{PC}-hip", version="0.1.96", backend="hip", archs=("gfx1201",))
            self.assertEqual(ec.resolve(full=True, target=PC).root, pkg_user)

            # Pinned folder in user .updates/state.json overrides newer version.
            state_dir = self.user_dir / ".updates"
            state_dir.mkdir(exist_ok=True)
            (state_dir / "state.json").write_text(json.dumps({"engine": {"pinned": pkg_sys1.name}}), encoding="utf-8")
            self.assertEqual(ec.resolve(full=True, target=PC).root, pkg_sys1)

    def test_shape_prune_ignores_readonly_system_engines(self):
        sys_pkg = _make_package(
            self.sys_root / "shapes" / "q4_lite" / "engine" / f"0.1.90-{PC}-hip",
            version="0.1.90",
            backend="hip",
            archs=("gfx1201",),
            shape="q4_lite",
        )
        self._lock_readonly(self.sys_root)
        user_shape_root = shape_engine.root("q4_lite", self.user_dir)
        _make_package(user_shape_root / "engine" / f"0.1.94-{PC}-hip", version="0.1.94", backend="hip", archs=("gfx1201",), shape="q4_lite")
        _make_package(user_shape_root / "engine" / f"0.1.95-{PC}-hip", version="0.1.95", backend="hip", archs=("gfx1201",), shape="q4_lite")
        keep = _make_package(user_shape_root / "engine" / f"0.1.96-{PC}-hip", version="0.1.96", backend="hip", archs=("gfx1201",), shape="q4_lite")

        env = {
            ec.ENV_DIR: str(self.user_dir),
            ec.ENV_SYSTEM_DIR: str(self.sys_root),
            ec.ENV_BACKEND: "hip",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            removed = shape_engine._prune(user_shape_root, "q4_lite", keep.name)
            self.assertEqual(removed, [f"0.1.94-{PC}-hip"])
            self.assertTrue(sys_pkg.exists())


if __name__ == "__main__":
    unittest.main()
