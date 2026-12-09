"""Tests for ssh-wiz. Run:  python3 test_ssh_wiz.py  (or: python3 -m unittest)"""

import asyncio
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_loader = importlib.machinery.SourceFileLoader("sshwiz", str(HERE / "ssh-wiz"))
_spec = importlib.util.spec_from_loader("sshwiz", _loader)
assert _spec is not None
shw = importlib.util.module_from_spec(_spec)
sys.modules["sshwiz"] = shw
_loader.exec_module(shw)
shw._tui()  # define the TUI classes; defers the textual import out of module load

# The module's declarative demo-path registry (8 entries). setUp/tearDown
# re-point and restore every path global it names (incl. OPTIONS_FILE and
# OPTION_STATE_FILE); naming them here keeps the test in sync by construction.
_DEMO_PATHS = shw._DEMO_PATHS


class TempPathsTestCase(unittest.TestCase):
    """Point the module's file paths at a temp dir (never touch real state)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.ssh_config = root / "ssh_config"
        self.extra_hosts = root / "hosts"
        self.categories = root / "categories"
        self.options_file = root / "options"
        self.favorites = root / "favorites"
        self.option_state = root / "options.json"
        self._saved = {a: getattr(shw, a) for a in _DEMO_PATHS}
        vars(shw).update(
            {
                "SSH_CONFIG": self.ssh_config,
                "EXTRA_HOSTS_FILE": self.extra_hosts,
                "CATEGORIES_FILE": self.categories,
                "OPTIONS_FILE": self.options_file,
                "FAVORITES_FILE": self.favorites,
                "OPTION_STATE_FILE": self.option_state,
                "CONFIG_DIR": root,
                "STATE_DIR": root,
            }
        )

    def tearDown(self):
        for a, v in self._saved.items():
            setattr(shw, a, v)

    def run_main(self, *argv):
        old = sys.argv
        sys.argv = ["ssh-wiz", *argv]
        try:
            shw.main()
        finally:
            sys.argv = old


class ParseSshConfigTest(TempPathsTestCase):
    def write_config(self, text: str) -> None:
        self.ssh_config.write_text(text)

    def test_first_value_wins(self):
        self.write_config(
            "Host foo\n  User alice\n  Port 2222\n"
            "Host foo\n  User bob\n  Port 3333\n"
            "Host bar\n  User carol\n"
        )
        hosts, order = shw.parse_ssh_config(self.ssh_config)
        self.assertEqual(order, ["foo", "bar"])
        # every distinct user is kept, in order of appearance
        self.assertEqual(hosts["foo"]["users"], ["alice", "bob"])
        # port/identityfile: first value still wins
        self.assertEqual(hosts["foo"]["port"], "2222")
        self.assertEqual(hosts["bar"]["users"], ["carol"])

    def test_duplicate_users_deduped(self):
        self.write_config(
            "Host foo\n  User alice\nHost foo\n  User alice\n  User bob\n"
        )
        hosts, _order = shw.parse_ssh_config(self.ssh_config)
        self.assertEqual(hosts["foo"]["users"], ["alice", "bob"])

    def test_tabs_and_match_blocks(self):
        self.write_config(
            "Match host *.example\n  Port 9999\n"
            "Host\tbaz\n\tUser tabby\n"
            "Host qux\n  User dave\n"
        )
        hosts, order = shw.parse_ssh_config(self.ssh_config)
        self.assertEqual(order, ["baz", "qux"])
        self.assertEqual(hosts["baz"]["users"], ["tabby"])
        self.assertIsNone(hosts["baz"]["port"])  # Match block skipped

    def test_host_patterns_skipped(self):
        self.write_config("Host *.wild foo\n  User w\n")
        _hosts, order = shw.parse_ssh_config(self.ssh_config)
        self.assertEqual(order, ["foo"])

    def test_comments(self):
        self.write_config(
            "# top comment\n"
            "Host foo\n"
            "  # indented comment\n"
            "  #User evil\n"
            "  User alice # inline comment\n"
            "  Port 2222  # another\n"
            "  IdentityFile id_x#y\n"
        )
        hosts, order = shw.parse_ssh_config(self.ssh_config)
        self.assertEqual(order, ["foo"])
        self.assertEqual(hosts["foo"]["users"], ["alice"])
        self.assertEqual(hosts["foo"]["port"], "2222")
        # no whitespace before '#': part of the value, not a comment
        self.assertEqual(hosts["foo"]["identityfile"], "id_x#y")


class ParseExtraHostsTest(TempPathsTestCase):
    def test_entries(self):
        self.extra_hosts.write_text(
            "# comment\n"
            "myhost  alice@example.com:8022  -o Foo=bar -o LogLevel=ERROR\n"
            "plain  bob@example.com\n"
            "nouser  example.org\n"
            "broken  justonefield\n"
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            entries = shw.parse_extra_hosts(self.extra_hosts)
        self.assertEqual(
            [e["name"] for e in entries], ["myhost", "plain", "nouser", "broken"]
        )
        self.assertEqual(entries[0]["target"], "alice@example.com:8022")
        # the extra-args allowlist drops the disallowed -o option (Foo) but
        # keeps the allowed one (LogLevel): the extra column is an untrusted
        # boundary spliced into the ssh argv
        self.assertEqual(entries[0]["extra"], "-o LogLevel=ERROR")
        self.assertEqual(entries[2]["extra"], "")

    def test_malformed_extra_args_warned_and_dropped(self):
        self.extra_hosts.write_text("badq  x@y  -o 'unterminated\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            entries = shw.parse_extra_hosts(self.extra_hosts)
        self.assertEqual(entries[0]["extra"], "")
        self.assertIn("malformed extra args", err.getvalue())


class BuildHostsTest(TempPathsTestCase):
    def test_fields(self):
        self.ssh_config.write_text(
            "Host foo\n  User alice\n  Port 2222\n  IdentityFile ~/.ssh/id_foo\n"
        )
        self.extra_hosts.write_text("ex  bob@example.com:8022\nnouser  example.org\n")
        self.categories.write_text("LAN  ex*\n")
        hosts = {h.name: h for h in shw.build_hosts()}
        self.assertEqual(hosts["foo"].user, "alice")
        self.assertEqual(hosts["foo"].port, "2222")
        self.assertIsNone(hosts["foo"].cmd_port)  # ssh reads Port from config
        self.assertEqual(hosts["foo"].identityfile, "~/.ssh/id_foo")
        self.assertEqual(hosts["ex"].user, "bob")
        self.assertEqual(hosts["ex"].cmd_port, "8022")
        self.assertEqual(hosts["ex"].category, "LAN")
        self.assertEqual(hosts["foo"].category, shw.OTHER_CATEGORY)
        self.assertEqual(hosts["nouser"].user, shw._default_user())
        self.assertEqual(hosts["nouser"].display, shw._default_user() + "@example.org")

    def test_multiple_users_per_host(self):
        self.ssh_config.write_text(
            "Host ryzen9\n  Port 22\n  IdentityFile ~/.ssh/id_rsa\n"
            "Host ryzen9\n  User llm\n"
            "Host ryzen9\n  User root\n"
        )
        hosts = shw.build_hosts()
        self.assertEqual([h.name for h in hosts], ["ryzen9", "ryzen9 (root)"])
        # first user: plain config name, ssh resolves it (first value wins)
        self.assertEqual(hosts[0].user, "llm")
        self.assertEqual(hosts[0].target, "ryzen9")
        self.assertEqual(hosts[0].identityfile, "~/.ssh/id_rsa")
        # later user: separate entry with explicit user@host target
        self.assertEqual(hosts[1].user, "root")
        self.assertEqual(hosts[1].target, "root@ryzen9")
        self.assertEqual(hosts[1].host, "ryzen9")
        self.assertEqual(hosts[1].display, "root@ryzen9")
        self.assertEqual(hosts[1].identityfile, "~/.ssh/id_rsa")
        # name column shows the bare host for every user entry
        self.assertEqual(hosts[0].label, "ryzen9")
        self.assertEqual(hosts[1].label, "ryzen9")

    def test_find_host_multi_user_entry(self):
        self.ssh_config.write_text(
            "Host ryzen9\n  User llm\nHost ryzen9\n  User root\n"
        )
        self.assertEqual(shw.find_host("ryzen9").target, "ryzen9")
        self.assertEqual(shw.find_host("ryzen9 (root)").target, "root@ryzen9")

    def test_find_host_user_at_host_completion(self):
        # completion inserts user@host; the first/default user's target is
        # the bare host, so find_host must resolve it back
        self.ssh_config.write_text(
            "Host ryzen9\n  User llm\nHost ryzen9\n  User root\n"
        )
        self.assertEqual(shw.find_host("root@ryzen9").target, "root@ryzen9")
        self.assertEqual(shw.find_host("llm@ryzen9").target, "ryzen9")

    def test_ipv6_and_bracketed_ports(self):
        self.extra_hosts.write_text("v6  ::1\nv6p  [::1]:8022\nv4  10.0.1.5:99\n")
        hosts = {h.name: h for h in shw.build_hosts()}
        self.assertEqual(hosts["v6"].host, "::1")
        self.assertIsNone(hosts["v6"].port)
        self.assertIsNone(hosts["v6"].cmd_port)
        self.assertEqual(hosts["v6"].display, shw._default_user() + "@::1")
        self.assertEqual(hosts["v6p"].host, "::1")
        self.assertEqual(hosts["v6p"].port, "8022")
        self.assertEqual(hosts["v6p"].cmd_port, "8022")
        self.assertEqual(hosts["v4"].host, "10.0.1.5")
        self.assertEqual(hosts["v4"].port, "99")

    def test_tailscale_auto_category(self):
        self.ssh_config.write_text("Host 100.64.9.9\nHost 10.0.1.5\n")
        self.extra_hosts.write_text("tsbox  carol@100.90.1.2\n")
        hosts = {h.name: h for h in shw.build_hosts()}
        self.assertEqual(hosts["100.64.9.9"].category, "TAILSCALE")
        self.assertEqual(hosts["tsbox"].category, "TAILSCALE")
        self.assertEqual(hosts["10.0.1.5"].category, shw.OTHER_CATEGORY)

    def test_tailscale_rule_overrides_builtin(self):
        self.ssh_config.write_text("Host 100.87.36.78\n")
        self.categories.write_text("LAN  100.87.*\n")
        hosts = {h.name: h for h in shw.build_hosts()}
        self.assertEqual(hosts["100.87.36.78"].category, "LAN")


class ExtraHostPortIntegrationTest(TempPathsTestCase):
    """Regression: extra hosts with a port (`user@host:port`).

    The port must travel to ssh as -p (cmd_port) only and stay OUT of the
    target: ssh cannot resolve 'host:port' as a hostname ("Could not
    resolve hostname host:port"), and rsync splits its user@host:path URL
    at the first colon, so an embedded port would become part of the
    remote path. Earlier tests only used synthetic Hosts whose target
    lacked a port, which is how the bug shipped.
    """

    def setUp(self):
        super().setUp()
        self.extra_hosts.write_text("box  bob@example.com:8022\n")
        self.host = {h.name: h for h in shw.build_hosts()}["box"]

    def test_target_carries_no_port(self):
        self.assertEqual(self.host.target, "bob@example.com")
        self.assertEqual(self.host.cmd_port, "8022")
        self.assertEqual(self.host.display, "bob@example.com:8022")

    def test_find_host_resolves_completion_pair(self):
        # completion offers 'bob@example.com' (no port); find_host must
        # resolve it back to the extra host
        h = shw.find_host("bob@example.com")
        self.assertEqual(h.name, "box")
        self.assertEqual(h.target, "bob@example.com")

    def test_ssh_cmd_sends_port_via_dash_p_only(self):
        cmd = shw.build_ssh_cmd(self.host)
        self.assertEqual(cmd, ["ssh", "-p", "8022", "bob@example.com"])

    def test_transfer_cmd_upload_url_has_no_port(self):
        cmd = shw.build_transfer_cmd(self.host, [], "up", ["/tmp/a"], "~/")
        self.assertEqual(cmd[-1], "bob@example.com:~/")
        shell = cmd[cmd.index("-e") + 1]
        self.assertIn("-p 8022", shell)

    def test_transfer_cmd_download_url_has_no_port(self):
        cmd = shw.build_transfer_cmd(self.host, [], "down", ["/tmp/a"], "~/")
        # absolute remote source stays absolute (no port in the URL)
        self.assertEqual(cmd[-2], "bob@example.com:/tmp/a")
        shell = cmd[cmd.index("-e") + 1]
        self.assertIn("-p 8022", shell)


class FavoriteSplitTest(unittest.TestCase):
    def make(self, names):
        return [shw.Host(name=n, display=n, target=n) for n in names]

    def test_no_favorites(self):
        self.assertEqual(shw.favorite_split(self.make(["a", "b"]), set()), 0)

    def test_all_favorites(self):
        self.assertEqual(shw.favorite_split(self.make(["a", "b"]), {"a", "b"}), 2)

    def test_empty(self):
        self.assertEqual(shw.favorite_split([], {"a"}), 0)

    def test_favorites_prefix(self):
        shown = self.make(["a", "b", "c", "d"])
        self.assertEqual(shw.favorite_split(shown, {"a", "b"}), 2)
        self.assertEqual(shw.favorite_split(shown, {"a"}), 1)


class TriageHostsTest(unittest.TestCase):
    def make(self, name, cat=shw.OTHER_CATEGORY):
        return shw.Host(name=name, display=name, target=name, category=cat)

    def test_favorites_first_then_groups(self):
        hosts = [
            self.make("a", "LAN"),
            self.make("b", "WORK"),
            self.make("c", "LAN"),
            self.make("d", "WORK"),
            self.make("e"),
        ]
        out = shw.triage_hosts(
            hosts, {"c"}, [shw.ALL_CATEGORY, "LAN", "WORK", shw.OTHER_CATEGORY]
        )
        self.assertEqual([h.name for h in out], ["c", "a", "b", "d", "e"])

    def test_no_favorites(self):
        hosts = [
            self.make("a", "LAN"),
            self.make("b", "WORK"),
            self.make("c", "LAN"),
        ]
        out = shw.triage_hosts(
            hosts, set(), [shw.ALL_CATEGORY, "LAN", "WORK", shw.OTHER_CATEGORY]
        )
        self.assertEqual([h.name for h in out], ["a", "c", "b"])

    def test_all_favorites(self):
        hosts = [self.make("a", "LAN"), self.make("b", "WORK")]
        out = shw.triage_hosts(hosts, {"a", "b"}, [shw.ALL_CATEGORY, "LAN", "WORK"])
        self.assertEqual([h.name for h in out], ["a", "b"])

    def test_empty(self):
        self.assertEqual(shw.triage_hosts([], set(), [shw.ALL_CATEGORY]), [])


class RankHostsTest(TempPathsTestCase):
    def make(self, name, cat=shw.OTHER_CATEGORY, label=""):
        return shw.Host(name=name, display=name, target=name, category=cat, label=label)

    def test_alphabetic_by_first_column(self):
        # non-alphabetic input order is sorted by the first column
        hosts = [
            self.make("zeta", "LAN"),
            self.make("alpha", "LAN"),
            self.make("mid", "WORK"),
            self.make("beta", "WORK"),
        ]
        out, _favs = shw.rank_hosts(hosts)
        self.assertEqual([h.name for h in out], ["alpha", "beta", "mid", "zeta"])

    def test_multi_user_grouped_by_label(self):
        # every user of a host stays adjacent (same label); the plain
        # entry comes before the "(user)" variants
        hosts = [
            self.make("zeta (bob)", "LAN", label="zeta"),
            self.make("alpha", "LAN"),
            self.make("zeta", "LAN", label="zeta"),
            self.make("beta", "WORK"),
        ]
        out, _favs = shw.rank_hosts(hosts)
        self.assertEqual([h.name for h in out], ["alpha", "beta", "zeta", "zeta (bob)"])

    def test_favorites_pinned_first(self):
        self.favorites.write_text("mid\n")
        hosts = [
            self.make("zeta", "LAN"),
            self.make("alpha", "LAN"),
            self.make("mid", "WORK"),
        ]
        out, favs = shw.rank_hosts(hosts)
        self.assertEqual(favs, {"mid"})
        self.assertEqual([h.name for h in out], ["mid", "alpha", "zeta"])


class ConfigCacheTest(TempPathsTestCase):
    def test_unchanged_file_is_not_reread(self):
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        shw.parse_ssh_config(self.ssh_config)
        orig = Path.read_text
        with mock.patch.object(Path, "read_text", wraps=orig) as m:
            shw.parse_ssh_config(self.ssh_config)
        self.assertEqual(m.call_count, 0)  # served from the mtime cache

    def test_modified_file_is_reread(self):
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        _hosts, order = shw.parse_ssh_config(self.ssh_config)
        self.assertEqual(order, ["alpha"])
        self.ssh_config.write_text("Host alpha\n  User alice\nHost beta\n  User bob\n")
        _hosts, order = shw.parse_ssh_config(self.ssh_config)
        self.assertEqual(order, ["alpha", "beta"])

    def test_missing_file_returns_empty_and_uncaches(self):
        self.assertEqual(shw.parse_ssh_config(self.ssh_config), ({}, []))
        self.assertNotIn(self.ssh_config, shw._CONFIG_CACHE)

    def test_favorites_reread_after_toggle(self):
        shw.toggle_favorite_file("alpha")
        self.assertEqual(shw.load_favorites(), ["alpha"])
        shw.toggle_favorite_file("alpha")
        self.assertEqual(shw.load_favorites(), [])

    def test_category_rules_reread_after_write(self):
        self.categories.write_text("LAN  alpha\n")
        self.assertEqual(
            shw.load_category_rules(self.categories), [("LAN", "alpha", None)]
        )
        self.categories.write_text("LAN  alpha  blue\nWORK  beta\n")
        self.assertEqual(
            shw.load_category_rules(self.categories),
            [("LAN", "alpha", "blue"), ("WORK", "beta", None)],
        )


class TuiRenderTest(TempPathsTestCase, unittest.IsolatedAsyncioTestCase):
    def write_hosts(self):
        self.ssh_config.write_text(
            "Host alpha\n  User alice\n"
            "Host beta\n  User bob\n"
            "Host gamma\n  User carol\n"
        )
        self.categories.write_text("LAN  alpha\nLAN  gamma\nWORK  beta\n")

    async def test_favorites_header_above_favorites(self):
        self.write_hosts()
        self.favorites.write_text("alpha\n")
        app = shw.SSHWiz()
        async with app.run_test(size=(80, 24)):
            wl = app.query_one(shw.HostList)
            self.assertEqual([h.name for h in wl.shown], ["alpha", "gamma", "beta"])
            lines = str(wl.render()).splitlines()
            header = " ★ FAVORITES "
            self.assertEqual(lines[0], header + "─" * (80 - len(header)))
            self.assertTrue(lines[1].startswith("★ alpha"))
            self.assertTrue(lines[2].startswith(" LAN"))
            self.assertTrue(lines[3].startswith("  gamma"))
            self.assertTrue(lines[4].startswith(" WORK"))
            self.assertTrue(lines[5].startswith("  beta"))

    async def test_no_separator_without_favorites(self):
        self.write_hosts()
        app = shw.SSHWiz()
        async with app.run_test(size=(80, 24)):
            wl = app.query_one(shw.HostList)
            lines = str(wl.render()).splitlines()
            self.assertTrue(lines[0].startswith(" LAN"))
            self.assertTrue(lines[1].startswith("  alpha"))
            self.assertTrue(lines[2].startswith("  gamma"))
            self.assertTrue(lines[3].startswith(" WORK"))
            self.assertTrue(lines[4].startswith("  beta"))
            # no separators in the list itself (the top line is CmdLine's)
            self.assertEqual(sum(1 for l in lines if l == "─" * 80), 0)

    async def test_cmdline_layout_pass_only_when_command_changes(self):
        # update_status() runs on every keystroke, but CmdLine must only
        # force a layout pass (refresh(layout=True)) when the rendered
        # command actually changes
        self.write_hosts()
        app = shw.SSHWiz()
        layout_passes = []
        orig = shw.CmdLine.refresh

        def counting(self, *a, **kw):
            layout_passes.append(kw.get("layout"))
            return orig(self, *a, **kw)

        with mock.patch.object(shw.CmdLine, "refresh", counting):
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.pause()
                n = len([l for l in layout_passes if l])
                self.assertGreaterEqual(n, 1)  # on_mount: initial command
                # filter 'a' matches all three hosts; cursor stays on alpha
                await pilot.press("a")
                self.assertEqual(len([l for l in layout_passes if l]), n)
                # cursor to gamma: command changed -> layout pass
                await pilot.press("down")
                self.assertEqual(len([l for l in layout_passes if l]), n + 1)
                # back to alpha: changed again
                await pilot.press("up")
                self.assertEqual(len([l for l in layout_passes if l]), n + 2)
                # 'up' at the top: same host -> no pass
                await pilot.press("up")
                self.assertEqual(len([l for l in layout_passes if l]), n + 2)

    async def test_multi_user_rows_share_bare_name(self):
        self.ssh_config.write_text(
            "Host ryzen9\n  User root\nHost ryzen9\n  User aginies\n"
        )
        app = shw.SSHWiz()
        async with app.run_test(size=(80, 24)):
            wl = app.query_one(shw.HostList)
            lines = str(wl.render()).splitlines()
            # OTHER header, then both rows: bare host name in
            # column 1, the user only in column 2
            self.assertTrue(lines[0].startswith(" OTHER"))
            self.assertTrue(lines[1].startswith("  ryzen9"))
            self.assertIn("root@ryzen9", lines[1])
            self.assertTrue(lines[2].startswith("  ryzen9"))
            self.assertIn("aginies@ryzen9", lines[2])
            self.assertNotIn("(aginies)", lines[1] + lines[2])

    async def test_scroll_keeps_cursor_visible_with_separator(self):
        self.ssh_config.write_text(
            "\n".join(f"Host h{i:02d}\n  User u{i:02d}\n" for i in range(12)) + "\n"
        )
        self.favorites.write_text("h00\nh01\n")
        app = shw.SSHWiz()
        async with app.run_test(size=(80, 8)):
            wl = app.query_one(shw.HostList)
            wl.cursor = 11  # last host
            lines = str(wl.render()).splitlines()
            self.assertTrue(lines[-1].startswith("  h11"))

    async def test_edit_categories_opens_editor_and_creates_file(self):
        # no categories file yet: ^g must create it with the template header
        self.ssh_config.write_text("Host alpha\n  User alice\nHost beta\n  User bob\n")
        app = shw.SSHWiz()
        with (
            mock.patch.object(
                shw.SSHWiz, "suspend", lambda self: contextlib.nullcontext()
            ),
            mock.patch.dict(os.environ, {"EDITOR": "vi"}),
            mock.patch.object(shw.subprocess, "run") as run,
        ):
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("ctrl+g")
        run.assert_called_once_with(["vi", str(self.categories)], check=False)
        self.assertIn("ssh-wiz categories", self.categories.read_text())

    async def test_edit_categories_reloads_tabs(self):
        self.write_hosts()  # LAN alpha/gamma, WORK beta

        def fake_editor(args, **_kw):
            self.categories.write_text("LAN  alpha\nDB  beta\n")

        app = shw.SSHWiz()
        with (
            mock.patch.object(
                shw.SSHWiz, "suspend", lambda self: contextlib.nullcontext()
            ),
            mock.patch.dict(os.environ, {"EDITOR": "vi"}),
            mock.patch.object(shw.subprocess, "run", side_effect=fake_editor),
        ):
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("ctrl+g")
                tabs = str(app.query_one("#tabs", shw.Static).render())
        self.assertIn("DB", tabs)
        self.assertNotIn("WORK", tabs)

    async def test_options_panel_toggle_cycle_and_persist(self):
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        app = shw.SSHWiz()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("ctrl+o")
            panel = app.query_one(shw.OptionsPanel)
            self.assertTrue(panel.display)
            self.assertIn("value", str(app.query_one("#hints", shw.Static).render()))
            await pilot.press("right")  # no-pubkey: off → no
            self.assertEqual(app.option_state["no-pubkey"], "PubkeyAuthentication=no")
            await pilot.press("down", "right")  # x11: off → yes
            self.assertEqual(app.option_state["x11"], "ForwardX11=yes")
            await pilot.press("escape")
            self.assertFalse(panel.display)
            # values are kept for the next open
            await pilot.press("ctrl+o")
            self.assertEqual(app.option_state["no-pubkey"], "PubkeyAuthentication=no")
            self.assertEqual(app.option_state["x11"], "ForwardX11=yes")
            await pilot.press("escape")
        # and persisted across runs
        self.assertEqual(
            shw.load_option_state(),
            {
                "no-pubkey": "PubkeyAuthentication=no",
                "x11": "ForwardX11=yes",
                "comp": "",
            },
        )

    async def test_options_appear_in_copied_command(self):
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        app = shw.SSHWiz()
        with mock.patch.object(shw, "copy_to_clipboard", return_value=True) as cp:
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("ctrl+o")
                await pilot.press("right")  # no-pubkey on
                await pilot.press("escape")
                await pilot.press("ctrl+y")
        self.assertIn("-o PubkeyAuthentication=no", str(cp.call_args))

    async def test_cmdline_shows_final_command(self):
        self.ssh_config.write_text("Host alpha\n  User alice\nHost beta\n  User bob\n")
        with mock.patch.object(shw, "tmux_available", return_value=True):
            app = shw.SSHWiz()
            async with app.run_test(size=(80, 24)) as pilot:
                cl = app.query_one(shw.CmdLine)
                lines = str(cl.render()).splitlines()
                self.assertIn("ssh alpha", lines[0])
                await pilot.press("down")
                lines = str(cl.render()).splitlines()
                self.assertIn("ssh beta", lines[0])
                await pilot.press("ctrl+o")
                await pilot.press("right")  # no-pubkey on
                await pilot.press("escape")
                await pilot.press("ctrl+t")  # tmux mode
                lines = str(cl.render()).splitlines()
                self.assertIn("-o PubkeyAuthentication=no", lines[0])
                self.assertIn("-t", lines[0])
                self.assertIn("tmux new -A -s wiz-beta", lines[0])

    async def test_cmdline_wraps_long_command(self):
        self.ssh_config.write_text("")
        self.extra_hosts.write_text("box  root@10.0.1.253\n")
        with mock.patch.object(shw, "tmux_available", return_value=True):
            app = shw.SSHWiz()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("ctrl+o")
                await pilot.press("right")  # no-pubkey
                await pilot.press("down", "right")  # x11
                await pilot.press("down", "right")  # comp
                await pilot.press("escape")
                await pilot.press("ctrl+t")
                cl = app.query_one(shw.CmdLine)
                text = str(cl.render())
                # 109-char command wraps: nothing clipped, tmux suffix visible
                self.assertIn("ssh -t -o PubkeyAuthentication=no", text)
                self.assertIn("tmux new -A -s wiz-box", text)
                # the boxed bar grew from 3 rows (border + 1 line) to 4 (2 lines)
                self.assertEqual(cl.region.height, 4)

    async def test_tabs_underline_and_options_border(self):
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        app = shw.SSHWiz()
        async with app.run_test(size=(80, 24)):
            tabs = app.query_one("#tabs", shw.Static).styles.border_bottom
            panel = app.query_one(shw.OptionsPanel).styles.border_bottom
            self.assertNotEqual(tabs[0], "heavy")  # tabs: active-tab underline
            self.assertEqual(panel[0], "heavy")

    async def test_help_overlay(self):
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        with mock.patch.object(shw, "tmux_available", return_value=True):
            app = shw.SSHWiz()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("question_mark")
                self.assertIsInstance(app.screen, shw.HelpScreen)
                text = str(app.screen.query_one(shw.Static).render())
                self.assertIn("^o", text)
                self.assertIn("tmux", text)
                # modal: typing does not filter the list underneath
                await pilot.press("a")
                self.assertEqual(app.query_one(shw.HostList).filter, "")
                await pilot.press("escape")
                self.assertNotIsInstance(app.screen, shw.HelpScreen)
                # F1 opens again, q closes
                await pilot.press("f1")
                self.assertIsInstance(app.screen, shw.HelpScreen)
                await pilot.press("q")
                self.assertNotIsInstance(app.screen, shw.HelpScreen)

    async def test_hints_hide_tmux_when_unavailable(self):
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        with mock.patch.object(shw, "tmux_available", return_value=False):
            app = shw.SSHWiz()
            async with app.run_test(size=(80, 24)) as pilot:
                hints = str(app.query_one("#hints", shw.Static).render())
                self.assertNotIn("^t", hints)
                await pilot.press("ctrl+t")
                self.assertFalse(app.tmux_mode)
                await pilot.press("question_mark")
                text = str(app.screen.query_one(shw.Static).render())
                self.assertNotIn("tmux", text)
                await pilot.press("escape")

    async def test_host_detail_overlay_runs_ssh_g(self):
        # ^d opens the detail overlay; `ssh -G` runs off the UI thread and
        # its output lands in the body. Textual runs the terminal in raw
        # mode, so ctrl+d is delivered as a key (never interpreted as EOF).
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        fake = subprocess.CompletedProcess(
            ["ssh"], 0, stdout="user alice\nhostname alpha\nport 22\n", stderr=""
        )
        with mock.patch.object(shw.subprocess, "run", return_value=fake) as run:
            app = shw.SSHWiz()
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                await pilot.press("ctrl+d")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.HostDetailScreen)
                body = str(app.screen.query_one("#detail-body", shw.Static).render())
                self.assertIn("hostname alpha", body)
                self.assertIn("user alice", body)
                # modal: typing does not leak into the filter underneath
                await pilot.press("a")
                self.assertEqual(app.query_one(shw.HostList).filter, "")
                await pilot.press("escape")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, shw.HostDetailScreen)
        argv = run.call_args[0][0]
        self.assertEqual(argv[:2], ["ssh", "-G"])
        self.assertEqual(argv[-1], "alpha")

    async def test_host_detail_overlay_ssh_g_failure(self):
        self.ssh_config.write_text("Host alpha\n  User alice\n")
        fake = subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="boom\n")
        with mock.patch.object(shw.subprocess, "run", return_value=fake):
            app = shw.SSHWiz()
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.press("ctrl+d")
                await pilot.pause()
                body = str(app.screen.query_one("#detail-body", shw.Static).render())
                self.assertIn("boom", body)
                self.assertIn("255", body)
                await pilot.press("q")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, shw.HostDetailScreen)

    async def test_host_detail_overlay_empty_list_noop(self):
        # no hosts at all: ^d must be a no-op (nothing selected)
        self.ssh_config.write_text("")
        app = shw.SSHWiz()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            self.assertEqual(app.query_one(shw.HostList).shown, [])
            await pilot.press("ctrl+d")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, shw.HostDetailScreen)


class BuildSshCmdTest(unittest.TestCase):
    def make_host(self, **kw):
        base = {"name": "foo", "display": "alice@foo", "target": "foo"}
        base.update(kw)
        return shw.Host(**base)

    def test_options_emitted_in_order(self):
        h = self.make_host()
        cmd = shw.build_ssh_cmd(h, ["ForwardX11=yes", "Compression=auto"])
        self.assertEqual(
            cmd, ["ssh", "-o", "ForwardX11=yes", "-o", "Compression=auto", "foo"]
        )

    def test_options_with_port_extra_and_tmux(self):
        h = self.make_host(cmd_port="8022", extra="-o Foo=bar")
        cmd = shw.build_ssh_cmd(h, ["PubkeyAuthentication=no"], tmux_mode=True)
        self.assertEqual(cmd[:4], ["ssh", "-t", "-o", "PubkeyAuthentication=no"])
        self.assertIn("-p", cmd)
        self.assertIn("foo", cmd)

    def test_full(self):
        h = self.make_host(cmd_port="8022", extra="-o Foo=bar")
        cmd = shw.build_ssh_cmd(h, ["PubkeyAuthentication=no"], tmux_mode=True)
        self.assertEqual(
            cmd,
            [
                "ssh",
                "-t",
                "-o",
                "PubkeyAuthentication=no",
                "-p",
                "8022",
                "-o",
                "Foo=bar",
                "foo",
                "tmux",
                "new",
                "-A",
                "-s",
                "wiz-foo",
            ],
        )

    def test_remote_cmd(self):
        h = self.make_host()
        cmd = shw.build_ssh_cmd(h, False, False, ["ls", "-la"])
        self.assertEqual(cmd, ["ssh", "foo", "ls", "-la"])

    def test_tmux_session_name_sanitized(self):
        h = shw.Host(name="login.suse.de", display="", target="")
        self.assertEqual(shw.tmux_session_name(h), "wiz-login-suse-de")
        h2 = shw.Host(name="user@10.0.1.5:99", display="", target="")
        self.assertEqual(shw.tmux_session_name(h2), "wiz-user-10-0-1-5-99")
        h3 = shw.Host(name="ryzen9.guibland.com (root)", display="", target="")
        self.assertEqual(shw.tmux_session_name(h3), "wiz-ryzen9-guibland-com-root")


class BuildSshGCmdTest(unittest.TestCase):
    def setUp(self):
        self._saved = shw.SSH_CONFIG
        setattr(shw, "SSH_CONFIG", shw._default_ssh_config())  # default: no -F

    def tearDown(self):
        setattr(shw, "SSH_CONFIG", self._saved)

    def make_host(self, **kw):
        base = {"name": "foo", "display": "alice@foo", "target": "foo"}
        base.update(kw)
        return shw.Host(**base)

    def test_plain(self):
        # ssh -G <target>: no -t, no remote command, and no -F for the
        # default ~/.ssh/config (so the overlay matches a real connect,
        # which also reads the system /etc/ssh/ssh_config)
        self.assertEqual(shw.build_ssh_g_cmd(self.make_host()), ["ssh", "-G", "foo"])

    def test_options_port_extra(self):
        h = self.make_host(cmd_port="8022", extra="-o Foo=bar")
        cmd = shw.build_ssh_g_cmd(h, ["ForwardX11=yes"])
        self.assertEqual(cmd[:3], ["ssh", "-G", "-o"])
        self.assertEqual(cmd[3], "ForwardX11=yes")
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[-1], "foo")  # target is always last

    def test_F_flag_when_config_non_default(self):
        # $SSH_CONFIG (or demo/tests) points elsewhere: a spawned ssh never
        # honors $SSH_CONFIG, so pass -F to resolve the file ssh-wiz listed
        setattr(shw, "SSH_CONFIG", Path("/custom/ssh_config"))
        h = self.make_host(target="alice@foo", cmd_port="2200")
        self.assertEqual(
            shw.build_ssh_g_cmd(h),
            ["ssh", "-G", "-F", "/custom/ssh_config", "-p", "2200", "alice@foo"],
        )

    def test_no_F_flag_when_config_is_default(self):
        setattr(shw, "SSH_CONFIG", shw._default_ssh_config())
        self.assertNotIn("-F", shw.build_ssh_g_cmd(self.make_host()))


class LintConfigTest(TempPathsTestCase):
    def write(self, text: str) -> None:
        self.ssh_config.write_text(text)

    def findings(self, severity=None):
        out = shw.lint_config(self.ssh_config)
        return [f for f in out if severity is None or f.severity == severity]

    def test_missing_file_is_clean(self):
        self.assertEqual(shw.lint_config(self.ssh_config), [])

    def test_clean_config(self):
        self.write("Host foo\n  User alice\n  Port 22\n")
        self.assertEqual(self.findings(), [])

    def test_keyword_without_value(self):
        self.write("Host foo\n  User alice\n  ForwardX11\n")
        warns = self.findings("warn")
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0].line, 3)
        self.assertIn("ForwardX11", warns[0].message)

    def test_host_without_pattern(self):
        self.write("Host foo\n  User alice\nHost\n")
        warns = self.findings("warn")
        self.assertTrue(any("no pattern" in f.message for f in warns))

    def test_duplicate_host_is_note(self):
        self.write("Host foo\n  User alice\nHost foo\n  Port 2222\n")
        notes = self.findings("note")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].line, 3)
        self.assertIn("already defined on line 1", notes[0].message)
        self.assertEqual(self.findings("warn"), [])

    def test_dead_identityfile_warns(self):
        self.write("Host foo\n  IdentityFile /no/such/key\n")
        warns = self.findings("warn")
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0].line, 2)
        self.assertIn("does not exist", warns[0].message)

    def test_live_identityfile_ok(self):
        key = Path(self._tmp.name) / "id_ed25519"
        key.write_text("x")
        self.write(f"Host foo\n  IdentityFile {key}\n")
        self.assertEqual(self.findings("warn"), [])

    def test_identityfile_with_token_skipped(self):
        # ssh expands %d/%r/%h itself; we can't resolve it locally
        self.write("Host foo\n  IdentityFile ~/.ssh/id_%r\n")
        self.assertEqual(self.findings("warn"), [])

    def test_wildcard_shadow_warns(self):
        self.write("Host web*\n  User www\nHost web1\n  User alice\n")
        warns = self.findings("warn")
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0].line, 4)  # the losing 'User alice' line
        self.assertIn("web1", warns[0].message)
        self.assertIn("line 1", warns[0].message)

    def test_later_wildcard_does_not_shadow(self):
        # first-match-wins: an exact block BEFORE the wildcard keeps its value
        self.write("Host web1\n  User alice\nHost web*\n  User www\n")
        self.assertEqual(self.findings("warn"), [])

    def test_wildcard_without_keyword_overlap_ok(self):
        self.write("Host web*\n  Port 22\nHost web1\n  User alice\n")
        self.assertEqual(self.findings("warn"), [])

    def test_findings_sorted_by_line(self):
        self.write("Host web*\n  User www\nHost web1\n  User a\n  IdentityFile /x/y\n")
        lines = [f.line for f in shw.lint_config(self.ssh_config)]
        self.assertEqual(lines, sorted(lines))

    def test_comments_ignored(self):
        self.write("# Host foo\nHost bar  # trailing\n  # User x\n  Port 22\n")
        self.assertEqual(self.findings(), [])


class MiscTest(TempPathsTestCase):
    def test_fuzzy_match(self):
        self.assertTrue(shw.fuzzy_match("rzn9", "ryzen9"))
        self.assertTrue(shw.fuzzy_match("ryzen9", "ryzen9"))
        self.assertFalse(shw.fuzzy_match("9znr", "ryzen9"))
        self.assertTrue(shw.fuzzy_match("", "anything"))

    def test_host_category_case_sensitive(self):
        rules = [("LAN", "10.0.1.*", None)]
        self.assertEqual(shw.host_category("10.0.1.5", rules), "LAN")
        self.assertEqual(shw.host_category("zzz", rules), shw.OTHER_CATEGORY)
        self.assertEqual(
            shw.host_category("lan", [("Lan", "LAN*", None)]), shw.OTHER_CATEGORY
        )

    def test_range_category_boundaries(self):
        self.assertEqual(shw.range_category("100.64.0.0"), "TAILSCALE")
        self.assertEqual(shw.range_category("100.127.255.255"), "TAILSCALE")
        self.assertIsNone(shw.range_category("100.63.255.255"))
        self.assertIsNone(shw.range_category("100.128.0.0"))
        self.assertIsNone(shw.range_category("not-an-ip"))
        self.assertIsNone(shw.range_category("100.64.1.2:2222"))  # not bare IP

    def test_host_category_builtin_ranges(self):
        # no rule matches: name or target_host in the range -> TAILSCALE
        self.assertEqual(shw.host_category("100.87.36.78", []), "TAILSCALE")
        self.assertEqual(shw.host_category("buildbox", [], "100.64.5.5"), "TAILSCALE")
        # user rules win over built-in ranges
        rules = [("LAN", "100.87.*", None)]
        self.assertEqual(shw.host_category("100.87.36.78", rules), "LAN")
        # nothing matches -> OTHER
        self.assertEqual(
            shw.host_category("buildbox", [], "192.0.2.5"), shw.OTHER_CATEGORY
        )

    def test_category_order_includes_builtin(self):
        hosts = [
            shw.Host(name="a", display="a", target="a", category="TAILSCALE"),
            shw.Host(name="b", display="b", target="b", category=shw.OTHER_CATEGORY),
        ]
        self.assertEqual(
            shw.category_order(hosts, []),
            ["ALL", "TAILSCALE", shw.OTHER_CATEGORY],
        )
        colors = shw.category_colors(hosts, [])
        self.assertEqual(colors["TAILSCALE"], "#32bea6")

    def test_user_color_stable(self):
        self.assertEqual(shw.user_color("root"), shw.user_color("root"))
        self.assertIn(shw.user_color("root"), shw.USER_COLORS)

    def test_toggle_favorite_file(self):
        self.assertTrue(shw.toggle_favorite_file("a"))
        self.assertIn("a", shw.load_favorites())
        self.assertFalse(shw.toggle_favorite_file("a"))
        self.assertNotIn("a", shw.load_favorites())

    def test_category_order_and_colors(self):
        self.categories.write_text("LAN  10.*  magenta\nLAN  100.*\nCLOUD  v*\n")
        rules = shw.load_category_rules(self.categories)
        hosts = [
            shw.Host(name="a", display="a", target="a", category="LAN"),
            shw.Host(name="b", display="b", target="b", category="CLOUD"),
            shw.Host(name="c", display="c", target="c", category="OTHER"),
        ]
        self.assertEqual(
            shw.category_order(hosts, rules), ["ALL", "LAN", "CLOUD", "OTHER"]
        )
        colors = shw.category_colors(hosts, rules)
        self.assertEqual(colors["LAN"], "magenta")
        self.assertEqual(colors["OTHER"], "grey62")
        self.assertIn(colors["CLOUD"], shw.CATEGORY_COLORS)

    def test_category_rules_invalid_color(self):
        self.categories.write_text("A  *  notacolor\nB  *\n")
        self.assertEqual(
            shw.load_category_rules(self.categories),
            [("A", "*", None), ("B", "*", None)],
        )

    def test_find_host_fallback(self):
        h = shw.find_host("nope.example")
        self.assertEqual(h.name, "nope.example")
        self.assertEqual(h.target, "nope.example")
        self.assertIsNone(h.user)


class OptionsTest(TempPathsTestCase):
    def test_defaults_without_file(self):
        opts = dict(shw.load_options())
        self.assertEqual(opts["no-pubkey"], ("PubkeyAuthentication=no",))
        self.assertEqual(opts["comp"], ("Compression=yes", "Compression=auto"))

    def test_file_replaces_defaults(self):
        self.options_file.write_text(
            "# comment\n"
            "x11  ForwardX11=yes\n"
            "alive  ServerAliveInterval=60|120\n"
            "badline\n"
            "x11  Duplicate=no\n"
        )
        self.assertEqual(
            dict(shw.load_options()),
            {
                "x11": ("ForwardX11=yes",),
                "alive": ("ServerAliveInterval=60", "ServerAliveInterval=120"),
            },
        )

    def test_empty_file_means_no_options(self):
        self.options_file.write_text("# only a comment\n")
        self.assertEqual(shw.load_options(), [])

    def test_state_roundtrip_and_corrupt(self):
        shw.save_option_state({"x11": "ForwardX11=yes"})
        self.assertEqual(shw.load_option_state(), {"x11": "ForwardX11=yes"})
        self.option_state.write_text("garbage")
        self.assertEqual(shw.load_option_state(), {})


class SshConfigPathTest(unittest.TestCase):
    def test_env_var_wins(self):
        with mock.patch.dict(os.environ, {"SSH_CONFIG": "/tmp/xyz"}):
            self.assertEqual(shw._ssh_config_path(), Path("/tmp/xyz"))

    def test_default_when_unset(self):
        env = dict(os.environ)
        env.pop("SSH_CONFIG", None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(shw._ssh_config_path(), Path.home() / ".ssh" / "config")


class DemoTest(TempPathsTestCase):
    def test_start_and_stop_roundtrip(self):
        root = shw.start_demo()
        self.addCleanup(shw.stop_demo)
        self.assertTrue(shw.DEMO)
        self.assertTrue(shw.SSH_CONFIG.is_file())
        self.assertIn("web1.example.com", shw.SSH_CONFIG.read_text())
        for f in (
            shw.CATEGORIES_FILE,
            shw.FAVORITES_FILE,
            shw.EXTRA_HOSTS_FILE,
        ):
            self.assertTrue(f.is_file())
        shw.stop_demo()
        self.assertFalse(shw.DEMO)
        self.assertFalse(root.exists())
        self.assertEqual(shw.SSH_CONFIG, self.ssh_config)

    def test_start_demo_twice_raises(self):
        # a second start must not clobber the saved real paths
        shw.start_demo()
        self.addCleanup(shw.stop_demo)
        with self.assertRaises(RuntimeError):
            shw.start_demo()

    def test_demo_list_uses_fake_data(self):
        self.ssh_config.write_text("Host realmarker\n  User zed\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--demo", "-l")
        text = out.getvalue()
        self.assertIn("web1.example.com", text)
        self.assertIn("alice@web1.example.com", text)
        self.assertIn("bob@web1.example.com", text)  # multi-user entry
        self.assertIn("buildbox", text)  # extra host
        self.assertIn("TAILSCALE", text)  # 100.64.9.9 auto-categorized
        self.assertNotIn("realmarker", text)  # real config untouched


class DemoTuiTest(TempPathsTestCase, unittest.IsolatedAsyncioTestCase):
    async def test_demo_connect_shows_command_not_ssh(self):
        shw.start_demo()
        self.addCleanup(shw.stop_demo)
        app = shw.SSHWiz()
        with (
            mock.patch.object(shw.subprocess, "run") as run,
            mock.patch.object(shw.SSHWiz, "notify") as notify,
        ):
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("enter")
            run.assert_not_called()  # no real ssh in demo mode
        self.assertTrue(any("would run: ssh" in str(c) for c in notify.call_args))

    async def test_demo_host_detail_previews_not_runs(self):
        shw.start_demo()
        self.addCleanup(shw.stop_demo)
        app = shw.SSHWiz()
        with mock.patch.object(shw.subprocess, "run") as run:
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                await pilot.press("ctrl+d")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.HostDetailScreen)
                body = str(app.screen.query_one("#detail-body", shw.Static).render())
                self.assertIn("would run", body)
                self.assertIn("ssh -G", body)
        run.assert_not_called()  # demo never runs the real probe


class CliTest(TempPathsTestCase):
    def test_help(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("-h")
        self.assertIn("ssh-wiz", out.getvalue())

    def test_version(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--version")
        self.assertEqual(out.getvalue().strip(), f"ssh-wiz {shw.__version__}")

    def test_list(self):
        self.ssh_config.write_text("Host foo\n  User alice\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("-l")
        self.assertIn("foo", out.getvalue())
        self.assertIn("alice@foo", out.getvalue())

    def test_json(self):
        self.ssh_config.write_text("Host foo\n  User alice\n  Port 2222\n")
        self.favorites.write_text("foo\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--json")
        data = json.loads(out.getvalue())
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["name"], "foo")
        self.assertEqual(data[0]["user"], "alice")
        self.assertEqual(data[0]["port"], "2222")
        self.assertTrue(data[0]["favorite"])

    def test_json_favorites_first(self):
        self.ssh_config.write_text("Host a\n  User u\nHost b\n  User u\n")
        self.favorites.write_text("b\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--json")
        data = json.loads(out.getvalue())
        self.assertEqual([h["name"] for h in data], ["b", "a"])
        self.assertTrue(data[0]["favorite"])
        self.assertFalse(data[1]["favorite"])

    def test_check_clean_exit_zero(self):
        self.ssh_config.write_text("Host foo\n  User alice\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--check")  # must not raise SystemExit
        self.assertIn("OK", out.getvalue())

    def test_check_warn_exit_one(self):
        self.ssh_config.write_text("Host foo\n  IdentityFile /no/such/key\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                self.run_main("--check")
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("does not exist", out.getvalue())

    def test_check_note_only_exit_zero(self):
        # a duplicate Host block is a note: reported, but does not fail
        self.ssh_config.write_text("Host foo\n  User a\nHost foo\n  Port 2\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--check")  # notes only: no SystemExit
        self.assertIn("already defined", out.getvalue())

    def test_check_missing_file(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--check")
        self.assertIn("nothing to check", out.getvalue())

    def test_f_requires_name(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main("-f")
        self.assertIn("requires a host name", str(cm.exception.code))

    def test_unknown_option(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main("--nope", "host")
        self.assertIn("unknown option", str(cm.exception.code))

    def test_tmux_with_remote_command_rejected(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main("-t", "host", "ls")
        self.assertIn("cannot combine", str(cm.exception.code))

    def test_cli_tmux_flag_requires_tmux(self):
        self.ssh_config.write_text("Host foo\n  User alice\n")
        with (
            mock.patch.object(shw, "tmux_available", return_value=False),
            self.assertRaises(SystemExit) as cm,
        ):
            self.run_main("-t", "foo")
        self.assertIn("tmux is not installed", str(cm.exception.code))

    def test_password_flag_enables_option(self):
        self.ssh_config.write_text("Host foo\n  User alice\n")
        with mock.patch.object(shw.os, "execvp") as execvp:
            self.run_main("-p", "foo")
        args = execvp.call_args[0][1]
        self.assertEqual(args[args.index("-o") + 1], "PubkeyAuthentication=no")

    def test_password_flag_fallback_without_option(self):
        # a user options file without a PubkeyAuthentication option must
        # not silently disable -p: fall back to the flag itself
        self.ssh_config.write_text("Host foo\n  User alice\n")
        self.options_file.write_text("x11  ForwardX11=yes\n")
        with mock.patch.object(shw.os, "execvp") as execvp:
            self.run_main("-p", "foo")
        args = execvp.call_args[0][1]
        self.assertIn("PubkeyAuthentication=no", args)

    def test_demo_flag_in_remote_command_is_preserved(self):
        # --demo after the host belongs to the remote command verbatim
        self.ssh_config.write_text("Host foo\n  User alice\n")
        with mock.patch.object(shw.os, "execvp") as execvp:
            self.run_main("foo", "echo", "--demo")
        args = execvp.call_args[0][1]
        self.assertEqual(args[-2:], ["echo", "--demo"])
        self.assertFalse(shw.DEMO)  # not treated as the flag

    def test_cli_uses_saved_option_state(self):
        self.ssh_config.write_text("Host foo\n  User alice\n")
        shw.save_option_state({"x11": "ForwardX11=yes"})
        with mock.patch.object(shw.os, "execvp") as execvp:
            self.run_main("foo")
        args = execvp.call_args[0][1]
        self.assertEqual(args[args.index("-o") + 1], "ForwardX11=yes")


class LazyTuiTest(unittest.TestCase):
    def test_cli_path_does_not_import_textual(self):
        # textual must only be imported when the TUI actually starts: a
        # CLI invocation (e.g. shell completion) must not pay for it
        code = (
            "import sys, runpy\n"
            "sys.argv = ['ssh-wiz', '--version']\n"
            f"runpy.run_path({str(HERE / 'ssh-wiz')!r}, run_name='__main__')\n"
            "assert 'textual' not in sys.modules\n"
        )
        # check=False on purpose: the test asserts on r.returncode/r.stderr
        r = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(r.returncode, 0, r.stderr)


class CompletionTest(TempPathsTestCase):
    def setUp(self):
        super().setUp()
        self.ssh_config.write_text("Host ryzen9\n  User alice\nHost web1\n  User bob\n")
        self.extra_hosts.write_text("ex  carol@example.org\n")

    def test_all_hosts_in_config_order(self):
        self.assertEqual(shw.complete_candidates(""), ["ryzen9", "web1", "ex"])

    def test_multi_user_entries(self):
        self.ssh_config.write_text(
            "Host ryzen9\n  User llm\nHost ryzen9\n  User root\n"
        )
        self.assertEqual(
            shw.complete_candidates(""),
            ["ryzen9", "ryzen9 (root)", "ex"],
        )
        self.assertEqual(shw.complete_candidates("root"), ["ryzen9 (root)"])

    def test_fuzzy_match(self):
        self.assertEqual(shw.complete_candidates("rzn9"), ["ryzen9"])
        self.assertEqual(shw.complete_candidates("WEB"), ["web1"])
        self.assertEqual(shw.complete_candidates("zzz"), [])

    def test_flags_prefix_match(self):
        self.assertEqual(shw.complete_candidates("-l"), ["-l"])
        self.assertEqual(shw.complete_candidates("--l"), ["--list"])
        self.assertEqual(
            shw.complete_candidates("--c"), ["--check", "--complete", "--completion"]
        )
        self.assertEqual(shw.complete_candidates("-z"), [])
        self.assertEqual(shw.complete_candidates("-"), list(shw.CLI_FLAGS))

    def test_complete_pairs(self):
        # only real user@host couples, in config order
        self.assertEqual(shw.complete_pairs("alice", ""), ["alice@ryzen9"])
        self.assertEqual(shw.complete_pairs("bob", ""), ["bob@web1"])
        self.assertEqual(shw.complete_pairs("carol", ""), ["carol@example.org"])

    def test_complete_pairs_prefix(self):
        self.assertEqual(shw.complete_pairs("alice", "ryz"), ["alice@ryzen9"])
        self.assertEqual(shw.complete_pairs("alice", "web"), [])

    def test_complete_user_hosts_all(self):
        self.assertEqual(
            shw.complete_user_hosts(""),
            ["alice@ryzen9", "bob@web1", "carol@example.org"],
        )

    def test_complete_user_hosts_prefix(self):
        self.assertEqual(shw.complete_user_hosts("ryz"), ["alice@ryzen9"])


class CompletionCliTest(TempPathsTestCase):
    def test_complete(self):
        self.ssh_config.write_text("Host ryzen9\n  User alice\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--complete", "rzn9")
        self.assertEqual(out.getvalue().splitlines(), ["ryzen9"])

    def test_complete_no_prefix(self):
        self.ssh_config.write_text("Host a\n  User x\nHost b\n  User y\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--complete")
        self.assertEqual(out.getvalue().splitlines(), ["a", "b"])

    def test_complete_users(self):
        self.ssh_config.write_text("Host ryzen9\n  User alice\nHost web1\n  User bob\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--complete-hosts")
        self.assertEqual(out.getvalue().splitlines(), ["alice@ryzen9", "bob@web1"])

    def test_complete_hosts_prefix(self):
        self.ssh_config.write_text("Host ryzen9\n  User alice\nHost web1\n  User bob\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_main("--complete-hosts", "ryz")
        self.assertEqual(out.getvalue().splitlines(), ["alice@ryzen9"])

    def test_completion_scripts(self):
        markers = {
            "bash": "complete -o default -F __ssh_wiz ssh-wiz",
            "zsh": "compdef __ssh_wiz ssh-wiz",
            "fish": "complete -c ssh-wiz",
        }
        for shell, marker in markers.items():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.run_main("--completion", shell)
            self.assertIn(marker, out.getvalue(), shell)

    def test_completion_unknown_shell(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main("--completion", "tcsh")
        self.assertIn("unknown completion shell", str(cm.exception.code))

    def test_scripts_parse(self):
        """Generated scripts must be syntactically valid (skip missing shells)."""
        for shell, cmd in (
            ("bash", ["bash", "-n"]),
            ("zsh", ["zsh", "-n"]),
            ("fish", ["fish", "-n"]),
        ):
            if not shutil.which(cmd[0]):
                continue
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.run_main("--completion", shell)
            subprocess.run(
                cmd, input=out.getvalue(), text=True, check=True, capture_output=True
            )


class BuildTransferCmdTest(unittest.TestCase):
    def make_host(self, **kw):
        base = {
            "name": "foo",
            "display": "alice@foo",
            "target": "alice@foo",
            "user": "alice",
            "host": "foo",
        }
        base.update(kw)
        return shw.Host(**base)

    def test_upload_default(self):
        h = self.make_host()
        cmd = shw.build_transfer_cmd(h, [], "up", ["/tmp/a.txt"], "~/")
        self.assertEqual(cmd[0], "rsync")
        for flag in ("-a", "-z", "-h", "-i"):
            self.assertIn(flag, cmd)
        # -e shell is ssh (no port/identity here; ControlMaster opts aside)
        e_i = cmd.index("-e")
        self.assertTrue(cmd[e_i + 1].startswith("ssh "))
        self.assertIn("/tmp/a.txt", cmd)
        self.assertIn("alice@foo:~/", cmd[-1])

    def test_upload_embeds_port_identity_and_options(self):
        h = self.make_host(
            cmd_port="8022", identityfile="~/.ssh/id_x", extra="-o Foo=bar"
        )
        cmd = shw.build_transfer_cmd(
            h, ["PubkeyAuthentication=no"], "up", ["/tmp/a"], "~/"
        )
        shell = cmd[cmd.index("-e") + 1]
        self.assertIn("-p 8022", shell)  # ssh uses lowercase -p
        self.assertIn("-i", shell)
        self.assertIn("id_x", shell)
        self.assertIn("Foo=bar", shell)
        self.assertIn("PubkeyAuthentication=no", shell)

    def test_dest_trailing_slash_drops_into_folder(self):
        h = self.make_host()
        # file or dir: dest always gets a trailing slash (drop into the folder)
        for src in ("/tmp/file.txt", "/tmp/dir"):
            up = shw.build_transfer_cmd(h, [], "up", [src], "/remote")
            self.assertTrue(up[-1].endswith("/remote/"))
            self.assertIn(src, up)  # source keeps no trailing slash

    def test_shell_reuses_one_ssh_connection(self):
        # ControlMaster multiplexes listing/probe/delete/transfer over one
        # socket; ControlPersist keeps it warm between operations. The
        # ControlPath dir is resolved literally (some ssh builds reject %t)
        # and must point at a real, writable directory.
        shell = shw._rsync_ssh_shell(self.make_host())
        self.assertIn("-o ControlMaster=auto", shell)
        self.assertIn("ControlPath=", shell)
        self.assertIn("ControlPersist=60", shell)
        cp = shell.split("ControlPath=")[1].split()[0]
        self.assertTrue(cp.endswith("/ssh-wiz-%C"))
        self.assertTrue(os.path.isdir(os.path.dirname(cp)))

    def test_shell_without_tempdir_omits_controlmaster(self):
        # No usable temp dir: fall back to one connection per operation
        # instead of failing with a broken ControlPath
        with mock.patch.object(shw, "_control_path", return_value=None):
            shell = shw._rsync_ssh_shell(self.make_host())
        self.assertNotIn("ControlMaster", shell)
        self.assertNotIn("ControlPath", shell)

    def test_download_direction_swaps_operands(self):
        h = self.make_host()
        cmd = shw.build_transfer_cmd(h, [], "down", ["data/file.txt"], "/tmp/out")
        self.assertIn("alice@foo:data/file.txt", cmd)
        self.assertTrue(cmd[-1].endswith("/tmp/out/"))
        # remote source comes before local dest
        self.assertLess(cmd.index("alice@foo:data/file.txt"), cmd.index("/tmp/out/"))

    def test_download_keeps_absolute_and_tilde_sources(self):
        # An absolute remote path must stay absolute (rsync's
        # user@host:/abs/path), a leading ~ is resolved by the remote shell;
        # neither may be turned home-relative.
        h = self.make_host()
        cmd = shw.build_transfer_cmd(
            h, [], "down", ["/var/log/syslog", "~/out.txt"], "/tmp/out"
        )
        self.assertIn("alice@foo:/var/log/syslog", cmd)
        self.assertIn("alice@foo:~/out.txt", cmd)
        self.assertTrue(cmd[-1].endswith("/tmp/out/"))


class FileListFilteredTest(unittest.TestCase):
    @staticmethod
    def _entry(name):
        return shw.FileEntry(name=name, path=f"/tmp/{name}")

    def test_filtered_caches_and_invalidates(self):
        lst = shw.FileList()
        lst.entries = [self._entry(f"f{i}.txt") for i in range(100)]
        first = lst.filtered
        self.assertIs(lst.filtered, first)  # same inputs -> cached rows
        lst.filter = "f1"
        second = lst.filtered
        self.assertIsNot(second, first)  # filter change invalidates
        self.assertIs(lst.filtered, second)  # cached again
        lst.filter = ""
        lst.entries.append(self._entry("zzz.txt"))  # in-place mutation
        self.assertIn("zzz.txt", [e.name for e in lst.filtered])
        lst.show_hidden = True
        self.assertIsNot(lst.filtered, second)  # show_hidden invalidates

    def test_filtered_cache_hits_are_cheap(self):
        # 10k entries: the fuzzy pass is ~5 ms; repeated reads within one
        # key event must not re-run it
        lst = shw.FileList()
        lst.entries = [self._entry(f"f{i:05d}.txt") for i in range(10_000)]
        lst.filter = "f0"
        first = lst.filtered
        t0 = time.perf_counter()
        cached = None
        for _ in range(20):
            cached = lst.filtered
        elapsed = time.perf_counter() - t0
        self.assertIs(cached, first)
        self.assertLess(elapsed, 0.005)  # 20 cache hits in < 5 ms


class FileListColumnsTest(unittest.TestCase):
    """The panel columns are fitted to the usable width: the name keeps its
    minimum, then the size goes, then the date falls back to 'MMM DD'."""

    @staticmethod
    def _rows(mtime=1.0, size=1234567):
        return [shw.FileEntry(name="f.txt", path="/x/f.txt", size=size, mtime=mtime)]

    def test_columns_fit_the_room(self):
        lst = shw.FileList()
        rows = self._rows()
        self.assertEqual(lst._columns(rows, 60), (13, 3))  # room for everything
        self.assertEqual(lst._columns(rows, 20), (7, 3))  # date drops HH:MM
        self.assertEqual(lst._columns(rows, 14), (0, 3))  # size only
        self.assertEqual(lst._columns(rows, 9), (0, 0))  # name only

    def test_columns_without_dates_or_sizes(self):
        lst = shw.FileList()
        # no usable mtime -> no date column at any width
        self.assertEqual(lst._columns(self._rows(mtime=0.0), 60), (0, 3))
        # zero sizes -> no size column
        self.assertEqual(lst._columns(self._rows(size=0), 60), (13, 0))

    def test_name_width_is_clamped_to_the_room(self):
        lst = shw.FileList()
        rows = [shw.FileEntry(name="n" * 60, path="/x/n")]
        self.assertEqual(lst._name_width(rows, 200), 45)  # never huge
        self.assertEqual(lst._name_width(rows, 30), 30)  # clipped to the room
        self.assertEqual(lst._name_width(rows, 3), shw._MIN_NAME_W)  # floor


class FileSyncParserTest(unittest.TestCase):
    def test_parse_rsync_listing(self):
        out = (
            "drwxr-xr-x            120 2026/10/06 17:26:43 .\n"
            "-rw-r--r--              0 2026/10/06 17:26:41 a.txt\n"
            "-rw-r--r--              7 2026/10/06 17:26:41 b c.txt\n"
            "drwxr-xr-x             40 2026/10/06 17:26:41 sub\n"
        )
        entries = shw.parse_rsync_listing(out)
        self.assertEqual([e.name for e in entries], ["sub", "a.txt", "b c.txt"])
        # dirs first, then A->Z; sizes parsed; spaces in names preserved
        self.assertTrue(entries[0].is_dir)
        self.assertEqual(entries[1].size, 0)
        self.assertEqual(entries[2].size, 7)

    def test_parse_rsync_listing_dates_and_human_sizes(self):
        # the listing runs `rsync --list-only -h`, so sizes come back in
        # rsync's human form ('11,04K') and the date/time pair is the mtime
        out = (
            "-rw-r--r--          11,04K 2026/10/23 14:13:52 CHANGELOG.md\n"
            "-rw-r--r--             51 2026/10/05 20:59:39 .gitignore\n"
            "drwxr-xr-x           4,10K bogus-date bogus-time sub\n"
        )
        entries = {e.name: e for e in shw.parse_rsync_listing(out)}
        self.assertEqual(entries["CHANGELOG.md"].size, 11_040)
        self.assertEqual(entries[".gitignore"].size, 51)
        want = time.mktime(time.strptime("2026/10/23 14:13:52", "%Y/%m/%d %H:%M:%S"))
        self.assertEqual(entries["CHANGELOG.md"].mtime, want)
        self.assertEqual(
            entries[".gitignore"].mtime,
            time.mktime(time.strptime("2026/10/05 20:59:39", "%Y/%m/%d %H:%M:%S")),
        )
        # an unparseable stamp leaves the mtime unknown rather than crashing
        self.assertEqual(entries["sub"].mtime, 0.0)

    def test_parse_rsync_listing_ignores_dot_entries(self):
        entries = shw.parse_rsync_listing("drwxr-xr-x 1 .\n-rw-r--r-- 2 ../\n")
        self.assertEqual([e.name for e in entries], [])

    def test_parse_itemize(self):
        # real rsync --itemize-changes lines carry a leading status char
        # (``+`` for a plain add, ``c`` for a directory processed by a child)
        # and the file *type* is the second char (f/d/=).
        self.assertEqual(shw.parse_itemize("+f+++++++++ a.txt"), ("f", "a.txt"))
        self.assertEqual(shw.parse_itemize("cd+++++++++ sub/"), ("d", "sub"))
        self.assertEqual(shw.parse_itemize("+f+++++++++ ./x"), ("f", "x"))
        self.assertEqual(shw.parse_itemize("cd+++++++++ ./"), None)  # root
        self.assertIsNone(shw.parse_itemize("not a valid line"))

    def test_list_local_dir_dirs_first_then_alpha(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "b.txt").write_text("x")
            Path(d, "a.txt").write_text("y")
            Path(d, "sub").mkdir()
            entries = shw.list_local_dir(Path(d))
            self.assertTrue(entries[0].is_dir)  # sub first
            self.assertEqual([e.name for e in entries[1:]], ["a.txt", "b.txt"])

    def test_list_local_dir_carries_mtimes(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "a.txt")
            f.write_text("y")
            os.utime(f, (1_000_000, 1_000_000))
            entries = shw.list_local_dir(Path(d))
            self.assertEqual(entries[0].name, "a.txt")
            self.assertEqual(entries[0].mtime, 1_000_000)
            self.assertEqual(entries[0].size, 1)

    def test_fmt_date(self):
        self.assertEqual(shw.fmt_date(0.0), "")  # unknown mtime -> empty cell
        now = time.time()
        recent, old, future = now - 3600, now - 400 * 86400, now + 86400
        # a file touched in the last six months (or dated in the future) shows
        # the time; an older one shows the year instead
        self.assertEqual(
            shw.fmt_date(recent, now),
            time.strftime("%b %d %H:%M", time.localtime(recent)),
        )
        self.assertEqual(
            shw.fmt_date(future, now),
            time.strftime("%b %d %H:%M", time.localtime(future)),
        )
        self.assertEqual(
            shw.fmt_date(old, now), time.strftime("%b %d  %Y", time.localtime(old))
        )
        self.assertIn(":", shw.fmt_date(recent, now))
        self.assertNotIn(":", shw.fmt_date(old, now))
        # the column is fixed width, so rows stay aligned
        for ts in (recent, old, future):
            self.assertEqual(len(shw.fmt_date(ts, now)), 12)
        # the short form (used when the panel is too narrow) drops the
        # year/time but keeps the same fixed width on every row
        for ts in (recent, old, future):
            self.assertEqual(
                shw.fmt_date(ts, now, short=True),
                time.strftime("%b %d", time.localtime(ts)),
            )
            self.assertEqual(len(shw.fmt_date(ts, now, short=True)), 6)
        self.assertEqual(shw.fmt_date(0.0, short=True), "")

    def test_fmt_size(self):
        self.assertEqual(shw.fmt_size(512), "512B")
        self.assertEqual(shw.fmt_size(1024), "1KB")
        self.assertEqual(shw.fmt_size(1536), "2KB")

    def test_parse_progress(self):
        # (cumulative bytes, pct, speed B/s, eta s, xfr-done); speed is
        # rsync's own rate; eta is the estimated time remaining; xfr is None
        # when the sample has no (xfr#N, ...) suffix
        b, pct, speed, eta, xfr = shw.parse_progress(
            "     41,943,040  99%    1.26GB/s    0:00:00 (xfr#1, to-chk=1/3)"
        )
        self.assertEqual((b, pct, xfr), (41943040, 99, 1))
        self.assertAlmostEqual(speed, 1.26e9, delta=1)
        self.assertAlmostEqual(eta, 0.0, delta=1e-3)
        # de_DE-style grouping and decimal separators, non-zero eta
        b, pct, speed, eta, xfr = shw.parse_progress(
            "     42.621.440  53%    1,26GB/s    0:00:04 (xfr#1, to-chk=1/2)"
        )
        self.assertEqual((b, pct, xfr), (42621440, 53, 1))
        self.assertAlmostEqual(speed, 1.26e9, delta=1)
        self.assertAlmostEqual(eta, 4.0, delta=1e-3)
        # -h human-readable size (SI units)
        b, pct, speed, eta, xfr = shw.parse_progress(
            "     41.94M  99%    1.15GB/s    0:00:00 (xfr#1, to-chk=1/3)"
        )
        self.assertEqual((b, pct, xfr), (41940000, 99, 1))
        # no xfr# suffix (older rsync), zero speed
        b, pct, speed, eta, xfr = shw.parse_progress(
            "     32,768   0%    0.00kB/s    0:00:00"
        )
        self.assertEqual((b, pct, speed, eta, xfr), (32768, 0, 0.0, 0.0, None))
        # word-form ETA ('1m 0s') and no-suffix ETA
        b, pct, speed, eta, xfr = shw.parse_progress(
            "     5,000,000  40%    1.0MB/s    1m 30s"
        )
        self.assertAlmostEqual(eta, 90.0, delta=1e-3)
        self.assertIsNone(shw.parse_progress(">f+++++++++ a.bin"))
        self.assertIsNone(shw.parse_progress(""))

    def test_parse_progress_real_rsync_units(self):
        """Regression: real rsync 3.5.2 progress2 lines must parse.

        The unit spellings above are the ones rsync's human_readable() actually
        prints. build_transfer_cmd always passes -h, so the two-char 'KB'/'MB'
        forms are the common case -- and the old regex only allowed a bare
        'K'/'M', which silently matched nothing and left the bar at 0%.
        """
        # captured verbatim from rsync 3.5.2 with -h
        for line, want_bytes, want_pct, want_xfr in [
            ("          32.8KB   0%       0B/s    0:00:00  ", 32800, 0, None),
            ("           262KB   0%    212KB/s    0:03:16  ", 262000, 0, None),
            ("          1.18MB   2%    205KB/s    0:03:18  ", 1180000, 2, None),
            ("          1.05MB  50%    65.5MB/s    0:00:00  ", 1050000, 50, None),
            ("          4.10KB 100%       0B/s    0:00:00  ", 4100, 100, None),
            ("          1.53GB  99%   1.36GB/s    0:00:01  "
             "(xfr#2, to-chk=2/5)", 1530000000, 99, 2),
            ("          98.3KB  33%     967MB/s    0:00:00  "
             "(xfr#1, to-chk=4/5)", 98300, 33, 1),
        ]:
            with self.subTest(line=line):
                got = shw.parse_progress(line)
                self.assertIsNotNone(got, f"unparsed: {line!r}")
                self.assertEqual(got[0], want_bytes)
                self.assertEqual(got[1], want_pct)
                self.assertEqual(got[4], want_xfr)
        # without -h rsync prints raw bytes with a trailing 'B' and grouping
        for line, want in [("          4,096B 100%       0B/s    0:00:00  "
                            "(xfr#1, to-chk=0/1)", 4096),
                           ("      1,000,000B 100%     1.00MB/s    0:00:00  "
                            "(xfr#1, to-chk=0/1)", 1000000)]:
            with self.subTest(line=line):
                got = shw.parse_progress(line)
                self.assertIsNotNone(got, f"unparsed: {line!r}")
                self.assertEqual(got[0], want)

    def test_parse_progress_unit_and_separator_table(self):
        """Every unit rsync prints, plus grouping-vs-decimal disambiguation."""
        for unit, mult in [("B", 1), ("K", 1000), ("KB", 1000), ("M", 10**6),
                           ("MB", 10**6), ("G", 10**9), ("GB", 10**9),
                           ("T", 10**12), ("TB", 10**12), ("P", 10**15),
                           ("PB", 10**15), ("E", 10**18), ("EB", 10**18)]:
            self.assertEqual(shw._parse_rsync_size("1", unit), mult, unit)
        # speed units keep both 'kB' and 'KB' spellings
        for unit in ("B", "kB", "KB", "MB", "GB", "TB", "PB", "EB"):
            self.assertIn(unit, shw._SPEED_MULT, unit)
        # a 3-digit group is thousands grouping; otherwise it is a decimal point
        self.assertEqual(shw._rsync_number("4,096"), 4096.0)
        self.assertEqual(shw._rsync_number("1,000,000"), 1000000.0)
        self.assertEqual(shw._rsync_number("42.621.440"), 42621440.0)
        self.assertEqual(shw._rsync_number("41,94"), 41.94)   # de_DE decimal
        self.assertEqual(shw._rsync_number("1.05"), 1.05)
        self.assertEqual(shw._rsync_number("262"), 262.0)

    def test_fmt_eta(self):
        self.assertEqual(shw.fmt_eta(0), "0s")
        self.assertEqual(shw.fmt_eta(45), "45s")
        self.assertEqual(shw.fmt_eta(90), "1m 30s")
        self.assertEqual(shw.fmt_eta(3723), "1h 2m 3s")
        self.assertEqual(shw.fmt_eta(90060), "1d 1h 1m")

    def test_fmt_speed(self):
        self.assertEqual(shw.fmt_speed(120), "120B/s")
        self.assertEqual(shw.fmt_speed(850000), "850.0kB/s")
        self.assertEqual(shw.fmt_speed(1.26e9), "1.3GB/s")


class _FakeRsyncProc:
    """Stand-in for an asyncio subprocess: yields itemize lines on stdout.
    `raw_stdout` feeds the whole byte string in a single read() (for
    --info=progress2 streams with \r updates)."""

    def __init__(self, itemize_lines=(), returncode=0, stderr="", raw_stdout=None):
        if raw_stdout is not None:
            self._chunks = [raw_stdout]
        else:
            self._chunks = [l.encode() + b"\n" for l in itemize_lines]
        self._it = iter(self._chunks)
        self.returncode = returncode
        self._stderr = stderr.encode()
        self.stderr = _FakeStream(self._stderr)

    async def read(self, n=-1):
        try:
            return next(self._it)
        except StopIteration:
            return b""

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration

    def __aiter__(self):
        return self

    @property
    def stdout(self):
        return self

    async def wait(self):
        return self.returncode

    async def communicate(self):
        return b"", self._stderr

    def kill(self):
        pass


class _StallRsyncProc:
    """rsync stand-in that stalls on stdout until killed (quit-confirm test)."""

    def __init__(self):
        self.returncode = None
        self._killed = asyncio.Event()
        self.stderr = _FakeStream(b"")

    @property
    def stdout(self):
        return self

    async def read(self, n=-1):
        await self._killed.wait()
        return b""

    async def wait(self):
        return -9

    def kill(self):
        self._killed.set()


class _FakeStream:
    """Stand-in for a subprocess pipe: returns buffered bytes on read()."""

    def __init__(self, data: bytes = b""):
        self._data = data

    async def read(self):
        return self._data


class FileSyncTuiTest(TempPathsTestCase, unittest.IsolatedAsyncioTestCase):
    def write_hosts(self):
        self.ssh_config.write_text("Host foo\n  User alice\n")

    async def test_open_and_switch_panels(self):
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                self.assertIsInstance(app.screen, shw.FileSyncScreen)
                local = app.screen.query_one("#local-list", shw.FileList)
                remote = app.screen.query_one("#remote-list", shw.FileList)
                self.assertTrue(local.active)
                await pilot.press("tab")
                self.assertTrue(remote.active)
                await pilot.press("tab")
                self.assertTrue(local.active)

    async def test_space_toggles_selection_and_counts(self):
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [shw.FileEntry(name="r.txt", path="/tmp/r.txt")]
                await pilot.press("space")
                self.assertTrue(local.entries[0].selected)
                bar = str(app.screen.query_one("#local-path", shw.Static).render())
                self.assertIn("1 selected", bar)
                await pilot.press("space")
                self.assertFalse(local.entries[0].selected)

    async def test_rows_show_the_file_dates(self):
        # each panel row carries an ls-style mtime column next to the size,
        # and the whole row still fits the panel (no wrapping)
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                ts = time.time() - 3600
                local.entries = [
                    shw.FileEntry(
                        name="recent.txt", path="/tmp/recent.txt", size=2048, mtime=ts
                    ),
                    shw.FileEntry(
                        name="old.txt",
                        path="/tmp/old.txt",
                        size=4_000_000,
                        mtime=time.mktime(
                            time.strptime("2001/02/03 04:05:06", "%Y/%m/%d %H:%M:%S")
                        ),
                    ),
                ]
                lines = str(local.render()).splitlines()
                self.assertIn(shw.fmt_date(ts), lines[0])
                self.assertIn("2KB", lines[0])
                self.assertIn("2001", lines[1])  # older than 6 months -> year
                for line in lines:
                    self.assertLessEqual(len(line), local.size.width)
                # entries without a usable mtime drop the date column entirely
                local.entries = [shw.FileEntry(name="nodate.txt", path="/tmp/x")]
                self.assertNotIn(shw.fmt_date(ts), str(local.render()))

    async def test_long_names_are_clipped_not_wrapped(self):
        # a narrow panel drops the size, then the year/time of the date, and
        # clips the name with an ellipsis — one row per entry, never wrapped
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(60, 24)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                ts = time.time() - 3600
                local.entries = [
                    shw.FileEntry(
                        name="a-name-that-cannot-possibly-fit.txt",
                        path="/tmp/a",
                        size=1234567,
                        mtime=ts,
                    ),
                    shw.FileEntry(name="short.txt", path="/tmp/s", size=512, mtime=ts),
                ]
                lines = str(local.render()).splitlines()
                self.assertEqual(len(lines), 2)  # one row each: nothing wrapped
                self.assertIn("…", lines[0])
                short = shw.fmt_date(ts, short=True)
                for line in lines:
                    self.assertIn(short, line)  # the date survives, shortened
                    self.assertLessEqual(len(line), local.size.width)
                self.assertIn("1MB", lines[0])  # the size column survives too
                self.assertIn("512B", lines[1])
                # both rows keep the date column aligned
                self.assertEqual(lines[0].index(short), lines[1].index(short))

    async def test_space_toggles_visible_row_not_hidden_entry(self):
        # The cursor indexes the *visible* rows: with hidden entries present
        # (the default in any real directory) space must toggle the row shown
        # on screen, not the invisible entries[cursor].
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name=".hidden", path="/tmp/.hidden"),
                    shw.FileEntry(name="visible.txt", path="/tmp/visible.txt"),
                ]
                self.assertEqual([e.name for e in local.filtered], ["visible.txt"])
                await pilot.press("space")
                self.assertTrue(local.entries[1].selected)  # visible.txt
                self.assertFalse(local.entries[0].selected)  # .hidden untouched
                bar = str(app.screen.query_one("#local-path", shw.Static).render())
                self.assertIn("1 selected", bar)
                # the selection must be *visible*: ☑ on the shown row
                self.assertIn("☑", str(local.render()))

    async def test_f8_deletes_visible_row_not_hidden_entry(self):
        # F8 must delete the file under the cursor, never the hidden entry
        # that shares its index in entries.
        self.write_hosts()
        app = shw.SSHWiz()
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        victim = Path(workdir) / "trash.txt"
        victim.write_text("bye")
        protected = Path(workdir) / ".keep"
        protected.write_text("keep me")
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = shw.list_local_dir(workdir)
                self.assertEqual(local.filtered[0].name, "trash.txt")
                await pilot.press("f8")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.ConfirmScreen)
                await pilot.press("y")
                await pilot.pause()
                status = str(app.screen.query_one("#sync-status", shw.Static).render())
        self.assertFalse(victim.exists())
        self.assertTrue(protected.exists())
        self.assertIn("deleted trash.txt", status)

    async def test_cursor_clamps_to_visible_rows(self):
        # With only one visible row, down/end must not run past it into the
        # hidden entries.
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name=".a", path="/x/.a"),
                    shw.FileEntry(name=".b", path="/x/.b"),
                    shw.FileEntry(name="c.txt", path="/x/c.txt"),
                ]
                await pilot.press("down")
                await pilot.press("down")
                await pilot.press("end")
                self.assertEqual(local.cursor, 0)
                self.assertEqual(local.entry_at_cursor().name, "c.txt")

    async def test_copy_runs_rsync_with_correct_command(self):
        self.write_hosts()
        app = shw.SSHWiz()
        calls = []

        async def fake_exec(*cmd, **kw):
            calls.append(cmd)
            return _FakeRsyncProc(["f+++++++++ r.txt", "cd+++++++++ sub/"])

        with (
            mock.patch.object(
                shw.asyncio,
                "create_subprocess_exec",
                new=mock.AsyncMock(side_effect=fake_exec),
            ),
            mock.patch.object(shw, "parse_rsync_listing", return_value=[]),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name="r.txt", path="/tmp/r.txt", selected=True)
                ]
                await pilot.press("f5")
                await pilot.pause()
                await pilot.pause()
        transfer = [
            c for c in calls if c and c[0] == "rsync" and "--list-only" not in c
        ]
        self.assertTrue(transfer, "expected an rsync transfer command")
        cmd = transfer[0]
        self.assertIn("/tmp/r.txt", cmd)
        self.assertIn("foo:~/", cmd[-1])

    async def test_pull_runs_rsync_with_correct_command(self):
        self.write_hosts()
        app = shw.SSHWiz()
        calls = []

        async def fake_exec(*cmd, **kw):
            calls.append(cmd)
            return _FakeRsyncProc(["f+++++++++ r.txt", "cd+++++++++ sub/"])

        with (
            mock.patch.object(
                shw.asyncio,
                "create_subprocess_exec",
                new=mock.AsyncMock(side_effect=fake_exec),
            ),
            mock.patch.object(shw, "parse_rsync_listing", return_value=[]),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                await pilot.press("tab")  # activate the remote panel
                remote = app.screen.query_one("#remote-list", shw.FileList)
                remote.entries = [
                    shw.FileEntry(name="r.txt", path="r.txt", selected=True)
                ]
                await pilot.press("f6")
                await pilot.pause()
                await pilot.pause()
        transfer = [
            c for c in calls if c and c[0] == "rsync" and "--list-only" not in c
        ]
        self.assertTrue(transfer, "expected an rsync transfer command")
        cmd = transfer[0]
        # remote source (panel dir ~ + name) comes before the local dest
        self.assertIn("foo:~/r.txt", cmd)
        dest = cmd[-1]
        self.assertTrue(dest.endswith("/"))
        self.assertNotIn("foo", dest)  # dest is local, not user@host:...
        self.assertLess(cmd.index("foo:~/r.txt"), len(cmd) - 1)

    async def test_demo_pull_previews_not_runs(self):
        shw.start_demo()
        self.addCleanup(shw.stop_demo)
        app = shw.SSHWiz()
        with (
            mock.patch.object(shw.subprocess, "run") as run,
            mock.patch.object(
                shw.asyncio,
                "create_subprocess_exec",
                new=mock.AsyncMock(return_value=_FakeRsyncProc(stderr="no rsync")),
            ),
            mock.patch.object(shw.SSHWiz, "notify") as notify,
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                await pilot.press("tab")
                remote = app.screen.query_one("#remote-list", shw.FileList)
                remote.entries = [
                    shw.FileEntry(name="r.txt", path="r.txt", selected=True)
                ]
                await pilot.press("f6")
                await pilot.pause()
        run.assert_not_called()  # demo never runs a real command
        self.assertTrue(any("would run" in str(c) for c in notify.call_args))

    async def test_demo_copy_previews_not_runs(self):
        shw.start_demo()
        self.addCleanup(shw.stop_demo)
        app = shw.SSHWiz()
        with (
            mock.patch.object(shw.subprocess, "run") as run,
            mock.patch.object(
                shw.asyncio,
                "create_subprocess_exec",
                new=mock.AsyncMock(return_value=_FakeRsyncProc(stderr="no rsync")),
            ),
            mock.patch.object(shw.SSHWiz, "notify") as notify,
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name="r.txt", path="/tmp/r.txt", selected=True)
                ]
                await pilot.press("f5")
                await pilot.pause()
        run.assert_not_called()  # demo never runs a real command
        self.assertTrue(any("would run" in str(c) for c in notify.call_args))

    async def test_f8_deletes_local_file(self):
        self.write_hosts()
        app = shw.SSHWiz()
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        victim = Path(workdir) / "trash.txt"
        victim.write_text("bye")
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = shw.list_local_dir(workdir)
                await pilot.press("f8")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.ConfirmScreen)
                await pilot.press("y")
                await pilot.pause()
                status = str(app.screen.query_one("#sync-status", shw.Static).render())
        self.assertFalse(victim.exists())
        self.assertIn("deleted trash.txt", status)

    async def test_f8_asks_confirmation_before_deleting(self):
        # F8 must never delete without a yes/no prompt: 'n' (or esc) leaves
        # the file in place and returns to the sync screen.
        self.write_hosts()
        app = shw.SSHWiz()
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        victim = Path(workdir) / "trash.txt"
        victim.write_text("bye")
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = shw.list_local_dir(workdir)
                # first press: the prompt appears and 'n' cancels
                await pilot.press("f8")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.ConfirmScreen)
                msg = (
                    app.screen.query_one("#confirm-box", shw.Container)
                    .query_one("Static", shw.Static)
                    .render()
                )
                self.assertIn("trash.txt", str(msg))
                await pilot.press("n")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.FileSyncScreen)
                self.assertTrue(victim.exists(), "'n' must not delete")
                # second press: 'y' confirms and deletes
                await pilot.press("f8")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.ConfirmScreen)
                await pilot.press("y")
                await pilot.pause()
        self.assertFalse(victim.exists())

    async def test_confirm_box_is_sized_to_content(self):
        # Regression: textual >= 8.2 ships Container with width/height 1fr
        # defaults, so the confirm box stretched to full screen height while
        # its auto width collapsed to border+padding — an invisible dialog.
        # The box must be a small, centered, content-sized rectangle whose
        # lines actually occupy visible cells.
        self.write_hosts()
        app = shw.SSHWiz()
        async with app.run_test(size=(120, 30)) as pilot:
            await app.push_screen(shw.ConfirmScreen("Delete old.txt?"))
            await pilot.pause()
            box = app.screen.query_one("#confirm-box", shw.Container)
            self.assertGreater(box.region.width, 10)
            self.assertLess(box.region.height, 30)
            # centered: the box must not touch the screen edges
            self.assertGreater(box.region.x, 0)
            self.assertGreater(box.region.y, 0)
            for child in box.children:
                self.assertGreater(child.region.width, 0)
                self.assertGreater(child.region.height, 0)

    def _remote_roundtrip(self, cmd: list, home: str, host: str = "foo"):
        """Simulate the ssh round-trip for a delete command: the client joins
        the remote words with plain spaces, the remote login shell parses the
        result with -c. Runs it for real against a temp dir as $HOME.
        `host` locates the remote command (ssh options precede it)."""
        remote_cmd = " ".join(
            cmd[cmd.index(host) + 1 :]
        )  # ssh [opts] <host> <remote words...>
        # check=False on purpose: the tests assert on r.returncode/r.stderr
        return subprocess.run(
            ["sh", "-c", remote_cmd],
            env={**os.environ, "HOME": home},
            capture_output=True,
            text=True,
            check=False,
        )

    async def test_f8_deletes_remote_file_via_ssh(self):
        # The delete must survive the real ssh round-trip: the client joins
        # the remote words with plain spaces and the remote login shell
        # re-parses them, so the path must be quoted *inside* the command
        # string. (The old `sh -c '...' rm $path` argv form lost its quoting
        # in the join and ran a bare `rm` remotely: "missing operand".)
        self.write_hosts()
        app = shw.SSHWiz()
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        victim = Path(workdir) / "old.txt"
        victim.write_text("bye")
        calls = []

        async def fake_exec(*cmd, **kw):
            calls.append(cmd)
            return _FakeRsyncProc()

        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(side_effect=fake_exec),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                await pilot.press("tab")
                await pilot.pause()  # let the remote-listing worker settle
                remote = app.screen.query_one("#remote-list", shw.FileList)
                remote.entries = [shw.FileEntry(name="old.txt", path="old.txt")]
                await pilot.press("f8")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.ConfirmScreen)
                await pilot.press("y")
                await pilot.pause()
        ssh_calls = [c for c in calls if c and c[0] == "ssh" and "--version" not in c]
        self.assertTrue(ssh_calls, "expected an ssh delete command")
        cmd = ssh_calls[0]
        # a leading ~ must be sent as $HOME so the remote shell expands it
        remote_cmd = " ".join(cmd[cmd.index("foo") + 1 :])
        self.assertIn("$HOME", remote_cmd)
        r = self._remote_roundtrip(cmd, workdir)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(victim.exists())

    async def test_f8_remote_delete_quotes_tricky_names(self):
        # Spaces, single quotes and glob chars in the name must arrive
        # literally on the remote (no word-splitting, no globbing, no
        # injection) after the ssh space-join round-trip.
        self.write_hosts()
        app = shw.SSHWiz()
        workdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, workdir)
        victims = [Path(workdir) / n for n in ("my file.txt", "we'ird*.txt", "a b")]
        for v in victims:
            v.write_text("bye")
        decoy = Path(workdir) / "keep.txt"  # must not match the glob
        decoy.write_text("keep")
        calls = []

        async def fake_exec(*cmd, **kw):
            calls.append(cmd)
            return _FakeRsyncProc()

        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(side_effect=fake_exec),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                await pilot.press("tab")
                await pilot.pause()
                remote = app.screen.query_one("#remote-list", shw.FileList)
                # each successful delete re-lists the dir (empty here), so
                # re-seed the entry before every press
                for name in ("my file.txt", "we'ird*.txt", "a b"):
                    remote.entries = [shw.FileEntry(name=name, path=name)]
                    await pilot.press("f8")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, shw.ConfirmScreen)
                    await pilot.press("y")
                    await pilot.pause()

        ssh_calls = [c for c in calls if c and c[0] == "ssh" and "--version" not in c]
        self.assertEqual(len(ssh_calls), 3)
        for cmd in ssh_calls:
            r = self._remote_roundtrip(cmd, workdir)
            self.assertEqual(r.returncode, 0, r.stderr)
        for v in victims:
            self.assertFalse(v.exists(), f"{v.name} should be deleted")
        self.assertTrue(decoy.exists(), "glob must stay literal")

    async def test_f8_refuses_root_or_empty_remote_path(self):
        # The target must never be empty or `/`: a missing/empty name must
        # not become `rm -rf -- /` (or `~/`) on the remote host.
        self.write_hosts()
        app = shw.SSHWiz()
        calls = []

        async def fake_exec(*cmd, **kw):
            calls.append(cmd)
            return _FakeRsyncProc()

        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(side_effect=fake_exec),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                await pilot.press("tab")  # active panel = remote
                await pilot.pause()
                remote = app.screen.query_one("#remote-list", shw.FileList)
                for remote_path in ("/", "~"):
                    remote.entries = [shw.FileEntry(name="", path=remote_path)]
                    app.screen.remote_path = remote_path
                    await pilot.press("f8")
                    await pilot.pause()
                ssh_calls = [
                    c for c in calls if c and c[0] == "ssh" and "--version" not in c
                ]
                self.assertEqual(
                    ssh_calls, [], "no ssh command may be sent for root/empty paths"
                )
                status = str(app.screen.query_one("#sync-status", shw.Static).render())
                self.assertIn("cannot delete", status)

    async def test_help_bar_lists_f8_delete(self):
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                helpbar = str(app.screen.query_one("#sync-help", shw.Static).render())
                self.assertIn("F8", helpbar)
                self.assertIn("delete", helpbar)
                # a vertical separator sits between the two columns
                order = [
                    w.id for w in app.screen.query_one("#sync-root").walk_children()
                ]
                self.assertLess(order.index("sync-sep"), order.index("right-col"))
                self.assertGreater(order.index("sync-sep"), order.index("local-list"))
                # the remote path bar shows the host as user@host
                remote_bar = str(
                    app.screen.query_one("#remote-path", shw.Static).render()
                )
                self.assertIn("alice@foo", remote_bar)

    async def test_selection_has_a_visible_highlight(self):
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name="keep.txt", path="/tmp/keep.txt", selected=True),
                    shw.FileEntry(name="drop.txt", path="/tmp/drop.txt"),
                ]
                local.cursor = 0  # cursor on the *selected* row
                local.refresh()
                rendered = local.render()

                def name_style_for(label):
                    idx = rendered.plain.index(label)
                    for span in rendered.spans:
                        if span.start <= idx < span.end:
                            return str(span.style)
                    return ""

                # the cursor row gets a *subtle* blue background so you always
                # know where you are (not the harsh white of reverse)
                self.assertIn("26405b", name_style_for("keep.txt"))
                # selected files are indicated only by the icon: the
                # non-cursor row (drop.txt) is not row-highlighted at all
                self.assertNotIn("26405b", name_style_for("drop.txt"))
                self.assertNotIn("reverse", name_style_for("drop.txt"))

    async def test_hidden_files_hidden_by_default_and_toggled(self):
        self.write_hosts()
        app = shw.SSHWiz()
        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(return_value=_FakeRsyncProc()),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                remote = app.screen.query_one("#remote-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name="visible.txt", path="/tmp/visible.txt"),
                    shw.FileEntry(name=".secret", path="/tmp/.secret"),
                    shw.FileEntry(name=".git", path="/tmp/.git", is_dir=True),
                ]
                remote.entries = list(local.entries)
                # hidden entries are excluded from the visible rows by default
                self.assertEqual({e.name for e in local.filtered}, {"visible.txt"})
                rendered = str(local.render())
                self.assertIn("visible.txt", rendered)
                self.assertNotIn(".secret", rendered)
                # pressing h reveals them in BOTH panels at once
                await pilot.press("h")
                self.assertTrue(local.show_hidden)
                self.assertTrue(remote.show_hidden)
                self.assertEqual(
                    {e.name for e in local.filtered}, {".git", ".secret", "visible.txt"}
                )
                rendered = str(local.render())
                self.assertIn(".secret", rendered)
                self.assertIn(".git", rendered)
                # the status line and the local path bar reflect the state
                status = str(app.screen.query_one("#sync-status", shw.Static).render())
                self.assertIn("hidden files shown", status)
                local_bar = str(
                    app.screen.query_one("#local-path", shw.Static).render()
                )
                self.assertIn("(hidden)", local_bar)
                # pressing h again hides them once more
                await pilot.press("h")
                self.assertFalse(local.show_hidden)
                self.assertEqual({e.name for e in local.filtered}, {"visible.txt"})
                status = str(app.screen.query_one("#sync-status", shw.Static).render())
                self.assertIn("hidden files hidden", status)
                local_bar = str(
                    app.screen.query_one("#local-path", shw.Static).render()
                )
                self.assertNotIn("(hidden)", local_bar)

    async def test_progress_flag_gated_on_rsync_version(self):
        # --info=progress2 needs rsync >= 3.1 on BOTH ends; an older (or
        # unknown) remote would reject the flag, so the command must omit it
        self.write_hosts()
        for remote_ver, expect in (
            ((3, 2, 0), True),
            ((3, 0, 9), False),
            (None, False),
        ):
            app = shw.SSHWiz()
            calls = []

            async def fake_exec(*cmd, calls=calls, **kw):
                calls.append(cmd)
                return _FakeRsyncProc()

            async def no_probe(self):
                pass

            with (
                mock.patch.object(
                    shw.asyncio,
                    "create_subprocess_exec",
                    new=mock.AsyncMock(side_effect=fake_exec),
                ),
                mock.patch.object(
                    shw,
                    "local_rsync_version",
                    return_value=(3, 2, 0),
                ),
                mock.patch.object(shw.FileSyncScreen, "_probe_remote_rsync", no_probe),
            ):
                async with app.run_test(size=(120, 30)) as pilot:
                    await pilot.press("ctrl+s")
                    app.screen.remote_rsync = remote_ver
                    local = app.screen.query_one("#local-list", shw.FileList)
                    local.entries = [
                        shw.FileEntry(name="r.txt", path="/tmp/r.txt", selected=True)
                    ]
                    await pilot.press("f5")
                    await pilot.pause()
            transfer = [
                c for c in calls if c and c[0] == "rsync" and "--list-only" not in c
            ]
            self.assertTrue(transfer)
            self.assertEqual("--info=progress2" in transfer[0], expect)

    async def test_transfer_parses_progress2_stream(self):
        # progress2 output is \r-separated and interleaved with -i lines;
        # the transfer must parse cumulative bytes/percent from it
        self.write_hosts()
        app = shw.SSHWiz()
        progress_out = (
            ">f+++++++++ a.bin\n"
            "     10.00M  50%    1.00MB/s    0:00:01 (xfr#0, to-chk=1/2)\r"
            "     20.00M 100%    1.00MB/s    0:00:02 (xfr#2, to-chk=0/2)\n"
            ">f+++++++++ b.bin\n"
        )

        async def no_probe(self):
            pass

        with (
            mock.patch.object(
                shw.asyncio,
                "create_subprocess_exec",
                new=mock.AsyncMock(
                    return_value=_FakeRsyncProc(raw_stdout=progress_out.encode())
                ),
            ),
            mock.patch.object(
                shw,
                "local_rsync_version",
                return_value=(3, 2, 0),
            ),
            mock.patch.object(shw.FileSyncScreen, "_probe_remote_rsync", no_probe),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                app.screen.remote_rsync = (3, 2, 0)
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name="a.bin", path="/tmp/a.bin", selected=True),
                    shw.FileEntry(name="b.bin", path="/tmp/b.bin", selected=True),
                ]
                await pilot.press("f5")
                await pilot.pause()
                await pilot.pause()
                status = str(app.screen.query_one("#sync-status", shw.Static).render())
                self.assertIn("done", status)
                self.assertEqual(app.screen._xfer_bytes, 20000000)
                self.assertEqual(app.screen._pct, 100)
                self.assertAlmostEqual(app.screen._speed, 1.0e6, delta=1)

    async def test_transfer_shows_progress_before_exit(self):
        # regression: the status box must update while rsync is still running,
        # not only after it exits. The worker feeds the screen via a
        # UI-thread message; this test uses a proc that emits one chunk then
        # stalls, letting us check mid-transfer state.
        #
        # The samples are verbatim rsync 3.5.2 output (with -h, which
        # build_transfer_cmd always passes): two-char 'KB'/'MB' units. An
        # earlier version of this test used '10.00M', a spelling real rsync
        # never prints, so it passed while the live bar stayed at 0%.
        self.write_hosts()
        app = shw.SSHWiz()

        # first chunk: one itemize line + partial progress2 update
        mid_out = (
            ">f+++++++++ a.bin\n"
            "          10.5MB  50%    1.00MB/s    0:00:01 "
            "(xfr#1, to-chk=1/2)\r"
        ).encode()
        # final chunk: last sample plus the itemize line for b.bin
        end_out = (
            "          21.0MB 100%       0B/s    0:00:00 "
            "(xfr#2, to-chk=0/2)\r\n"
            ">f+++++++++ b.bin\n"
        ).encode()

        class _SlowProc:
            """Rsync proc: yields one chunk per stage, stalling between stages
            until the test opens the next gate. The stalls let the test inspect
            the live render at each point (mid-transfer, final sample, exit).
            """

            returncode = None
            stdin = None

            def __init__(self, chunks):
                self._chunks = list(chunks)
                self._stage = 0
                # stage 0 is delivered immediately; every later stage waits
                self._gates = [asyncio.Event(),
                               *[asyncio.Event() for _ in chunks[1:]]]
                self.stderr = _FakeStream(b"")

            @property
            def stdout(self):
                return self

            async def read(self, n=-1):
                i = self._stage
                self._stage += 1
                if i >= len(self._chunks):
                    return b""
                if i:
                    await self._gates[i].wait()
                return self._chunks[i]

            async def __anext__(self):
                chunk = await self.read()
                if not chunk:
                    raise StopAsyncIteration
                return chunk

            def __aiter__(self):
                return self

            async def wait(self):
                return 0

            async def communicate(self):
                return (b"".join(self._chunks), b"")

            def kill(self):
                for g in self._gates:
                    g.set()

        proc = _SlowProc([mid_out, end_out, b""])

        async def no_probe(self):
            pass

        with (
            mock.patch.object(
                shw.asyncio,
                "create_subprocess_exec",
                new=mock.AsyncMock(return_value=proc),
            ),
            mock.patch.object(shw, "local_rsync_version", return_value=(3, 2, 0)),
            mock.patch.object(shw.FileSyncScreen, "_probe_remote_rsync", no_probe),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                app.screen.remote_rsync = (3, 2, 0)
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name="a.bin", path="/tmp/a.bin", selected=True),
                    shw.FileEntry(name="b.bin", path="/tmp/b.bin", selected=True),
                ]
                await pilot.press("f5")
                # let the worker start, read the first chunk, and the timer tick
                await pilot.pause()
                await pilot.pause()
                await pilot.pause()

                # mid-transfer: the status box must show the itemize line and
                # the live counter/percentage
                status = str(
                    app.screen.query_one("#sync-status", shw.Static).render()
                )
                self.assertIn("a.bin", status)
                self.assertIn("1/2", status)
                self.assertIn("50%", status)
                self.assertGreater(app.screen._xfer_bytes, 0)
                self.assertEqual(app.screen._pct, 50)

                # deliver the final sample *before* rsync exits: the live
                # status must reach 2/2 and 100%. This is the regression --
                # the counter is driven by rsync's xfr# field, so a unit
                # spelling the progress regex does not accept stranded it at
                # 0/2 and 0% for the whole transfer.
                proc._gates[1].set()
                await pilot.pause()
                await pilot.pause()
                await pilot.pause()
                status = str(
                    app.screen.query_one("#sync-status", shw.Static).render()
                )
                self.assertIn("b.bin", status)
                self.assertIn("2/2", status)
                self.assertIn("100%", status)
                self.assertEqual(app.screen._pct, 100)

                # now let rsync exit
                proc._gates[2].set()
                await pilot.pause()
                await pilot.pause()
                await pilot.pause()
                # after exit: done
                status = str(
                    app.screen.query_one("#sync-status", shw.Static).render()
                )
                self.assertIn("done", status)
                # the progress bar is gone: the status box is the only readout
                self.assertEqual(
                    len(app.screen.query("ProgressBar")), 0,
                    "the transfer progress bar should have been removed")

    async def test_status_capped_but_counts_complete(self):
        # Thousands of files: the status box keeps only the last
        # _MAX_STATUS_ITEMS lines (it is max-height 14), but the final
        # counts must cover every item and the oldest lines are dropped
        self.write_hosts()
        app = shw.SSHWiz()
        n = 120
        itemize = "".join(f">f+++++++++ f{i:03d}.bin\n" for i in range(n))

        async def no_probe(self):
            pass

        with (
            mock.patch.object(
                shw.asyncio,
                "create_subprocess_exec",
                new=mock.AsyncMock(
                    return_value=_FakeRsyncProc(raw_stdout=itemize.encode())
                ),
            ),
            # rsync < 3.1: no --info=progress2, itemize lines only
            mock.patch.object(shw, "local_rsync_version", return_value=(3, 0, 0)),
            mock.patch.object(shw.FileSyncScreen, "_probe_remote_rsync", no_probe),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                app.screen.remote_rsync = None
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(
                        name=f"f{i:03d}.bin", path=f"/tmp/f{i:03d}.bin", selected=True
                    )
                    for i in range(n)
                ]
                await pilot.press("f5")
                await pilot.pause()
                await pilot.pause()
                status = str(app.screen.query_one("#sync-status", shw.Static).render())
        self.assertIn(f"done  {n} file(s)", status)
        self.assertIn("earlier item(s) not shown", status)
        self.assertIn("f119.bin", status)  # newest item still shown
        self.assertNotIn("f000.bin", status)  # oldest dropped from display

    async def test_local_listing_runs_off_ui_thread(self):
        # list_local_dir stats every entry (~40 ms on a 20k-file dir); it
        # must not block the UI thread while a directory is opened
        self.write_hosts()
        app = shw.SSHWiz()
        ui_thread = threading.get_ident()
        seen = {}
        orig = shw.list_local_dir

        def threaded(path):
            seen["thread"] = threading.get_ident()
            return orig(path)

        with mock.patch.object(shw, "list_local_dir", threaded):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                await pilot.pause()
        self.assertIn("thread", seen)
        self.assertNotEqual(seen["thread"], ui_thread)

    async def test_esc_during_transfer_asks_confirmation(self):
        self.write_hosts()
        app = shw.SSHWiz()
        stall = _StallRsyncProc()

        async def fake_exec(*cmd, **kw):
            if cmd and cmd[0] == "rsync" and "--list-only" not in cmd:
                return stall
            return _FakeRsyncProc()

        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(side_effect=fake_exec),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                local = app.screen.query_one("#local-list", shw.FileList)
                local.entries = [
                    shw.FileEntry(name="r.txt", path="/tmp/r.txt", selected=True)
                ]
                await pilot.press("f5")
                await pilot.pause()
                self.assertTrue(app.screen.busy)
                # esc must not kill the transfer immediately: it asks first
                await pilot.press("escape")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.ConfirmScreen)
                # 'n' cancels: back on the sync screen, transfer still running
                await pilot.press("n")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.FileSyncScreen)
                self.assertTrue(app.screen.busy)
                # 'y' kills the transfer and closes the screen
                await pilot.press("escape")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.ConfirmScreen)
                await pilot.press("y")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, shw.FileSyncScreen)
                self.assertTrue(stall._killed.is_set())

    async def test_load_remote_url_has_no_port(self):
        # Regression: the rsync --list-only URL for a port-carrying extra
        # host must be user@host:path — rsync splits at the first colon,
        # so the port must not be embedded in the URL (it goes in the -e
        # shell as -p).
        self.extra_hosts.write_text("box  bob@example.com:8022\n")
        app = shw.SSHWiz()
        calls = []

        async def fake_exec(*cmd, calls=calls, **kw):
            calls.append(cmd)
            return _FakeRsyncProc()

        with mock.patch.object(
            shw.asyncio,
            "create_subprocess_exec",
            new=mock.AsyncMock(side_effect=fake_exec),
        ):
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.press("ctrl+s")
                await pilot.pause()

        list_calls = [c for c in calls if c and c[0] == "rsync" and "--list-only" in c]
        self.assertTrue(list_calls)
        cmd = list_calls[0]
        shell = cmd[cmd.index("-e") + 1]
        url = cmd[cmd.index("-e") + 2]
        self.assertEqual(url, "bob@example.com:~/")
        self.assertIn("-p 8022", shell)


class NewHostSpecTest(unittest.TestCase):
    def test_block_name_defaults_to_host(self):
        s = shw.NewHost(host="web1.example.com", user="alice")
        self.assertEqual(s.block_name, "web1.example.com")
        self.assertEqual(s.target, "alice@web1.example.com")

    def test_block_name_uses_alias(self):
        s = shw.NewHost(host="10.0.0.5", user="bob", name="db")
        self.assertEqual(s.block_name, "db")
        self.assertEqual(s.target, "bob@10.0.0.5")

    def test_valid_port(self):
        for ok in ("22", "2222", "65535"):
            self.assertTrue(shw.valid_port(ok), ok)
        for bad in ("", "0", "65536", "abc", "22x", "-1", "1.5"):
            self.assertFalse(shw.valid_port(bad), bad)

    def test_valid_host(self):
        for ok in (
            "ryzen9",
            "web1.example.com",
            "my_host",
            "a",
            "1234",
            "10.0.1.5",
            "192.168.1.1",
            "fe80::1",
            "2001:db8::42",
        ):
            self.assertTrue(shw.valid_host(ok), ok)
        for bad in (
            "",
            "   ",
            "web 1",
            "host!",
            "a..b",
            ".hidden",
            "999.1.1.1",
            "300.300.300.300",
            "a" * 254,
            "-lead",
            "trail-",
        ):
            self.assertFalse(shw.valid_host(bad), bad)


class BuildCopyidCmdTest(unittest.TestCase):
    def spec(self, **kw):
        base = {
            "host": "web1.example.com",
            "user": "alice",
            "key": "/home/u/.ssh/id_ed25519",
        }
        base.update(kw)
        return shw.NewHost(**base)

    def test_default_port_no_p(self):
        self.assertEqual(
            shw.build_copyid_cmd(self.spec()),
            [
                "ssh-copy-id",
                "-i",
                "/home/u/.ssh/id_ed25519",
                "-o",
                "PubkeyAuthentication=no",
                "alice@web1.example.com",
            ],
        )

    def test_nondefault_port(self):
        self.assertEqual(
            shw.build_copyid_cmd(self.spec(port="2222")),
            [
                "ssh-copy-id",
                "-i",
                "/home/u/.ssh/id_ed25519",
                "-o",
                "PubkeyAuthentication=no",
                "-p",
                "2222",
                "alice@web1.example.com",
            ],
        )

    def test_no_publickey_auth(self):
        # skip publickey auth so a crowded ssh agent can't trip the server's
        # "Too many authentication failures" before the password prompt
        cmd = shw.build_copyid_cmd(self.spec())
        self.assertIn("-o", cmd)
        self.assertIn("PubkeyAuthentication=no", cmd)

    def test_no_force_flag(self):
        # re-runs are idempotent: an existing key is reported, not duplicated
        self.assertNotIn("-f", shw.build_copyid_cmd(self.spec()))


class BuildProbeCmdTest(unittest.TestCase):
    def spec(self, **kw):
        base = {
            "host": "web1.example.com",
            "user": "alice",
            "key": "/home/u/.ssh/id_ed25519",
        }
        base.update(kw)
        return shw.NewHost(**base)

    def test_shape(self):
        cmd = shw.build_probe_cmd(self.spec())
        self.assertEqual(cmd[0], "ssh")
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn(f"ConnectTimeout={shw.PROBE_TIMEOUT}", cmd)
        self.assertEqual(cmd[cmd.index("-i") + 1], "/home/u/.ssh/id_ed25519")
        self.assertNotIn("-p", cmd)
        self.assertEqual(cmd[-2:], ["alice@web1.example.com", "true"])

    def test_nondefault_port_and_ssh_default_key(self):
        cmd = shw.build_probe_cmd(self.spec(port="8022", key=""))
        self.assertEqual(cmd[cmd.index("-p") + 1], "8022")
        self.assertNotIn("-i", cmd)
        self.assertEqual(cmd[-2:], ["alice@web1.example.com", "true"])


class ClassifyProbeTest(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(shw.classify_probe(0, ""), "ok")
        self.assertEqual(shw.classify_probe(0, "harmless noise"), "ok")

    def test_nokey_on_permission_denied(self):
        self.assertEqual(
            shw.classify_probe(255, "Permission denied (publickey,password)."), "nokey"
        )

    def test_down_variants(self):
        for err in (
            ("ssh: connect to host web1 port 22: Connection timed out"),
            ("ssh: connect to host web1 port 22: Connection refused"),
            ("ssh: Could not resolve hostname web1: Name or service not known"),
            ("kex_exchange_identification: Connection reset by peer"),
        ):
            self.assertEqual(shw.classify_probe(255, err), "down", err)
        self.assertEqual(shw.classify_probe(1, "some other failure"), "down")


class SshKeyDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = Path(self._tmp.name)

    def write_pub(self, name, key_type, comment=""):
        (self.d / (name + ".pub")).write_text(
            f"{key_type} AAAAC3Nz{(' ' + comment) if comment else ''}\n"
        )

    def test_finds_pairs_sorted(self):
        (self.d / "id_ed25519").write_text("priv")
        self.write_pub("id_ed25519", "ssh-ed25519", "antoine@laptop")
        (self.d / "id_rsa").write_text("priv")
        self.write_pub("id_rsa", "ssh-rsa")  # no comment
        keys = shw.find_ssh_keys(self.d)
        self.assertEqual([k.name for k in keys], ["id_ed25519", "id_rsa"])
        self.assertEqual(keys[0].type, "ssh-ed25519")
        self.assertEqual(keys[0].comment, "antoine@laptop")
        self.assertEqual(keys[1].comment, "")
        self.assertEqual(keys[0].path, self.d / "id_ed25519")

    def test_skips_incomplete_and_unrelated(self):
        (self.d / "id_ecdsa").write_text("priv")  # no .pub
        (self.d / "id_orphan.pub").write_text("ssh-rsa X")  # no private key
        (self.d / "id_dir").mkdir()  # not a file
        (self.d / "notes.txt").write_text("hello")
        (self.d / "id_bad").write_text("priv")
        (self.d / "id_bad.pub").write_text("ssh-rsa\n")  # malformed .pub
        self.assertEqual(shw.find_ssh_keys(self.d), [])

    def test_missing_dir(self):
        self.assertEqual(shw.find_ssh_keys(self.d / "nope"), [])


class SanitizeKeyNameTest(unittest.TestCase):
    def test_hostname_keeps_dots(self):
        self.assertEqual(
            shw.sanitize_key_name("web1.example.com"), "id_ed25519_web1.example.com"
        )

    def test_ipv6(self):
        self.assertEqual(shw.sanitize_key_name("2001:db8::1"), "id_ed25519_2001-db8-1")

    def test_special_chars(self):
        self.assertEqual(shw.sanitize_key_name("a b/c"), "id_ed25519_a-b-c")

    def test_nothing_usable(self):
        self.assertEqual(shw.sanitize_key_name(":::"), "id_ed25519_host")

    def test_leading_dot_stripped(self):
        self.assertEqual(shw.sanitize_key_name(".hidden"), "id_ed25519_hidden")


class GenerateKeyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = Path(self._tmp.name)

    def test_existing_key_raises_before_keygen(self):
        (self.d / "id_ed25519_web1").write_text("priv")
        with (
            mock.patch.object(shw.subprocess, "run") as run,
            self.assertRaises(FileExistsError),
        ):
            shw.generate_key("web1", "alice", self.d)
        run.assert_not_called()  # never overwrites an existing key

    def test_existing_pub_also_raises(self):
        (self.d / "id_ed25519_web1.pub").write_text("ssh-ed25519 X")
        with self.assertRaises(FileExistsError):
            shw.generate_key("web1", "alice", self.d)

    def test_command_and_result(self):
        path = self.d / "id_ed25519_web1"
        proc = mock.Mock(returncode=0, stderr="")
        with mock.patch.object(shw.subprocess, "run", return_value=proc) as run:
            out = shw.generate_key("web1", "alice", self.d)
        self.assertEqual(out, path)
        run.assert_called_once_with(
            [
                "ssh-keygen",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                "alice@web1",
                "-f",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_keygen_failure_raises(self):
        proc = mock.Mock(returncode=255, stderr="boom\n")
        with (
            mock.patch.object(shw.subprocess, "run", return_value=proc) as _run,
            self.assertRaises(RuntimeError) as cm,
        ):
            shw.generate_key("web1", "alice", self.d)
        self.assertIn("boom", str(cm.exception))

    def test_keygen_missing_raises(self):
        with (
            mock.patch.object(shw.subprocess, "run", side_effect=FileNotFoundError),
            self.assertRaises(RuntimeError),
        ):
            shw.generate_key("web1", "alice", self.d)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen not installed")
    def test_real_keygen(self):
        out = shw.generate_key("web1.example.com", "alice", self.d)
        self.assertTrue(out.is_file())
        pub = out.with_name(out.name + ".pub")
        self.assertTrue(pub.is_file())
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        fields = pub.read_text().split()
        self.assertEqual(fields[0], "ssh-ed25519")
        self.assertEqual(fields[2], "alice@web1.example.com")


class RenderConfigBlockTest(unittest.TestCase):
    def spec(self, **kw):
        base = {
            "host": "web1.example.com",
            "user": "alice",
            "key": "/home/u/.ssh/id_ed25519",
        }
        base.update(kw)
        return shw.NewHost(**base)

    def test_minimal(self):
        # name == host and port 22: no HostName, no Port
        self.assertEqual(
            shw.render_config_block(self.spec(), when="2026-01-02"),
            "# added by ssh-wiz on 2026-01-02\n"
            "Host web1.example.com\n"
            "    User alice\n"
            "    IdentityFile /home/u/.ssh/id_ed25519\n",
        )

    def test_alias_and_port(self):
        text = shw.render_config_block(
            self.spec(name="web", port="2222"), when="2026-01-02"
        )
        self.assertIn("Host web\n", text)
        self.assertIn("    HostName web1.example.com\n", text)
        self.assertIn("    Port 2222\n", text)
        self.assertIn("    User alice\n", text)

    def test_no_key_omits_identityfile(self):
        self.assertNotIn(
            "IdentityFile", shw.render_config_block(self.spec(key=""), when="x")
        )


class BackupSshConfigTest(TempPathsTestCase):
    def test_no_config_no_backup(self):
        self.assertIsNone(shw.backup_ssh_config())

    def test_backup_contents_and_mode(self):
        self.ssh_config.write_text("Host old\n    User bob\n")
        bak = shw.backup_ssh_config()
        self.assertEqual(bak, self.ssh_config.with_name("ssh_config.bak"))
        self.assertEqual(bak.read_text(), "Host old\n    User bob\n")
        self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)


class AppendHostToConfigTest(TempPathsTestCase):
    def spec(self, **kw):
        base = {
            "host": "web1.example.com",
            "user": "alice",
            "key": "/home/u/.ssh/id_ed25519",
        }
        base.update(kw)
        return shw.NewHost(**base)

    def test_creates_config_0600_no_backup(self):
        shw.append_host_to_config(self.spec(), when="2026-01-02")
        self.assertIn("Host web1.example.com", self.ssh_config.read_text())
        self.assertEqual(stat.S_IMODE(self.ssh_config.stat().st_mode), 0o600)
        self.assertFalse(self.ssh_config.with_name("ssh_config.bak").exists())

    def test_backup_is_previous_state(self):
        self.ssh_config.write_text("Host old\n    User bob\n")
        shw.append_host_to_config(self.spec(), when="2026-01-02")
        bak = self.ssh_config.with_name("ssh_config.bak")
        self.assertEqual(bak.read_text(), "Host old\n    User bob\n")
        self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)
        # old block, one blank line, then the new block
        self.assertEqual(
            self.ssh_config.read_text(),
            "Host old\n    User bob\n\n"
            "# added by ssh-wiz on 2026-01-02\n"
            "Host web1.example.com\n"
            "    User alice\n"
            "    IdentityFile /home/u/.ssh/id_ed25519\n",
        )

    def test_existing_mode_preserved(self):
        self.ssh_config.write_text("Host old\n")
        os.chmod(self.ssh_config, 0o644)
        shw.append_host_to_config(self.spec(), when="x")
        self.assertEqual(stat.S_IMODE(self.ssh_config.stat().st_mode), 0o644)

    def test_no_trailing_newline_fixed(self):
        self.ssh_config.write_text("Host old\n    User bob")  # no final \n
        shw.append_host_to_config(self.spec(), when="x")
        self.assertIn("User bob\n\n# added by ssh-wiz", self.ssh_config.read_text())

    def test_second_write_refreshes_backup(self):
        self.ssh_config.write_text("Host a\n    User x\n")
        shw.append_host_to_config(self.spec(name="w1"), when="x")
        shw.append_host_to_config(self.spec(name="w2"), when="x")
        bak = self.ssh_config.with_name("ssh_config.bak")
        # the .bak holds the state after the first write, not the original
        self.assertIn("Host w1", bak.read_text())
        self.assertNotIn("Host w2", bak.read_text())

    def test_collision_refused_before_any_write(self):
        self.ssh_config.write_text("Host web1.example.com\n    User bob\n")
        with self.assertRaises(ValueError):
            shw.append_host_to_config(self.spec(), when="x")
        self.assertEqual(
            self.ssh_config.read_text(), "Host web1.example.com\n    User bob\n"
        )
        self.assertFalse(self.ssh_config.with_name("ssh_config.bak").exists())


class ConfigCollisionAndShadowTest(TempPathsTestCase):
    def test_config_has_host_exact(self):
        self.ssh_config.write_text(
            "Host web1 web1-alias\n    User a\nHost other\n    User b\n"
        )
        self.assertTrue(shw.config_has_host("web1"))
        self.assertTrue(shw.config_has_host("web1-alias"))
        self.assertFalse(shw.config_has_host("web"))
        self.assertFalse(shw.config_has_host("other-x"))

    def test_config_has_host_missing_file(self):
        self.assertFalse(shw.config_has_host("web1"))

    def test_wildcards_do_not_count_as_collision(self):
        self.ssh_config.write_text("Host *\n    User wildcard\n")
        self.assertFalse(shw.config_has_host("web1"))

    def test_wildcard_shadows(self):
        self.ssh_config.write_text(
            "Host *\n    User a\n"
            "Host web*\n    User b\n"
            "Host web1\n    User c\n"
            "Host db1\n    User d\n"
        )
        self.assertEqual(shw.wildcard_shadows("web1"), ["*", "web*"])
        self.assertEqual(shw.wildcard_shadows("db1"), ["*"])
        self.assertEqual(shw.wildcard_shadows("other"), ["*"])

    def test_wildcard_shadows_missing_file(self):
        self.assertEqual(shw.wildcard_shadows("web1"), [])

    def test_find_config_line_path_param(self):
        other = self.ssh_config.with_name("other_config")
        other.write_text("Host zed\n    User z\n")
        self.ssh_config.write_text("Host alpha\n    User a\n")
        self.assertEqual(shw.find_config_line("zed", other), 1)
        self.assertIsNone(shw.find_config_line("zed"))


class AddHostTuiTest(TempPathsTestCase, unittest.IsolatedAsyncioTestCase):
    """Pilot tests for the ^a host onboarding wizard (AddHostScreen)."""

    def make_keys(self, *names):
        """A temp key dir holding fake keypairs named after `names`."""
        d = Path(tempfile.mkdtemp(prefix="ssh-wiz-wizkeys-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        for n in names:
            (d / n).write_text("fake private key")
            (d / (n + ".pub")).write_text(f"ssh-ed25519 AAAA wiz@laptop {n}\n")
        return d

    def push_wizard(self, app, keys):
        app.push_screen(shw.AddHostScreen(keys))

    @staticmethod
    def fill(app, host="web1.example.com", port="22", user=None, name=""):
        scr = app.screen
        scr.query_one("#add-host", shw.Input).value = host
        scr.query_one("#add-port", shw.Input).value = port
        if user is not None:
            scr.query_one("#add-user", shw.Input).value = user
        scr.query_one("#add-name", shw.Input).value = name

    @staticmethod
    def status_of(app):
        scr = app.screen
        if not isinstance(scr, shw.AddHostScreen):
            return ""
        return str(scr.query_one("#add-status", shw.Static).render())

    @staticmethod
    async def wait_until(pilot, pred, tries=100):
        for _ in range(tries):
            if pred():
                return
            await pilot.pause()

    def suspend_stub(self):
        return mock.patch.object(
            shw.SSHWiz, "suspend", new=lambda self: contextlib.nullcontext()
        )

    async def test_ctrl_a_opens_and_esc_cancels(self):
        app = shw.SSHWiz()
        with mock.patch.object(shw, "find_ssh_keys", return_value=[]):
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.press("ctrl+a")
                self.assertIsInstance(app.screen, shw.AddHostScreen)
                await pilot.press("escape")
                self.assertNotIsInstance(app.screen, shw.AddHostScreen)

    async def test_backspace_and_tab_navigate(self):
        """Regression: keys must reach the focused Input's bindings
        (backspace) and the Screen's bindings (tab / shift+tab)."""
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        async with app.run_test(size=(100, 30)) as pilot:
            self.push_wizard(app, keys)
            await pilot.pause()
            host = app.screen.query_one("#add-host", shw.Input)
            port = app.screen.query_one("#add-port", shw.Input)
            user = app.screen.query_one("#add-user", shw.Input)
            self.assertIs(app.focused, host)
            await pilot.press("h", "e", "l", "l", "o")
            await pilot.pause()
            self.assertEqual(host.value, "hello")
            await pilot.press("backspace", "backspace")
            await pilot.pause()
            self.assertEqual(host.value, "hel")
            await pilot.press("tab")
            await pilot.pause()
            self.assertIs(app.focused, port)
            await pilot.press("tab")
            await pilot.pause()
            self.assertIs(app.focused, user)
            await pilot.press("shift+tab")
            await pilot.pause()
            self.assertIs(app.focused, port)

    async def test_keys_do_not_leak_to_background(self):
        """Regression: while the wizard is open, keys must not mutate the
        background host list (cursor/filter) or switch its category tab —
        they used to bubble to the App's catch-all on_key and drive the
        background list. Tab navigation inside the wizard must still work."""
        self.ssh_config.write_text("Host alpha\n  User alice\nHost beta\n  User bob\n")
        self.categories.write_text("LAN  alpha\nWORK  beta\n")
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        async with app.run_test(size=(100, 30)) as pilot:
            self.push_wizard(app, keys)
            await pilot.pause()
            hl = app.query_one(shw.HostList)
            self.assertEqual(hl.cursor, 0)
            self.assertEqual(hl.filter, "")
            self.assertEqual(app.current_cat, shw.ALL_CATEGORY)
            host = app.screen.query_one("#add-host", shw.Input)
            port = app.screen.query_one("#add-port", shw.Input)
            self.assertIs(app.focused, host)
            # need >1 host so a leaked down/end/pagedown would move the cursor
            self.assertGreater(len(hl.shown), 1)
            # list-navigation keys: must not scroll the background list
            for key in ("down", "end", "pagedown"):
                await pilot.press(key)
                await pilot.pause()
                self.assertEqual(hl.cursor, 0, f"{key} moved the bg cursor")
            self.assertEqual(hl.filter, "")
            self.assertEqual(app.current_cat, shw.ALL_CATEGORY)
            self.assertIs(app.focused, host)
            # category keys: must not switch the background tab
            for key in ("right", "left"):
                await pilot.press(key)
                await pilot.pause()
                self.assertEqual(
                    app.current_cat, shw.ALL_CATEGORY, f"{key} switched the bg category"
                )
            self.assertIs(app.focused, host)
            # tab navigation inside the wizard still works
            await pilot.press("tab")
            await pilot.pause()
            self.assertIs(app.focused, port)
            await pilot.press("shift+tab")
            await pilot.pause()
            self.assertIs(app.focused, host)

    async def test_enter_starts_add(self):
        """Enter in a field starts the add (here: validation feedback)."""
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        async with app.run_test(size=(100, 30)) as pilot:
            self.push_wizard(app, keys)
            await pilot.pause()
            await pilot.press("enter")
            await self.wait_until(
                pilot, lambda: "required" in self.status_of(app).lower()
            )
            self.assertIsInstance(app.screen, shw.AddHostScreen)

    async def test_preview_and_key_select(self):
        """Key picker: Select dropdown; picking an option updates the
        preview, and the chosen key is what the wizard uses."""
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        async with app.run_test(size=(100, 30)) as pilot:
            self.push_wizard(app, keys)
            await pilot.pause()
            user = app.screen.query_one("#add-user", shw.Input).value
            self.fill(app, host="web1.example.com", name="web")
            await pilot.pause()
            preview = str(app.screen.query_one("#add-preview", shw.Static).render())
            self.assertIn("Host web", preview)
            self.assertIn("HostName web1.example.com", preview)
            self.assertIn(f"User {user}", preview)
            self.assertIn("IdentityFile", preview)
            self.assertIn("then connect with:  ssh web", preview)
            sel = app.screen.query_one("#add-key", shw.Select)
            self.assertTrue(sel.value.endswith("id_ed25519"))
            # open the dropdown (click) and pick 'generate new' with the
            # keyboard: the cursor starts on the current value, so one
            # 'down' reaches the last option with a single key available
            await pilot.click("#add-key")
            await pilot.pause()
            await pilot.press("down", "enter")
            await pilot.pause()
            self.assertEqual(sel.value, "")
            # picking 'generate new' drops IdentityFile from the preview
            preview = str(app.screen.query_one("#add-preview", shw.Static).render())
            self.assertNotIn("IdentityFile", preview)
            # and back to the existing key: open, one 'up', enter
            await pilot.click("#add-key")
            await pilot.pause()
            await pilot.press("up", "enter")
            await pilot.pause()
            self.assertTrue(sel.value.endswith("id_ed25519"))

    async def test_validation_errors(self):
        keys = self.make_keys()
        app = shw.SSHWiz()
        async with app.run_test(size=(100, 30)) as pilot:
            self.push_wizard(app, keys)
            await pilot.pause()
            await pilot.click("#add-btn")
            await self.wait_until(
                pilot, lambda: "host is required" in self.status_of(app)
            )
            self.assertIsInstance(app.screen, shw.AddHostScreen)
            self.fill(app, host="web1.example.com", port="99999")
            await pilot.pause()
            await pilot.click("#add-btn")
            await self.wait_until(
                pilot, lambda: "port must be a number" in self.status_of(app)
            )
            self.fill(app, host="web 1")
            await pilot.pause()
            await pilot.click("#add-btn")
            await self.wait_until(
                pilot, lambda: "not a valid hostname or IP" in self.status_of(app)
            )

    async def test_port_rejects_letters(self):
        """The port field is digits-only: letters can't be typed or pasted."""
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        async with app.run_test(size=(100, 30)) as pilot:
            self.push_wizard(app, keys)
            await pilot.pause()
            port = app.screen.query_one("#add-port", shw.Input)
            port.value = ""
            port.focus()
            await pilot.pause()
            await pilot.press("8", "0", "a", "b", "8")
            await pilot.pause()
            self.assertEqual(port.value, "808")  # letters dropped
            port.insert_text_at_cursor("80x80")  # non-digit paste rejected
            await pilot.pause()
            self.assertEqual(port.value, "808")

    async def test_host_live_validation(self):
        """An invalid host tints the field -invalid; a valid one clears it."""
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        async with app.run_test(size=(100, 30)) as pilot:
            self.push_wizard(app, keys)
            await pilot.pause()
            host = app.screen.query_one("#add-host", shw.Input)
            self.assertFalse(host.has_class("-invalid"))
            for bad in ("web 1", "999.1.1.1", "host!"):
                host.value = bad
                await pilot.pause()
                self.assertTrue(host.has_class("-invalid"), bad)
            for good in ("web1.example.com", "10.0.1.5", "fe80::1"):
                host.value = good
                await pilot.pause()
                self.assertFalse(host.has_class("-invalid"), good)

    async def test_collision_refuses_without_ssh(self):
        self.ssh_config.write_text("Host web1.example.com\n    User bob\n")
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        run = mock.Mock()
        with mock.patch.object(shw.subprocess, "run", run):
            async with app.run_test(size=(100, 30)) as pilot:
                self.push_wizard(app, keys)
                await pilot.pause()
                self.fill(app, host="web1.example.com")
                await pilot.pause()
                await pilot.click("#add-btn")
                await self.wait_until(
                    pilot, lambda: "already in" in self.status_of(app)
                )
                self.assertIsInstance(app.screen, shw.AddHostScreen)
        run.assert_not_called()
        self.assertEqual(
            self.ssh_config.read_text(), "Host web1.example.com\n    User bob\n"
        )

    async def test_happy_path(self):
        self.ssh_config.write_text("Host old\n    User bob\n")
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        run = mock.Mock(return_value=mock.Mock(returncode=0, stderr=""))
        with (
            mock.patch.object(shw.subprocess, "run", run),
            self.suspend_stub(),
            mock.patch.object(shw.SSHWiz, "notify") as notify,
        ):
            async with app.run_test(size=(100, 30)) as pilot:
                self.push_wizard(app, keys)
                await pilot.pause()
                user = app.screen.query_one("#add-user", shw.Input).value
                self.fill(app, host="web1.example.com", name="web")
                await pilot.pause()
                await pilot.click("#add-btn")
                await self.wait_until(
                    pilot, lambda: not isinstance(app.screen, shw.AddHostScreen)
                )
        cfg = self.ssh_config.read_text()
        self.assertIn("Host old", cfg)  # previous block untouched
        self.assertIn("Host web", cfg)
        self.assertIn("HostName web1.example.com", cfg)
        self.assertIn(f"User {user}", cfg)
        self.assertIn("IdentityFile", cfg)
        bak = self.ssh_config.with_name(self.ssh_config.name + shw.CONFIG_BACKUP_SUFFIX)
        self.assertEqual(bak.read_text(), "Host old\n    User bob\n")
        calls = [" ".join(c.args[0]) for c in run.call_args_list]
        self.assertEqual(len(calls), 2)
        self.assertIn("ssh-copy-id", calls[0])
        self.assertIn("-i ", calls[0])
        self.assertIn("BatchMode=yes", calls[1])
        self.assertTrue(any("added web" in str(c) for c in notify.call_args_list))

    async def test_copyid_failure_stays_open(self):
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        run = mock.Mock(return_value=mock.Mock(returncode=255, stderr=""))
        with (
            mock.patch.object(shw.subprocess, "run", run),
            self.suspend_stub(),
        ):
            async with app.run_test(size=(100, 30)) as pilot:
                self.push_wizard(app, keys)
                await pilot.pause()
                self.fill(app, host="web1.example.com")
                await pilot.pause()
                await pilot.click("#add-btn")
                await self.wait_until(
                    pilot, lambda: "ssh-copy-id failed" in self.status_of(app)
                )
                self.assertIsInstance(app.screen, shw.AddHostScreen)
        self.assertFalse(self.ssh_config.exists())
        self.assertEqual(len(run.call_args_list), 1)

    async def test_probe_nokey_decline(self):
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        run = mock.Mock(
            side_effect=[
                mock.Mock(returncode=0, stderr=""),
                mock.Mock(
                    returncode=255, stderr="Permission denied (publickey,password)."
                ),
            ]
        )
        with (
            mock.patch.object(shw.subprocess, "run", run),
            self.suspend_stub(),
        ):
            async with app.run_test(size=(100, 30)) as pilot:
                self.push_wizard(app, keys)
                await pilot.pause()
                self.fill(app, host="web1.example.com")
                await pilot.pause()
                await pilot.click("#add-btn")
                await self.wait_until(
                    pilot, lambda: isinstance(app.screen, shw.ConfirmScreen)
                )
                await pilot.press("n")
                await pilot.pause()
                self.assertIsInstance(app.screen, shw.AddHostScreen)
        self.assertFalse(self.ssh_config.exists())

    async def test_probe_nokey_accept(self):
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        run = mock.Mock(
            side_effect=[
                mock.Mock(returncode=0, stderr=""),
                mock.Mock(returncode=255, stderr="Permission denied (publickey)."),
            ]
        )
        with (
            mock.patch.object(shw.subprocess, "run", run),
            self.suspend_stub(),
        ):
            async with app.run_test(size=(100, 30)) as pilot:
                self.push_wizard(app, keys)
                await pilot.pause()
                self.fill(app, host="web1.example.com")
                await pilot.pause()
                await pilot.click("#add-btn")
                await self.wait_until(
                    pilot, lambda: isinstance(app.screen, shw.ConfirmScreen)
                )
                await pilot.press("y")
                await self.wait_until(pilot, lambda: self.ssh_config.exists())
                self.assertNotIsInstance(app.screen, shw.AddHostScreen)
        cfg = self.ssh_config.read_text()
        self.assertIn("Host web1.example.com", cfg)

    async def test_generate_key_path(self):
        keys = Path(tempfile.mkdtemp(prefix="ssh-wiz-wizkeys-"))
        self.addCleanup(shutil.rmtree, keys, ignore_errors=True)
        app = shw.SSHWiz()
        fake_key = keys / "id_ed25519_web1.example.com"
        gen = mock.Mock(return_value=fake_key)
        run = mock.Mock(return_value=mock.Mock(returncode=0, stderr=""))
        with (
            mock.patch.object(shw, "generate_key", gen),
            mock.patch.object(shw.subprocess, "run", run),
            self.suspend_stub(),
        ):
            async with app.run_test(size=(100, 30)) as pilot:
                self.push_wizard(app, keys)
                await pilot.pause()
                sel = app.screen.query_one("#add-key", shw.Select)
                self.assertEqual(sel.value, "")  # empty dir -> generate new
                self.fill(app, host="web1.example.com")
                await pilot.pause()
                await pilot.click("#add-btn")
                await self.wait_until(
                    pilot, lambda: not isinstance(app.screen, shw.AddHostScreen)
                )
        gen.assert_called_once()
        self.assertEqual(gen.call_args.args[0], "web1.example.com")
        self.assertIn(f"IdentityFile {fake_key}", self.ssh_config.read_text())

    async def test_demo_add_host(self):
        shw.start_demo()
        self.addCleanup(shw.stop_demo)
        keys = self.make_keys("id_ed25519")
        app = shw.SSHWiz()
        run = mock.Mock()
        with (
            mock.patch.object(shw.subprocess, "run", run),
            mock.patch.object(shw.SSHWiz, "notify") as notify,
        ):
            async with app.run_test(size=(100, 30)) as pilot:
                self.push_wizard(app, keys)
                await pilot.pause()
                self.fill(app, host="new.example.com")
                await pilot.pause()
                await pilot.click("#add-btn")
                await self.wait_until(
                    pilot, lambda: not isinstance(app.screen, shw.AddHostScreen)
                )
        run.assert_not_called()  # no real ssh in demo mode
        self.assertTrue(
            any("would run: ssh-copy-id" in str(c) for c in notify.call_args_list)
        )
        self.assertIn("Host new.example.com", shw.SSH_CONFIG.read_text())


if __name__ == "__main__":
    unittest.main()
