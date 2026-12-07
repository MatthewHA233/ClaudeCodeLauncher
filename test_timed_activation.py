# -*- coding: utf-8 -*-
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

import timed_activation
from timed_activation import TimedPlan

ROOT_HELLO = TimedPlan(None, None, None, "你好")
SESSION = {"id": "abc-123", "title": "修复登录"}


class NextTriggerTimeTest(unittest.TestCase):
    NOW = datetime(2026, 12, 7, 8, 0, 0)

    def test_later_today(self):
        self.assertEqual(timed_activation.next_trigger_time("09:30", self.NOW),
                         datetime(2026, 12, 7, 9, 30))

    def test_past_or_now_rolls_to_tomorrow(self):
        for raw in ("07:59", "08:00"):
            with self.subTest(raw=raw):
                self.assertEqual(timed_activation.next_trigger_time(raw, self.NOW).day, 8)

    def test_single_digit_fields(self):
        self.assertEqual(timed_activation.next_trigger_time(" 9:5 ", self.NOW),
                         datetime(2026, 12, 7, 9, 5))

    def test_invalid_input_raises_with_reason(self):
        for raw in ("abc", "9", "24:00", "12:60", ""):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                timed_activation.next_trigger_time(raw, self.NOW)


class MessageErrorTest(unittest.TestCase):
    def test_valid_messages(self):
        for text in ("你好", "继续", "a & b | c"):
            with self.subTest(text=text):
                self.assertIsNone(timed_activation.message_error(text))

    def test_blank_or_option_like_rejected(self):
        for text in ("", "   ", "-继续", "--help"):
            with self.subTest(text=text):
                self.assertIsNotNone(timed_activation.message_error(text))

    def test_windows_rejects_chars_cmd_rewrites(self):
        with mock.patch.object(timed_activation.os, "name", "nt"):
            for text in ('说"好"', "100%", "%PATH%"):
                with self.subTest(text=text):
                    self.assertIsNotNone(timed_activation.message_error(text))


class BuildCommandTest(unittest.TestCase):
    def test_root_plan_is_temporary_print(self):
        self.assertEqual(timed_activation.build_command(ROOT_HELLO),
                         "claude --print --no-session-persistence "
                         + timed_activation.quote_message("你好"))

    def test_session_plan_resumes_with_message(self):
        plan = TimedPlan("D:/项目", "abc-123", "修复登录", "继续")
        self.assertEqual(timed_activation.build_command(plan),
                         "claude --resume abc-123 " + timed_activation.quote_message("继续"))


