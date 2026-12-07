"""定时激活（Claude Code 启动器 T 键）：到指定时间让 claude 说一句话。

两种对象：
- 根目录临时对话（默认）：在用户目录跑 `claude --print --no-session-persistence`，不存记录，显示回复；
- 某个项目的历史对话：`claude --resume <id> <话>` 恢复该会话并自动发送，进入交互界面。
"""
import os
import re
import shlex
import subprocess
import time
from collections import namedtuple
from datetime import datetime, timedelta

from colorama import Fore, Style

TimedPlan = namedtuple("TimedPlan", "path session_id session_title message")  # path 为 None = 根目录临时对话

PRESET_MESSAGES = ("你好", "继续")
TARGET_OPTIONS = ["根目录临时对话（不存记录）", "选择项目的历史对话", "返回主菜单"]
MESSAGE_OPTIONS = [f"说「{m}」" for m in PRESET_MESSAGES] + ["自定义要说的话", "返回上一步"]
CUSTOM_MESSAGE_INDEX = len(PRESET_MESSAGES)
PAGE_PREV, PAGE_NEXT = -3, -4  # 与 select_from_menu 的翻页返回值一致
WINDOWS_UNSAFE_CHARS = '"%'  # cmd 在双引号内仍会处理这两个字符
TEMP_RUN_TIMEOUT = 180
ERROR_PAUSE_SECONDS = 1.0


def next_trigger_time(raw, now):
    """把 HH:MM 解析成下一次到达的时刻（已过或正好现在则顺延到明天）；格式不对抛 ValueError。"""
    m = re.match(r"^(\d{1,2}):(\d{1,2})$", raw.strip())
    if not m:
        raise ValueError("格式错误，请使用 HH:MM 格式")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("时间范围错误 (小时 0-23, 分钟 0-59)")
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


def message_error(text):
    """自定义的话不能安全传给 claude 时返回原因，否则返回 None。"""
    if not text.strip():
        return "内容不能为空"
    if text.lstrip().startswith("-"):
        return "不能以 - 开头（会被 claude 当成命令行选项）"
    if os.name == "nt":
        bad = [c for c in WINDOWS_UNSAFE_CHARS if c in text]
        if bad:
            return f"Windows 下不能包含 {' '.join(bad)}（cmd 会改写它们）"
    return None


def quote_message(text):
    """把要说的话变成一个 shell 参数。Windows 的 cmd 在双引号内不解释 & | < > ^，
    结尾反斜杠要加倍，否则会把收尾引号转义掉；" 和 % 已由 message_error 拦下。"""
    if os.name == "nt":
        return '"' + re.sub(r"(\\+)$", r"\1\1", text) + '"'
    return shlex.quote(text)


def build_command(plan):
    if plan.path is None:
        return f"claude --print --no-session-persistence {quote_message(plan.message)}"
    return f"claude --resume {plan.session_id} {quote_message(plan.message)}"


