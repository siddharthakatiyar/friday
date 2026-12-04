"""Keep the Mac awake with the lid closed while the bot runs.

`caffeinate -i` (run.sh) only stops IDLE sleep; closing the lid still sleeps the Mac. `pmset -a disablesleep 1` stops
that too, but needs root, so the owner installs a sudoers rule allowing exactly these two commands, nothing else:

    <your macOS user> ALL=(root) NOPASSWD: /usr/bin/pmset -a disablesleep 1, /usr/bin/pmset -a disablesleep 0

On AC it always keeps it awake. On battery it keeps it awake only while that is useful and safe: the bot is online
(Telegram answered recently), the battery is above LID_AWAKE_MIN_BATTERY, and macOS reports no thermal pressure. A laptop
in a bag with no network is hot and can do nothing, so it is let sleep. Turned back off when the bot stops.
"""
from __future__ import annotations

import asyncio
import logging
import re

log = logging.getLogger("workbot")
PMSET = "/usr/bin/pmset"


async def _run(*args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
    return proc.returncode or 0, out.decode(errors="replace")


def parse_batt(text: str) -> tuple[bool, int | None]:
    """`pmset -g batt` -> (on AC power, battery %); desktops/no battery -> (True, None)."""
    on_ac = "AC Power" in text
    m = re.search(r"(\d+)%", text)
    return on_ac, (int(m.group(1)) if m else None)


async def battery() -> tuple[bool, int | None]:
    _, out = await _run(PMSET, "-g", "batt")
    return parse_batt(out)


async def lid_sleep_disabled() -> bool | None:
    _, out = await _run(PMSET, "-g")
    m = re.search(r"SleepDisabled\s+(\d)", out)
    return (m.group(1) == "1") if m else None


async def set_lid_awake(on: bool) -> bool:
    """True if pmset accepted it. `sudo -n` never prompts: without the sudoers rule it just fails."""
    code, _ = await _run("sudo", "-n", PMSET, "-a", "disablesleep", "1" if on else "0")
    return code == 0


def parse_therm(text: str) -> bool:
    """`pmset -g therm` -> True when macOS reports thermal or performance pressure (a recorded warning level, or the
    CPU speed/scheduler limited below 100%)."""
    for line in text.splitlines():
        low = line.lower()
        if ("warning level" in low and "no " not in low and "has been recorded" not in low):
            return True
        m = re.search(r"cpu_(?:speed|scheduler)_limit\s*=\s*(\d+)", low)
        if m and int(m.group(1)) < 100:
            return True
    return False


async def hot() -> bool:
    _, out = await _run(PMSET, "-g", "therm")
    return parse_therm(out)


def awake_reason(on_ac: bool, pct: int | None, min_battery: int, online: bool, is_hot: bool) -> str:
    """'' = keep the lid-closed Mac awake; otherwise why it may sleep."""
    if on_ac or pct is None:
        return ""
    if pct <= min_battery:
        return f"battery is at {pct}%"
    if not online:
        return "there's no internet"
    if is_hot:
        return "it's running hot"
    return ""


def want_awake(on_ac: bool, pct: int | None, min_battery: int = 25, online: bool = True, is_hot: bool = False) -> bool:
    return not awake_reason(on_ac, pct, min_battery, online, is_hot)
