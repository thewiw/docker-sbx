#!/usr/bin/env python3
"""Unit tests for docker-sbx-update-sandboxes.py (standard library only).

Covers the pure helpers the CLI relies on: list normalisation, argument parsing
(including the bash-compatible exit-2 messages), the apt chain, exec-flag
detection, and the three sandbox-name extraction paths. Nothing here needs a real
`sbx` or a sandbox.

    python3 -m unittest discover -s test -p 'test_*.py'
    (or, from inside test/:  python3 -m unittest test_update_sandboxes)
"""

import contextlib
import importlib.util
import io
import subprocess
import unittest
from pathlib import Path
from unittest import mock

# The module name has hyphens, so it cannot be imported by name. The script sits
# in the repository root, one level up from this test/ directory.
REPO = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "docker_sbx_update_sandboxes", REPO / "docker-sbx-update-sandboxes.py"
)
us = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(us)


class NormalizeListTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(us.normalize_list(""), [])

    def test_commas_and_spaces(self):
        self.assertEqual(us.normalize_list("bc,web-1"), ["bc", "web-1"])
        self.assertEqual(us.normalize_list("bc, web-1 , api"), ["bc", "web-1", "api"])

    def test_runs_of_whitespace_and_tabs(self):
        self.assertEqual(us.normalize_list("  a \t b  \n c "), ["a", "b", "c"])

    def test_order_and_duplicates_kept(self):
        # bash word-splits without de-duplicating, and the "Including N: a b c"
        # line prints them in order, duplicates included.
        self.assertEqual(us.normalize_list("b,a,b"), ["b", "a", "b"])


class CliTests(unittest.TestCase):
    def test_defaults(self):
        cfg = us.parse_args([], env={})
        self.assertEqual(cfg.include_raw, "")
        self.assertEqual(cfg.exclude_raw, "")
        self.assertEqual(cfg.dry_run, "0")
        self.assertEqual(cfg.cloud, "0")
        self.assertEqual(cfg.apt, "apt-get")
        self.assertEqual(cfg.sudo, "sudo")
        self.assertEqual(cfg.sbx_timeout, "120")
        self.assertEqual(cfg.apt_lock_timeout, "120")
        self.assertFalse(cfg.show_help)
        self.assertEqual(cfg.modules_raw, "")
        self.assertEqual(cfg.modules, list(us.MODULES))

    def test_help_flags(self):
        self.assertTrue(us.parse_args(["-h"], env={}).show_help)
        self.assertTrue(us.parse_args(["--help"], env={}).show_help)

    def test_dry_run_flag(self):
        self.assertEqual(us.parse_args(["--dry-run"], env={}).dry_run, "1")

    def test_dry_run_env(self):
        self.assertEqual(us.parse_args([], env={"DRY_RUN": "1"}).dry_run, "1")

    def test_include_forms(self):
        for argv in (["-i", "bc,web-1"], ["--include", "bc,web-1"], ["--include=bc,web-1"]):
            self.assertEqual(us.parse_args(argv, env={}).include, ["bc", "web-1"], argv)

    def test_exclude_forms(self):
        for argv in (["-x", "bc"], ["--exclude", "bc"], ["--exclude=bc"]):
            self.assertEqual(us.parse_args(argv, env={}).exclude, ["bc"], argv)

    def test_repeatable_and_merged_with_env(self):
        cfg = us.parse_args(["-i", "web-1", "-i", "api"], env={"INCLUDE": "bc"})
        self.assertEqual(cfg.include, ["bc", "web-1", "api"])

    def test_env_seeds_the_lists(self):
        cfg = us.parse_args([], env={"INCLUDE": "a,b", "SKIP_LIST": "c d"})
        self.assertEqual(cfg.include, ["a", "b"])
        self.assertEqual(cfg.exclude, ["c", "d"])

    def test_double_dash_is_ignored(self):
        cfg = us.parse_args(["--", "-i", "bc"], env={})
        self.assertEqual(cfg.include, ["bc"])

    def test_unknown_option_exits_2(self):
        with self.assertRaises(us.UsageError) as ctx:
            us.parse_args(["-z"], env={})
        self.assertEqual(str(ctx.exception), "unknown option: -z")

    def test_missing_value_exits_2(self):
        for argv in (["-i"], ["--exclude"]):
            with self.assertRaises(us.UsageError) as ctx:
                us.parse_args(argv, env={})
            self.assertEqual(str(ctx.exception), f"missing sandbox list after {argv[0]}")

    def test_modules_forms(self):
        for argv in (["-m", "claude,flutter"], ["--modules", "claude,flutter"],
                     ["--modules=claude,flutter"]):
            cfg = us.parse_args(argv, env={})
            self.assertEqual(cfg.modules, ["claude", "flutter"], argv)

    def test_modules_missing_value_exits_2(self):
        for argv in (["-m"], ["--modules"]):
            with self.assertRaises(us.UsageError) as ctx:
                us.parse_args(argv, env={})
            self.assertEqual(str(ctx.exception), f"missing module list after {argv[0]}")

    def test_modules_repeatable_and_merged_with_env(self):
        cfg = us.parse_args(["-m", "flutter", "-m", "claude"], env={"MODULES": "system"})
        self.assertEqual(cfg.modules, ["system", "claude", "flutter"])

    def test_unknown_module_exits_2(self):
        with self.assertRaises(us.UsageError) as ctx:
            us.parse_args(["-m", "system,nope"], env={})
        self.assertEqual(
            str(ctx.exception),
            "unknown module: nope (valid modules: system, claude, flutter)",
        )

    def test_positional_argument_exits_2(self):
        with self.assertRaises(us.UsageError) as ctx:
            us.parse_args(["bc"], env={})
        self.assertEqual(
            str(ctx.exception), "unexpected argument: bc (use -i/--include to name sandboxes)"
        )


