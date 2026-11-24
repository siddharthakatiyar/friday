"""Keep the Mac awake with the lid closed while the bot runs.

`caffeinate -i` (run.sh) only stops IDLE sleep; closing the lid still sleeps the Mac. `pmset -a disablesleep 1` stops
that too, but needs root, so the owner installs a sudoers rule allowing exactly these two commands, nothing else:

    owner ALL=(root) NOPASSWD: /usr/bin/pmset -a disablesleep 1, /usr/bin/pmset -a disablesleep 0

Only on AC power: on battery the guard always lets the Mac sleep when the lid closes. A closed laptop on battery is
usually in a bag, where it cooks and has no network to work with anyway. Turned back off when the bot stops.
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


def want_awake(on_ac: bool, pct: int | None) -> bool:
    """Keep the lid-closed Mac awake only on AC (or a desktop with no battery)."""
    return on_ac or pct is None
