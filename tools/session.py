import re
from pathlib import Path

import config
import executor
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

_TEMPO_RE = re.compile(rb"(?:tempo|bpm)\D{0,8}(\d{2,3}(?:\.\d+)?)", re.IGNORECASE)


def _newest_active_logicx() -> Path | None:
    active = config.lib_path("projects_active")
    if not active.exists():
        return None
    bundles = [p for p in active.iterdir() if p.name.endswith(".logicx")]
    if not bundles:
        return None
    return max(bundles, key=lambda p: p.stat().st_mtime)


def _tempo_from_logicx() -> tuple[float, str] | None:
    """Best-effort tempo read from the newest Active project bundle (Logic closed).

    Scans the project's binary data for a plausible BPM. Approximate — the
    transport-bar read (Logic open) is authoritative. Returns (bpm, bundle_name)
    or None.
    """
    bundle = _newest_active_logicx()
    if not bundle:
        return None
    data_file = bundle / "projectData"
    if not data_file.exists():
        candidates = list(bundle.rglob("projectData"))
        if not candidates:
            return None
        data_file = candidates[0]
    try:
        raw = data_file.read_bytes()
    except OSError:
        return None
    for m in _TEMPO_RE.finditer(raw):
        try:
            bpm = float(m.group(1))
        except ValueError:
            continue
        if 40.0 <= bpm <= 300.0:
            return bpm, bundle.name
    return None


_FIELD_SCRIPT = f"""
tell application "System Events"
    {executor.TELL_PROC}
        set AppleScript's text item delimiters to "\n"
        set allFields to every text field of front window
        set vals to {{}}
        repeat with f in allFields
            try
                set fieldVal to value of f
                if fieldVal is not missing value then
                    set end of vals to fieldVal
                end if
            end try
        end repeat
        set joined to vals as string
        set AppleScript's text item delimiters to ""
        return joined
    end tell
end tell
"""

_POS_RE = re.compile(r"^\d+\s+\d+\s+\d+\s+\d+$")


_FIND_TRANSPORT_DISPLAY = """
        set td to missing value
        try
            set tb to first UI element of window 1 whose role is "AXToolbar"
            repeat with g in groups of tb
                try
                    set td to (first group of g whose description is "Transport Display")
                    exit repeat
                end try
            end repeat
        end try
"""


def _transport_read_script(kind: str, selector: str) -> str:
    """Build an AppleScript that reads one Transport Display element's value.

    Pure, so it can be unit-tested. Logic 12's Control Bar is an AXToolbar;
    tempo (slider "Tempo") and key (pop up button "Key Signature") sit in its
    "Transport Display" group, found the same way `_set_tempo_script` finds it.
    Background AX only. Returns the value as a string, or "" if it is absent.
    """
    return f"""
tell application "System Events"
    {executor.TELL_PROC}
{_FIND_TRANSPORT_DISPLAY}
        if td is missing value then return ""
        try
            return (value of (first {kind} of td {selector})) as string
        on error
            return ""
        end try
    end tell
end tell
"""


_TEMPO_SCRIPT = _transport_read_script("slider", 'whose description is "Tempo"')
_KEY_SCRIPT = _transport_read_script(
    "pop up button", 'whose description is "Key Signature"'
)


def _set_tempo_script(bpm: int) -> str:
    """Build an AppleScript that steps the transport Tempo slider to `bpm`.

    Pure, so it can be unit-tested. Logic 12's Control Bar is an AXToolbar and
    tempo is a slider inside its "Transport Display" group. The slider ignores
    the value written to it: every AXValue write moves tempo exactly 1 BPM
    toward the written value, and AXIncrement/AXDecrement move it 10. So the
    script steps by tens, then by ones, re-reading after each step. All of it
    is background AX, so Logic is never activated (spike 2026-12-10). Returns
    the final value as a string, or "" if the slider is not found. The step
    cap stops a slider that has stopped responding from looping forever.
    """
    return f"""
tell application "System Events"
    {executor.TELL_PROC}
{_FIND_TRANSPORT_DISPLAY}
        if td is missing value then return ""
        set s to missing value
        try
            set s to (first slider of td whose description is "Tempo")
        end try
        if s is missing value then return ""
        set target to {bpm}
        set stepsLeft to 120
        set cur to (value of s) as integer
        repeat while (target - cur) >= 10 and stepsLeft > 0
            perform action "AXIncrement" of s
            set cur to (value of s) as integer
            set stepsLeft to stepsLeft - 1
        end repeat
        repeat while (cur - target) >= 10 and stepsLeft > 0
            perform action "AXDecrement" of s
            set cur to (value of s) as integer
            set stepsLeft to stepsLeft - 1
        end repeat
        repeat while cur is not target and stepsLeft > 0
            if target > cur then
                set value of s to (cur + 1)
            else
                set value of s to (cur - 1)
            end if
            set cur to (value of s) as integer
            set stepsLeft to stepsLeft - 1
        end repeat
        return (value of s) as string
    end tell
end tell
"""