class ConfigTests(unittest.TestCase):
    def test_sbx_prefix(self):
        self.assertEqual(us.build_sbx(us.Config({})), ["sbx"])
        self.assertEqual(us.build_sbx(us.Config({"CLOUD": "1"})), ["sbx", "--cloud"])

    def test_apt_chain_default(self):
        chain = us.build_apt_chain(us.Config({}))
        self.assertIn("apt update", chain)
        self.assertIn("apt-get -y upgrade", chain)
        self.assertIn("apt-get -y autoremove", chain)

    def test_debian_frontend_after_sudo(self):
        # sudo's env_reset would strip an assignment placed *before* it.
        chain = us.build_apt_chain(us.Config({}))
        self.assertIn("sudo DEBIAN_FRONTEND=noninteractive apt-get update", chain)
        self.assertNotIn("DEBIAN_FRONTEND=noninteractive sudo", chain)

    def test_sudo_and_apt_are_substituted(self):
        chain = us.build_apt_chain(us.Config({"SUDO": "sudo -n", "APT": "apt"}))
        self.assertIn("sudo -n DEBIAN_FRONTEND=noninteractive apt update", chain)
        self.assertNotIn("$SUDO", chain)
        self.assertNotIn("$APT", chain)

    def test_custom_apt_chain_wins(self):
        cfg = us.Config({"APT_CHAIN": "echo custom"})
        self.assertEqual(us.build_apt_chain(cfg), "echo custom")

    def test_exec_flags_detection(self):
        self.assertEqual(us.detect_exec_flags("", True, True), "-ti")
        self.assertEqual(us.detect_exec_flags("", True, False), "-i")
        self.assertEqual(us.detect_exec_flags("", False, False), "-i")

    def test_explicit_exec_flags_win(self):
        self.assertEqual(us.detect_exec_flags("-i --env X=1", True, True), "-i --env X=1")