class TimedActivation:
    def __init__(self, launcher):
        self.launcher = launcher

    def run(self):
        plan = self.choose_plan()
        if plan is None:
            return
        target_dt = self._ask_trigger_time()
        if target_dt is None:
            return
        if self._wait_until(target_dt, plan):
            self.fire(plan)

    # ---------- 选择：对象 → 要说的话 ----------

    def choose_plan(self):
        """返回 TimedPlan；在第一级菜单按 ESC / 返回主菜单时返回 None。"""
        while True:
            target = self._choose_target()
            if target is None:
                return None
            message = self._choose_message()
            if message is None:
                continue  # 返回上一步：重新选对象
            path, session = target
            if path is None:
                return TimedPlan(None, None, None, message)
            return TimedPlan(path, session["id"], session["title"], message)

    def _choose_target(self):
        """返回 (项目路径, 会话)；根目录临时对话为 (None, None)；取消为 None。"""
        while True:
            choice = self.launcher.select_from_menu(TARGET_OPTIONS, "⏰ 定时激活 · 选择对话")
            if choice == 0:
                return (None, None)
            if choice != 1:
                return None
            picked = self._choose_session()
            if picked is not None:
                return picked

    def _choose_session(self):
        while True:
            path = self._choose_project()
            if path is None:
                return None
            session = self.launcher.pick_session(path, header="⏰ 选择定时会话", allow_pin=False)
            if session:
                return (path, session)

    def _choose_project(self):
        paths = self.launcher.get_all_paths()
        if not paths:
            self._header("定时 Claude 激活")
            print(f"{Fore.YELLOW}⚠️  还没有项目记录，请先在主菜单按 C 创建{Style.RESET_ALL}")
            print(f"\n{Fore.CYAN}按任意键返回...{Style.RESET_ALL}")
            self.launcher._wait_for_key()
            return None

        per_page = self.launcher.paths_per_page
        total_pages = (len(paths) - 1) // per_page + 1
        page = 0
        while True:
            chunk = paths[page * per_page:(page + 1) * per_page]
            options = [f"PROJECT:{os.path.basename(p) or '根目录'}|PATH:{p}" for p in chunk]
            options.append("返回上一步")
            title = "⏰ 选择项目"
            if total_pages > 1:
                title += f" - 第 {page + 1}/{total_pages} 页"
            choice = self.launcher.select_from_menu(options, title, paged=True)
            if choice == PAGE_PREV:
                page = max(page - 1, 0)
            elif choice == PAGE_NEXT:
                page = min(page + 1, total_pages - 1)
            elif 0 <= choice < len(chunk):
                return chunk[choice]
            else:
                return None

    def _choose_message(self):
        while True:
            choice = self.launcher.select_from_menu(MESSAGE_OPTIONS, "⏰ 定时激活 · 到点要说的话")
            if 0 <= choice < CUSTOM_MESSAGE_INDEX:
                return PRESET_MESSAGES[choice]
            if choice != CUSTOM_MESSAGE_INDEX:
                return None
            text = self._ask_custom_message()
            if text is not None:
                return text

    def _ask_custom_message(self):
        while True:
            self._header("定时 Claude 激活 · 自定义要说的话")
            print(f"{Fore.CYAN}💬 请输入到点后发送给 Claude 的话{Style.RESET_ALL}")
            print(f"{Fore.WHITE}💡 输入完成后按 Enter 确认；按 ESC 返回上一步{Style.RESET_ALL}")
            print(f"{Fore.GREEN}➤ {Style.RESET_ALL}", end="", flush=True)
            raw = self.launcher.get_input_with_esc()
            if raw is None:
                return None
            text = raw.strip()
            error = message_error(text)
            if error is None:
                return text
            print(f"\n{Fore.RED}❌ {error}{Style.RESET_ALL}")
            time.sleep(ERROR_PAUSE_SECONDS)

    # ---------- 定时：输入时间 → 倒计时 ----------

    def _ask_trigger_time(self):
        """输入触发时间，格式错则重输；ESC 返回 None。"""
        while True:
            self._header("定时 Claude 激活")
            print(f"{Fore.CYAN}⏰ 请输入触发时间 (格式: HH:MM，本地时区){Style.RESET_ALL}")
            print(f"{Fore.WHITE}💡 例如 09:30 或 23:05；按 ESC 返回主菜单{Style.RESET_ALL}")
            print(f"{Fore.GREEN}➤ {Style.RESET_ALL}", end="", flush=True)
            raw = self.launcher.get_input_with_esc()
            if raw is None:
                return None
            try:
                return next_trigger_time(raw, datetime.now())
            except ValueError as error:
                print(f"\n{Fore.RED}❌ {error}{Style.RESET_ALL}")
                time.sleep(ERROR_PAUSE_SECONDS)

    def _wait_until(self, target_dt, plan):
        """显示计划并倒计时；到点返回 True，按 ESC 取消返回 False。"""
        launcher = self.launcher
        proxy_on = launcher.config.get("use_proxy", True)
        account_info = launcher._get_claude_account()
        self._header("定时 Claude 激活 - 等待中")
        print(f"{Fore.CYAN}🎯 目标时间: {Fore.YELLOW}{target_dt.strftime('%Y-%m-%d %H:%M')}{Style.RESET_ALL}")
        print(f"{Fore.CYAN}👤 当前账号: {Fore.WHITE}{account_info if account_info else '未登录或获取失败'}{Style.RESET_ALL}")
        print(f"{Fore.MAGENTA}🌐 代理: {Fore.WHITE}{launcher.proxy_url if proxy_on else '已关闭'}{Style.RESET_ALL}")
        self._print_plan(plan)
        print(f"{Fore.WHITE}💡 按 ESC 取消并返回主菜单{Style.RESET_ALL}\n")

        while datetime.now() < target_dt:
            total_secs = int((target_dt - datetime.now()).total_seconds())
            h, rest = divmod(total_secs, 3600)
            m, s = divmod(rest, 60)
            print(f"\r{Fore.GREEN}⏳ 剩余时间: {h:02d}:{m:02d}:{s:02d}{Style.RESET_ALL}   ", end="", flush=True)
            if launcher._check_esc_nonblocking():
                print(f"\n\n{Fore.YELLOW}⚠️  已取消定时激活{Style.RESET_ALL}")
                print(f"\n{Fore.CYAN}按任意键返回主菜单...{Style.RESET_ALL}")
                launcher._wait_for_key()
                return False
            time.sleep(0.5)
        print()
        return True

    def _print_plan(self, plan):
        if plan.path is None:
            print(f"{Fore.CYAN}📂 工作目录: {Fore.WHITE}{os.path.expanduser('~')}{Style.RESET_ALL}")
            print(f"{Fore.CYAN}🗂️  对话: {Fore.WHITE}根目录临时对话（不存记录）{Style.RESET_ALL}")
        else:
            title = self.launcher._truncate_display(plan.session_title, 50)
            print(f"{Fore.CYAN}📂 工作目录: {Fore.WHITE}{plan.path}{Style.RESET_ALL}")
            print(f"{Fore.CYAN}🗂️  对话: {Fore.WHITE}{title}{Style.RESET_ALL}")
        print(f"{Fore.CYAN}💬 要说的话: {Fore.WHITE}{plan.message}{Style.RESET_ALL}")

    # ---------- 触发 ----------

    def fire(self, plan):
        print(f"\n{Fore.GREEN}⏰ 时间到，开始激活...{Style.RESET_ALL}\n")
        self.launcher.check_and_start_clash()
        command = build_command(plan)
        if plan.path is None:
            self._run_temporary(command)
        else:  # 交互式恢复会话：话作为首条消息自动发送，之后可继续对话
            self.launcher.execute_claude_command(plan.path, command)

    def _run_temporary(self, command):
        launcher = self.launcher
        env = {**os.environ}
        if launcher.config.get("use_proxy", True):
            env["HTTP_PROXY"] = launcher.proxy_url
            env["HTTPS_PROXY"] = launcher.proxy_url

        print(f"{Fore.CYAN}执行命令: {command}{Style.RESET_ALL}\n")
        try:
            result = subprocess.run(command, shell=True, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", env=env,
                                    cwd=os.path.expanduser("~"), timeout=TEMP_RUN_TIMEOUT)
            if result.returncode == 0:
                reply = (result.stdout or "").strip()
                print(f"{Fore.GREEN}✅ 激活成功！Claude 回复:{Style.RESET_ALL}\n")
                print(f"{Fore.WHITE}{reply if reply else '(空回复)'}{Style.RESET_ALL}")
            else:
                print(f"{Fore.RED}❌ 激活失败 (exit {result.returncode}){Style.RESET_ALL}")
                if result.stderr:
                    print(f"{Fore.RED}{result.stderr.strip()}{Style.RESET_ALL}")
        except subprocess.TimeoutExpired:
            print(f"{Fore.RED}❌ 命令超时（>{TEMP_RUN_TIMEOUT}s），可能是代理或网络问题{Style.RESET_ALL}")
        except OSError as error:
            print(f"{Fore.RED}❌ 执行出错: {error}{Style.RESET_ALL}")

        print(f"\n{Fore.CYAN}按任意键返回主菜单...{Style.RESET_ALL}")
        launcher._wait_for_key()

    def _header(self, title):
        launcher = self.launcher
        launcher.clear_screen()
        launcher.print_gradient_text("\n╔" + "═" * 60 + "╗")
        launcher.print_gradient_text("║" + launcher.center_text(title, 57) + "║")
        launcher.print_gradient_text("╚" + "═" * 60 + "╝\n")