class ShellRoundTripTest(unittest.TestCase):
    """用假 claude 打印收到的 argv，确认消息穿过真实 shell（Windows 还穿过 .cmd 包装）后原样到达。"""
    MESSAGES = ["你好", "继续", "a & b | c > d ^ e < f", "带 空格 的话",
                "结尾反斜杠\\", "感叹号!和'单引号'", "$HOME `x`"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        code = "import sys, json; print(json.dumps(sys.argv[1:]))"
        if os.name == "nt":
            shim = os.path.join(self.tmp.name, "claude.cmd")
            with open(shim, "w", encoding="ascii") as f:
                f.write(f'@"{sys.executable}" -c "{code}" %*\r\n')
        else:
            shim = os.path.join(self.tmp.name, "claude")
            with open(shim, "w", encoding="ascii") as f:
                f.write(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(code)} \"$@\"\n")
            os.chmod(shim, os.stat(shim).st_mode | stat.S_IEXEC)
        self.env = {**os.environ, "PATH": self.tmp.name + os.pathsep + os.environ["PATH"]}

    def argv_for(self, plan):
        result = subprocess.run(timed_activation.build_command(plan), shell=True, cwd=self.tmp.name,
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_messages_arrive_unchanged(self):
        for message in self.MESSAGES:
            with self.subTest(message=message):
                self.assertIsNone(timed_activation.message_error(message))
                self.assertEqual(self.argv_for(TimedPlan(None, None, None, message)),
                                 ["--print", "--no-session-persistence", message])
                self.assertEqual(self.argv_for(TimedPlan("D:/p", "abc-123", "t", message)),
                                 ["--resume", "abc-123", message])


def make_launcher(menu_choices, inputs=(), sessions=(), paths=("D:/项目A", "D:/项目B")):
    launcher = mock.Mock()
    launcher.paths_per_page = 5
    launcher.center_text = lambda text, width: text
    launcher.get_all_paths.return_value = list(paths)
    choices = iter(menu_choices)
    launcher.menus = []

    def select(options, title="", is_main_menu=False, paged=False):
        launcher.menus.append(options)
        return next(choices)

    launcher.select_from_menu = select
    launcher.get_input_with_esc.side_effect = list(inputs)
    launcher.pick_session.side_effect = list(sessions)
    return launcher


class ChoosePlanTest(unittest.TestCase):
    def choose(self, launcher):
        with mock.patch.object(timed_activation.time, "sleep"):
            return timed_activation.TimedActivation(launcher).choose_plan()

    def test_defaults_keep_original_root_hello(self):
        launcher = make_launcher([0, 0])
        self.assertEqual(self.choose(launcher), ROOT_HELLO)
        self.assertIn("你好", launcher.menus[1][0])

    def test_pick_project_session_and_continue(self):
        launcher = make_launcher([1, 1, 1], sessions=[SESSION])
        self.assertEqual(self.choose(launcher), TimedPlan("D:/项目B", "abc-123", "修复登录", "继续"))
        launcher.pick_session.assert_called_once()
        self.assertEqual(launcher.pick_session.call_args.args[0], "D:/项目B")

    def test_session_esc_returns_to_project_list(self):
        launcher = make_launcher([1, 0, 0, 0], sessions=[None, SESSION])
        self.assertEqual(self.choose(launcher).path, "D:/项目A")
        self.assertEqual(launcher.pick_session.call_count, 2)

    def test_project_back_returns_to_target_menu(self):
        launcher = make_launcher([1, -1, 0, 0])
        self.assertEqual(self.choose(launcher), ROOT_HELLO)

    def test_message_back_returns_to_target_menu(self):
        launcher = make_launcher([0, 3, 0, 1])
        self.assertEqual(self.choose(launcher).message, "继续")
        self.assertEqual(len(launcher.menus), 4)

    def test_custom_message_reprompts_until_valid(self):
        launcher = make_launcher([0, 2], inputs=["   ", "-x", "帮我看看进度"])
        self.assertEqual(self.choose(launcher).message, "帮我看看进度")

    def test_custom_message_esc_returns_to_message_menu(self):
        launcher = make_launcher([0, 2, 1], inputs=[None])
        self.assertEqual(self.choose(launcher).message, "继续")

    def test_esc_on_target_menu_cancels(self):
        self.assertIsNone(self.choose(make_launcher([-1])))

    def test_projects_are_paged(self):
        paths = [f"D:/p{i}" for i in range(7)]
        launcher = make_launcher([1, -4, 1, 0], sessions=[SESSION], paths=paths)
        self.assertEqual(self.choose(launcher).path, "D:/p6")


class FireTest(unittest.TestCase):
    def test_root_plan_runs_temporary_print_in_home(self):
        launcher = make_launcher([])
        launcher.config = {"use_proxy": False}
        done = subprocess.CompletedProcess("", 0, stdout="你好！", stderr="")
        with mock.patch.object(timed_activation.subprocess, "run", return_value=done) as run:
            timed_activation.TimedActivation(launcher).fire(TimedPlan(None, None, None, "继续"))
        launcher.check_and_start_clash.assert_called_once_with()
        self.assertEqual(run.call_args.args[0],
                         timed_activation.build_command(TimedPlan(None, None, None, "继续")))
        self.assertEqual(run.call_args.kwargs["cwd"], os.path.expanduser("~"))
        launcher.execute_claude_command.assert_not_called()

    def test_session_plan_opens_interactive_resume(self):
        launcher = make_launcher([])
        plan = TimedPlan("D:/项目", "abc-123", "修复登录", "继续")
        with mock.patch.object(timed_activation.subprocess, "run") as run:
            timed_activation.TimedActivation(launcher).fire(plan)
        launcher.check_and_start_clash.assert_called_once_with()
        launcher.execute_claude_command.assert_called_once_with(
            "D:/项目", timed_activation.build_command(plan))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