class ModuleTests(unittest.TestCase):
    def test_default_selects_every_module_in_order(self):
        self.assertEqual(us.select_modules([]), ["system", "claude", "flutter"])

    def test_canonical_order_and_deduplication(self):
        # Input order is a set; apt always runs before the agent and toolchain.
        self.assertEqual(us.select_modules(["flutter", "system", "claude"]),
                         ["system", "claude", "flutter"])
        self.assertEqual(us.select_modules(["claude", "claude"]), ["claude"])

    def test_full_chain_has_all_modules_and_status_wrapper(self):
        chain = us.build_update_chain(us.Config({}), list(us.MODULES))
        self.assertTrue(chain.startswith("rc=0\n"))
        self.assertTrue(chain.endswith("exit $rc"))
        self.assertIn("apt-get update", chain)
        self.assertIn('"$CLAUDE_BIN" update', chain)
        self.assertIn('"$FLUTTER_BIN" upgrade', chain)

    def test_only_selected_modules_are_emitted(self):
        chain = us.build_update_chain(us.Config({}), ["claude"])
        self.assertIn('"$CLAUDE_BIN" update', chain)
        self.assertNotIn("apt-get", chain)
        self.assertNotIn("FLUTTER", chain)

    def test_system_chain_stops_on_first_failed_apt_step(self):
        # A failed `apt update` must not be followed by upgrade/autoremove.
        chain = us.build_update_chain(us.Config({}), ["system"])
        self.assertIn("{ echo '==> system: apt update'", chain)
        self.assertIn("apt-get -y autoremove; } || rc=1", chain)

    def test_claude_resolves_non_login_paths(self):
        # A non-login exec does not inherit ~/.local/bin, so the install
        # locations are tested directly (same probe as the create script).
        chain = us.build_update_chain(us.Config({}), ["claude"])
        self.assertIn("command -v claude", chain)
        self.assertIn('"$HOME/.local/bin/claude"', chain)
        self.assertIn('"$HOME/.claude/local/claude"', chain)
        self.assertIn("not installed, skipping", chain)

    def test_flutter_skips_when_absent_and_has_kit_fallback(self):
        chain = us.build_update_chain(us.Config({}), ["flutter"])
        self.assertIn("command -v flutter", chain)
        self.assertIn("/opt/flutter/bin/flutter", chain)
        self.assertIn("not installed, skipping", chain)

    def test_a_failing_module_marks_the_chain_failed_but_continues(self):
        # Both failing commands set rc=1; there is no `&&` between modules.
        chain = us.build_update_chain(us.Config({}), ["claude", "flutter"])
        self.assertEqual(chain.count("|| rc=1"), 2)

    def test_custom_apt_chain_is_wrapped_and_only_used_for_system(self):
        cfg = us.Config({"APT_CHAIN": "echo custom"})
        self.assertIn("{ echo custom; } || rc=1",
                      us.build_update_chain(cfg, ["system"]))
        self.assertNotIn("echo custom", us.build_update_chain(cfg, ["claude"]))

    def test_dry_run_prints_the_selected_modules(self):
        out = io.StringIO()
        with mock.patch.object(us, "sbx_run") as query, \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            rc = us.main(["-i", "bc", "-m", "claude", "--dry-run"])
        self.assertEqual(rc, 0)
        query.assert_called()  # version + daemon status preflight only
        text = out.getvalue()
        self.assertIn("modules: claude", text)
        self.assertIn('"$CLAUDE_BIN" update', text)
        self.assertNotIn("apt-get update", text)


class NameExtractionTests(unittest.TestCase):
    def test_clean_names_trims_dedupes_sorts(self):
        self.assertEqual(us.clean_names("  b \n\na\na\n"), ["a", "b"])

    def test_json_top_level_list(self):
        text = '[{"name": "web-1"}, {"name": "bc"}]'
        self.assertEqual(us.extract_json_names(text), ["web-1", "bc"])

    def test_json_nested_and_capitalised_key(self):
        text = '{"sandboxes": [{"Name": "a"}, {"meta": {"name": "b"}}]}'
        self.assertEqual(sorted(us.extract_json_names(text)), ["a", "b"])

    def test_json_lowercase_key_wins(self):
        # jq's `.name // .Name`: the first of the two that is not null/false.
        self.assertEqual(us.extract_json_names('{"name": "a", "Name": "b"}'), ["a"])

    def test_json_non_string_and_empty_ignored(self):
        text = '{"name": 42, "Name": "", "other": "x"}'
        self.assertEqual(us.extract_json_names(text), [])

    def test_json_invalid(self):
        self.assertEqual(us.extract_json_names("not json"), [])

    def test_table_skips_header_and_rule_rows(self):
        text = "\n".join(
            [
                "NAME        ID          AGENT",
                "-------------------------------",
                "web-1       abc123      claude",
                "bc          def456      claude",
                "",
            ]
        )
        self.assertEqual(us.parse_table_names(text), ["bc", "web-1"])

    def test_table_skips_unicode_rule_rows(self):
        text = "NAME   ID\n─────  ──\nweb-1  abc\n"
        self.assertEqual(us.parse_table_names(text), ["web-1"])


