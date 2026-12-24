"""Safe macOS native graphical dialogs (`/usr/bin/osascript` with positional `argv`, zero AppleScript code interpolation).

Used by:
- First-time `install.sh` / `wechat-collector bind` when multiple WeChat accounts exist on a Mac
- Top-right Menu Bar Assistant (`切换 / 重新绑定工作微信...` and instant sync notifications)
"""
from __future__ import annotations

import subprocess
from typing import Any, Callable

_CHOOSE_ACCOUNT_SCRIPT = """on run argv
  set promptText to item 1 of argv
  set defaultItem to item 2 of argv
  set choiceItems to items 3 thru -1 of argv
  activate
  set picked to choose from list choiceItems with title "半托头程CRM · 选择工作微信" with prompt promptText default items {defaultItem} OK button name "绑定此工作号" cancel button name "取消"
  if picked is false then
    return ""
  end if
  return item 1 of picked
end run
"""

_ASK_REBIND_MODE_SCRIPT = """on run argv
  set promptText to item 1 of argv
  activate
  try
    set res to display dialog promptText with title "半托头程CRM · 切换工作微信" buttons {"取消", "切换并清除旧号私聊", "直接切换（保留旧记录）"} default button "直接切换（保留旧记录）" cancel button "取消"
    return button returned of res
  on error number -128
    return "取消"
  end try
end run
"""

_ALERT_SCRIPT = """on run argv
  set titleText to item 1 of argv
  set msgText to item 2 of argv
  activate
  display dialog msgText with title titleText buttons {"好"} default button "好"
  return "ok"
end run
"""

_NOTIFY_SCRIPT = """on run argv
  set titleText to item 1 of argv
  set subText to item 2 of argv
  set msgText to item 3 of argv
  display notification msgText with title titleText subtitle subText
  return "ok"
end run
"""


def _clean_single_line(text: str) -> str:
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())


def format_candidate_choice_label(idx: int, cand: dict[str, Any], *, current_bound_wxid: str = "") -> str:
    wxid = _clean_single_line(str(cand.get("wxid") or ""))
    nick = _clean_single_line(str(cand.get("nickname") or "")) or wxid
    tags: list[str] = []
    if cand.get("is_live"):
        tags.append("当前登录")
    if current_bound_wxid and wxid == current_bound_wxid:
        tags.append("当前已绑")
    tag_part = f" [{' / '.join(tags)}]" if tags else ""
    previews = [_clean_single_line(str(p)) for p in (cand.get("session_previews") or []) if _clean_single_line(str(p))]
    prev_part = f" · 最近会话：{', '.join(previews[:3])}" if previews else ""
    return f"{idx}. {nick} ({wxid}){tag_part}{prev_part}"


def choose_account_via_macos_dialog(
    candidates: list[dict[str, Any]],
    *,
    current_bound_wxid: str = "",
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Pop a native macOS `choose from list` dialog.

    Returns `(candidate, status)` where `status` is one of:
    - `"selected"`: user picked an account
    - `"cancelled"`: user clicked Cancel
    - `"unavailable"`: `osascript` missing or no GUI WindowServer session (caller may fall back to TTY)
    """
    if not candidates:
        return None, "unavailable"

    labels: list[str] = []
    by_label: dict[str, dict[str, Any]] = {}
    default_idx = 0
    for idx, cand in enumerate(candidates, start=1):
        lbl = format_candidate_choice_label(idx, cand, current_bound_wxid=current_bound_wxid)
        labels.append(lbl)
        by_label[lbl] = cand
        if cand.get("is_live"):
            default_idx = idx - 1

    prompt = "请选择要接入半托头程CRM的【工作微信】（请核对昵称与最近会话预览，切勿选择私人微信）："
    cmd = ["osascript", "-e", _CHOOSE_ACCOUNT_SCRIPT, prompt, labels[default_idx], *labels]
    try:
        eff_runner = subprocess.run if runner is None else runner
        proc = eff_runner(cmd, capture_output=True, text=True, timeout=180, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, "unavailable"

    if proc.returncode != 0:
        return None, "unavailable"

    picked = (proc.stdout or "").strip()
    if not picked:
        return None, "cancelled"
    if picked in by_label:
        return by_label[picked], "selected"

    prefix = picked.split(".", 1)[0].strip()
    if prefix.isdigit():
        p_idx = int(prefix)
        if 1 <= p_idx <= len(candidates):
            return candidates[p_idx - 1], "selected"
    return None, "unavailable"


def ask_rebind_purge_mode_macos_dialog(
    old_label: str,
    new_label: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> str:
    """When switching from an existing bound WeChat account to a different one, ask whether to keep or purge old chats.

    Returns `"keep"`, `"purge"`, or `"cancel"`.
    """
    prompt = (
        f"即将从「{_clean_single_line(old_label)}」切换绑定为「{_clean_single_line(new_label)}」。\n\n"
        "• 正常更换工作微信号：选「直接切换（保留旧记录）」\n"
        "• 之前不小心误绑了私人微信：选「切换并清除旧号私聊」物理清空该旧号已上传的私聊数据"
    )
    cmd = ["osascript", "-e", _ASK_REBIND_MODE_SCRIPT, prompt]
    try:
        eff_runner = subprocess.run if runner is None else runner
        proc = eff_runner(cmd, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.SubprocessError):
        return "cancel"
    if proc.returncode != 0:
        return "cancel"
    ans = (proc.stdout or "").strip()
    if ans == "切换并清除旧号私聊":
        return "purge"
    if ans == "直接切换（保留旧记录）":
        return "keep"
    return "cancel"


def show_macos_alert(
    title: str,
    message: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> bool:
    cmd = ["osascript", "-e", _ALERT_SCRIPT, _clean_single_line(title), str(message or "").strip()]
    try:
        eff_runner = subprocess.run if runner is None else runner
        proc = eff_runner(cmd, capture_output=True, text=True, timeout=60, check=False)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def send_macos_notification(
    title: str,
    subtitle: str,
    message: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> bool:
    cmd = [
        "osascript",
        "-e",
        _NOTIFY_SCRIPT,
        _clean_single_line(title),
        _clean_single_line(subtitle),
        _clean_single_line(message),
    ]
    try:
        eff_runner = subprocess.run if runner is None else runner
        proc = eff_runner(cmd, capture_output=True, text=True, timeout=10, check=False)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
