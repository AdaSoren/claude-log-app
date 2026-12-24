"""Tests for the build-gate settings (dotnet-gated) in config.json and the
dotnet-gated script reading them. Uses temp config dirs and a fake `dotnet`
on PATH with a private lock file, so no real build or the real
/tmp/dotnet-build.lock is touched."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude_log_app import config  # noqa: E402

GATED = "/home/se5a/.local/bin/dotnet-gated"
KEYS = config.GATE_KEYS


class ConfigBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gate-cfg-")
        self.dir = Path(self.tmp.name)
        self.old = os.environ.get("CLAUDE_LOG_APP_CONFIG_DIR")
        os.environ["CLAUDE_LOG_APP_CONFIG_DIR"] = str(self.dir / "config")

    def tearDown(self):
        if self.old is None:
            os.environ.pop("CLAUDE_LOG_APP_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_LOG_APP_CONFIG_DIR"] = self.old
        self.tmp.cleanup()

    def write(self, data):
        d = self.dir / "config"
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.json").write_text(data if isinstance(data, str) else json.dumps(data))

    def on_disk(self):
        return json.loads((self.dir / "config" / "config.json").read_text())

    def vals(self, cfg=None):
        return config.gate_values(cfg if cfg is not None else config.load_config())


class TestGateConfig(ConfigBase):
    def test_defaults(self):
        self.assertEqual(self.vals(), (2500, 180, 2))
        self.assertEqual(config.gate_preset(config.load_config()), "custom")

    def test_clamping(self):
        self.write({KEYS[0]: -5, KEYS[1]: -1, KEYS[2]: 0})
        self.assertEqual(self.vals(), (0, 0, 1))
        self.write({KEYS[0]: 10 ** 9, KEYS[1]: 10 ** 9, KEYS[2]: 64})
        self.assertEqual(self.vals(), (1_000_000, 86_400, 16))
        self.write({KEYS[0]: "abc", KEYS[1]: None, KEYS[2]: True})
        self.assertEqual(self.vals(), (2500, 180, 2))
        self.write({KEYS[0]: "3000", KEYS[1]: 12.9, KEYS[2]: "4"})
        self.assertEqual(self.vals(), (3000, 12, 4))

    def test_broken_file_gives_defaults(self):
        self.write("{not json")
        cfg = config.load_config()
        self.assertIn("_error", cfg)
        self.assertEqual(self.vals(cfg), (2500, 180, 2))

    def test_save_clamps_and_keeps_other_keys(self):
        self.write({"idleSeconds": 99, "webhooks": {"marie": {"url": "x"}}, KEYS[2]: 3})
        config.update_gate_settings(**{KEYS[0]: -7, KEYS[2]: 40})
        d = self.on_disk()
        self.assertEqual((d[KEYS[0]], d[KEYS[1]], d[KEYS[2]]), (0, 180, 16))
        self.assertEqual(d["idleSeconds"], 99)
        self.assertEqual(d["webhooks"], {"marie": {"url": "x"}})

    def test_update_refuses_to_overwrite_broken_file(self):
        self.write("{not json")
        with self.assertRaises(ValueError):
            config.update_gate_settings(**{KEYS[0]: 1})
        self.assertEqual((self.dir / "config" / "config.json").read_text(), "{not json")

    def test_presets(self):
        self.assertEqual(config.GATE_PRESETS["background"], (4000, 180, 2))
        self.assertEqual(config.GATE_PRESETS["away"], (1500, 60, 6))
        for name in ("background", "away"):
            config.apply_gate_preset({}, name)       # does not raise
            config.update_gate_settings(**dict(zip(KEYS, config.GATE_PRESETS[name])))
            cfg = config.load_config()
            self.assertEqual(self.vals(cfg), config.GATE_PRESETS[name])
            self.assertEqual(config.gate_preset(cfg), name)
            d = self.on_disk()
            self.assertEqual(tuple(d[k] for k in KEYS), config.GATE_PRESETS[name])
        # editing one value -> custom
        config.update_gate_settings(**{KEYS[2]: 5})
        self.assertEqual(config.gate_preset(config.load_config()), "custom")


@unittest.skipUnless(os.path.exists(GATED), "dotnet-gated not installed")
class TestDotnetGated(ConfigBase):
    def setUp(self):
        super().setUp()
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        fake = self.bin / "dotnet"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$FAKE_DOTNET_LOG"\n')
        fake.chmod(0o755)
        self.log = self.dir / "dotnet.log"
        self.cfgdir = self.dir / "config"
        with open("/proc/meminfo") as mf:
                self.avail_mb = int(next(l for l in mf if l.startswith("MemAvailable:"))
                            .split()[1]) // 1024

    def env(self, **extra):
        e = dict(os.environ)
        for k in ("DOTNET_GATED_MIN_MB", "DOTNET_GATED_MAX_WAIT_S", "DOTNET_GATED_CORES"):
            e.pop(k, None)
        e.update({
            "PATH": f"{self.bin}:{e.get('PATH', '')}",
            "FAKE_DOTNET_LOG": str(self.log),
            "DOTNET_GATED_LOCK": str(self.dir / "lock"),
            "CLAUDE_LOG_APP_CONFIG_DIR": str(self.cfgdir),
        })
        e.update({k: str(v) for k, v in extra.items()})
        return e

    def run_gated(self, *args, timeout=60, **extra):
        return subprocess.run([GATED, *args], env=self.env(**extra), capture_output=True,
                              text=True, timeout=timeout)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def high(self):
        """A min-RAM value above what is free, so the RAM wait would trigger."""
        return self.avail_mb + 20000

    def test_defaults_without_config(self):
        r = self.run_gated("build", "X.csproj")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), ["build --disable-build-servers -m:2 X.csproj"])

    def test_broken_config_uses_defaults(self):
        self.write("{broken")
        self.run_gated("test")
        self.assertEqual(self.calls(), ["test --disable-build-servers -m:2"])

    def test_reads_all_three_settings(self):
        self.write({KEYS[0]: 0, KEYS[1]: 180, KEYS[2]: 5})
        self.run_gated("build")
        self.run_gated("publish", "-m:3")             # explicit -m kept
        self.run_gated("restore", "/m:7")
        self.assertEqual(self.calls(), ["build --disable-build-servers -m:5",
                                        "publish --disable-build-servers -m:3",
                                        "restore --disable-build-servers /m:7"])

    def test_invalid_values_fall_back_or_clamp(self):
        self.write({KEYS[0]: "lots", KEYS[1]: "x", KEYS[2]: 0})
        self.run_gated("build")
        self.assertEqual(self.calls(), ["build --disable-build-servers -m:1"])

    def test_env_overrides_config(self):
        self.write({KEYS[0]: 0, KEYS[1]: 0, KEYS[2]: 5})
        self.run_gated("build", DOTNET_GATED_CORES=3)
        self.assertEqual(self.calls(), ["build --disable-build-servers -m:3"])

    def test_light_command_untouched(self):
        self.write({KEYS[2]: 5})
        self.run_gated("--version")
        self.assertEqual(self.calls(), ["--version"])

    def test_config_max_wait_zero_means_no_ram_wait(self):
        self.write({KEYS[0]: self.high(), KEYS[1]: 0, KEYS[2]: 2})
        t0 = time.time()
        r = self.run_gated("build", timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.time() - t0, 4)
        self.assertNotIn("waiting", r.stderr)

    def test_config_min_zero_disables_ram_wait(self):
        self.write({KEYS[0]: 0, KEYS[1]: 600, KEYS[2]: 2})
        r = self.run_gated("build", timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Low available RAM", r.stderr)

    def test_env_min_overrides_config_ram_rule(self):
        self.write({KEYS[0]: self.high(), KEYS[1]: 600, KEYS[2]: 2})
        r = self.run_gated("build", timeout=20, DOTNET_GATED_MIN_MB=0)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Low available RAM", r.stderr)

    def test_rereads_config_while_waiting_for_ram(self):
        if self.avail_mb < 100:
            self.skipTest("cannot tell")
        self.write({KEYS[0]: self.high(), KEYS[1]: 120, KEYS[2]: 2})
        p = subprocess.Popen([GATED, "build"], env=self.env(), stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(2)
            self.assertIsNone(p.poll(), "should be waiting for RAM")
            # like switching preset in the app: lower the threshold below free RAM
            self.write({KEYS[0]: 1, KEYS[1]: 120, KEYS[2]: 4})
            _, err = p.communicate(timeout=20)
        finally:
            if p.poll() is None:
                p.kill()
        self.assertIn("Low available RAM", err)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.calls(), ["build --disable-build-servers -m:4"])


if __name__ == "__main__":
    unittest.main()