class AptLockWaitTests(unittest.TestCase):
    """A started sandbox runs its own `apt-get update` in the background.

    `sbx exec` is what starts a stopped sandbox, so that background apt and the
    update chain race for /var/lib/apt/lists/lock - and apt fails immediately on
    a held lists lock. The system module waits for the holder first.
    """

    def test_the_default_wait_is_120_seconds(self):
        chain = us.build_update_chain(us.Config({}), ["system"])
        self.assertIn("-ge 120", chain)

    def test_the_wait_precedes_apt_and_finds_the_holder_via_proc_locks(self):
        chain = us.build_update_chain(us.Config({}), ["system"])
        self.assertIn("apt_locks_held", chain)
        self.assertIn("/var/lib/apt/lists/lock", chain)
        self.assertIn("/proc/locks", chain)
        # Match device:inode, not inode alone: /proc/locks lists every lock, and
        # inode numbers are only unique within a filesystem.
        self.assertIn("%02x:%02x", chain)
        self.assertIn("%D %i", chain)
        self.assertLess(chain.index("apt_locks_held"), chain.index("apt-get update"))

    def test_the_timeout_is_configurable(self):
        chain = us.build_update_chain(us.Config({"APT_LOCK_TIMEOUT": "7"}), ["system"])
        self.assertIn("-ge 7", chain)
        self.assertNotIn("-ge 120", chain)

    def test_zero_disables_the_wait(self):
        chain = us.build_update_chain(us.Config({"APT_LOCK_TIMEOUT": "0"}), ["system"])
        self.assertNotIn("apt_locks_held", chain)

    def test_only_the_system_module_waits(self):
        chain = us.build_update_chain(us.Config({}), ["claude", "flutter"])
        self.assertNotIn("apt_locks_held", chain)

    def test_lock_timeout_parses_whole_seconds(self):
        self.assertEqual(us.lock_timeout_seconds("120"), 120)
        self.assertEqual(us.lock_timeout_seconds("0"), 0)
        self.assertEqual(us.lock_timeout_seconds(" 7 "), 7)

    def test_a_value_that_is_not_whole_seconds_is_rejected(self):
        # Interpolated into the in-sandbox shell command, so anything but digits
        # must never reach it.
        for raw in ("soon", "-1", "1.5", "", "1; rm -rf /"):
            with self.assertRaises(us.UsageError) as caught:
                us.lock_timeout_seconds(raw)
            self.assertIn("APT_LOCK_TIMEOUT must be a whole number of seconds",
                          str(caught.exception))

    def test_a_bad_lock_timeout_exits_2_before_the_first_query(self):
        err = io.StringIO()
        with mock.patch.dict(us.os.environ, {"APT_LOCK_TIMEOUT": "soon"}), mock.patch.object(
            us, "sbx_run"
        ) as query, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = us.main([])
        self.assertEqual(rc, 2)
        self.assertIn("APT_LOCK_TIMEOUT must be a whole number of seconds", err.getvalue())
        query.assert_not_called()


class QueryTimeoutTests(unittest.TestCase):
    """The query timeout is Python's, not a `timeout(1)` binary.

    Windows ships an unrelated `timeout.exe` under that name - it *waits* N seconds -
    so a by-name lookup found it, prefixed every query with `timeout 120 sbx ...`,
    and the script reported "no sandboxes found" on a Windows host.
    """

    def _captured_argv(self, cfg, args):
        with mock.patch.object(us.subprocess, "run") as fake_run:
            fake_run.return_value = subprocess.CompletedProcess([], 0, "", "")
            us.sbx_run(cfg, ["sbx"], args, capture=True)
        return fake_run.call_args

    def test_a_query_is_just_sbx_with_no_prefix_of_any_kind(self):
        call = self._captured_argv(us.Config({}), ["ls", "-q"])
        self.assertEqual(call[0][0], ["sbx", "ls", "-q"])

    def test_the_configured_timeout_goes_to_subprocess(self):
        call = self._captured_argv(us.Config({"SBX_TIMEOUT": "5"}), ["version"])
        self.assertEqual(call.kwargs["timeout"], 5.0)

    def test_a_timed_out_query_is_a_failed_run_not_an_exception(self):
        with mock.patch.object(
            us.subprocess, "run", side_effect=subprocess.TimeoutExpired("sbx", 120)
        ):
            proc = us.run(["sbx", "ls"], timeout=120)
        self.assertEqual(proc.returncode, 124)  # the status GNU timeout(1) reports

    def test_timeout_seconds_parses_a_plain_number(self):
        self.assertEqual(us.timeout_seconds("120"), 120.0)
        self.assertEqual(us.timeout_seconds("2.5"), 2.5)

    def test_a_timeout_that_is_not_a_positive_number_is_rejected(self):
        for raw in ("soon", "0", "-5", ""):
            with self.assertRaises(us.UsageError) as caught:
                us.timeout_seconds(raw)
            self.assertIn("SBX_TIMEOUT", str(caught.exception))

    def test_a_bad_timeout_exits_2_before_the_first_query(self):
        err = io.StringIO()
        with mock.patch.dict(us.os.environ, {"SBX_TIMEOUT": "soon"}), mock.patch.object(
            us, "sbx_run"
        ) as query, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = us.main([])
        self.assertEqual(rc, 2)
        self.assertIn("SBX_TIMEOUT must be a number of seconds", err.getvalue())
        query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