def _get_fields() -> list[str]:
    try:
        raw = executor.run_applescript(_FIELD_SCRIPT)
    except executor.NoProjectWindowError:
        return []
    return [v for v in raw.split("\n") if v.strip()]


def _bpm_in_range(text: str) -> float | None:
    try:
        bpm = float(text)
    except ValueError:
        return None
    return bpm if 20.0 <= bpm <= 400.0 else None


def register_session_tools(mcp: FastMCP) -> None:

    @mcp.tool()
    def logic_get_tempo() -> dict:
        """Return the current project BPM from Logic Pro's transport bar.

        Reads the Tempo slider in the toolbar's Transport Display (no full-tree walk).
        Falls back to reading the newest Active .logicx project file if Logic
        isn't running or the transport control can't be located. Returns
        {bpm, source, approximate} where source is 'transport' or the bundle name.
        """
        if executor.logic_is_running():
            try:
                raw = executor.run_applescript(_TEMPO_SCRIPT)
            except executor.NoProjectWindowError:
                raw = ""
            bpm = _bpm_in_range(raw.strip())
            if bpm is not None:
                return {"bpm": bpm, "source": "transport", "approximate": False}
        fallback = _tempo_from_logicx()
        if fallback:
            bpm, bundle_name = fallback
            return {"bpm": bpm, "source": bundle_name, "approximate": True}
        if not executor.logic_is_running():
            raise ToolError(
                "Logic Pro is not running and no readable .logicx tempo found"
            )
        raise ToolError("Tempo field not found in transport bar")

    @mcp.tool()
    def logic_set_tempo(bpm: int) -> dict:
        """Set the project tempo in Logic Pro's transport bar, without bringing Logic to the front.

        Whole BPM only (20-400): the transport slider moves in 1-BPM steps.
        Returns {bpm, committed, source}; committed is True when the value read
        back after the set equals the requested bpm.
        """
        if not 20 <= bpm <= 400:
            raise ToolError("bpm must be a whole number from 20 to 400")
        if not executor.logic_is_running():
            raise ToolError("Logic Pro is not running")
        try:
            raw = executor.run_applescript(_set_tempo_script(bpm), timeout=60)
        except executor.NoProjectWindowError:
            raise ToolError("No project open")
        got = _bpm_in_range(raw.strip())
        if got is None:
            raise ToolError("Tempo slider not found in transport bar")
        return {"bpm": got, "committed": got == bpm, "source": "transport"}

    @mcp.tool()
    def logic_get_key() -> dict:
        """Return the key signature shown in Logic Pro's transport bar, as Logic words it (e.g. 'C Major').

        Returns {key, source}.
        """
        if not executor.logic_is_running():
            raise ToolError("Logic Pro is not running")
        try:
            val = executor.run_applescript(_KEY_SCRIPT).strip()
        except executor.NoProjectWindowError:
            raise ToolError("No project open")
        if val:
            return {"key": val, "source": "transport"}
        raise ToolError("Key signature control not found in transport bar")

    @mcp.tool()
    def logic_get_bar_position() -> dict:
        """Return the current playhead position from Logic Pro.

        Returns {position, bar, beat, division, tick, source} where position is
        the raw 'bar beat division tick' string.
        """
        if not executor.logic_is_running():
            raise ToolError("Logic Pro is not running")
        fields = _get_fields()
        if not fields:
            raise ToolError("No project open or transport bar not readable")
        for val in fields:
            stripped = val.strip()
            if _POS_RE.match(stripped):
                bar, beat, division, tick = (int(x) for x in stripped.split())
                return {
                    "position": stripped,
                    "bar": bar,
                    "beat": beat,
                    "division": division,
                    "tick": tick,
                    "source": "transport",
                }
        raise ToolError("Bar position field not found in transport bar")
