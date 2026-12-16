"""
Citron/Config.py
Everything that understands Citron's qt-config.ini input format.

Citron is a yuzu fork and keeps yuzu's Qt INI layout. Inside [Controls], each
player owns a flat set of keys:

    player_0_connected=true
    player_0_type=0                                   (0 = Pro Controller)
    player_0_button_a="engine:sdl,port:0,guid:0300...,button:1"
    player_0_button_a\\default=false
    player_0_lstick="engine:sdl,port:0,guid:0300...,axis_x:0,axis_y:1,deadzone:0.15"
    ...

Input profiles (<config dir>/input/<name>.ini) hold the same keys without the
"player_N_" prefix.

A binding identifies its pad by two parameters:
    guid  SDL joystick GUID, 32 hex chars, with the name-CRC bytes zeroed
    port  index among the connected pads that share that GUID

So a "profile" here is just {suffix: raw value}. At launch the guid/port of
every SDL binding is rewritten to point at the pad assigned to that player,
which keeps the user's own button layout, deadzones and motion settings.

The file is edited line by line rather than through configparser: Qt's
"key\\default" companions, quoting and key order all survive untouched, and
nothing outside the player keys is ever rewritten.
"""

import glob
import json
import os
import re

from Core.Log import log, fatal

SECTION = "Controls"
MAX_PLAYERS = 8                  # player_0 .. player_7 (8 = handheld, untouched)
PRO_CONTROLLER = "0"             # Settings::ControllerType::ProController
DEFAULT_PROFILE = "RL Default"

# Per-player keys that write_input() owns; never copied from a profile
INJECTED_SUFFIXES = ("connected", "type", "profile_name")

# ----------------------------------------------------------------------------
# Single Joy-Con profiles, derived from "RL Default"
#
# Vertical: the pad's own left or right half. SL/SR, which a half does not have,
# take the shoulder buttons of the other half.
#
# Horizontal: the game gets a single Joy-Con raw and turns it itself, and it asks
# for buttons by their position on the turned Joy-Con. So the pad's D-pad (L) or
# A/B/X/Y (R) press the Joy-Con button that ends up in the same position, and the
# left stick is written in the Joy-Con's vertical frame:
#
#   on the pad   right  bottom  top    left
#   Joy-Con L    Down   Left    Right  Up
#   Joy-Con R    X      A       Y      B
#
# SL/SR take the pad's L/R, the Joy-Con's own shoulder buttons the triggers.
#
# "buttons" is {Joy-Con key: template key whose binding it takes}.
# ----------------------------------------------------------------------------
TYPE_KEY = "type"                # carried only by single Joy-Con profiles
# Last "RL Default" taken from a Pro Controller player, for launches after
# which every player was a Joy-Con
TEMPLATE_CACHE_FILE = "CitronLauncher-template.json"
JOYCON_PROFILES = {
    "Joy-Con L Vert.": {
        "type": "2",             # Settings::ControllerType::LeftJoycon
        "buttons": {"button_slleft": "button_r", "button_srleft": "button_zr"},
    },
    "Joy-Con R Vert.": {
        "type": "3",             # Settings::ControllerType::RightJoycon
        "buttons": {"button_slright": "button_l", "button_srright": "button_zl"},
    },
    "Joy-Con L Horiz.": {
        "type": "2",             # Settings::ControllerType::LeftJoycon
        "stick": "lstick",
        "turn": "ccw",           # Joy-Con (L) is held rotated counter-clockwise
        "buttons": {
            "button_ddown": "button_dright",
            "button_dleft": "button_ddown",
            "button_dright": "button_dup",
            "button_dup": "button_dleft",
            "button_slleft": "button_l",
            "button_srleft": "button_r",
            "button_l": "button_zl",
            "button_zl": "button_zr",
        },
    },
    "Joy-Con R Horiz.": {
        "type": "3",             # Settings::ControllerType::RightJoycon
        "stick": "rstick",
        "turn": "cw",            # Joy-Con (R) is held rotated clockwise
        "buttons": {
            "button_x": "button_a",      # straight layout: A right, B bottom,
            "button_a": "button_b",      # X top, Y left
            "button_y": "button_x",
            "button_b": "button_y",
            "button_slright": "button_l",
            "button_srright": "button_r",
            "button_r": "button_zl",
            "button_rstick": "button_lstick",
        },
    },
}
JOYCON_TYPES = ("2", "3")

# Vibration: global switch plus per-player switch and strength (percent)
VIBRATION_KEY = "vibration_enabled"
VIBRATION_STRENGTH = "vibration_strength"
FULL_STRENGTH = "100"
MOTION_KEY = "motion_enabled"    # global switch, off = no motion for any player

_GUID_RE = re.compile(r"(?<![A-Za-z0-9_])guid:[0-9A-Fa-f]+")
_PORT_RE = re.compile(r"(?<![A-Za-z0-9_])port:\d+")


# ============================================================================
# QT INI - minimal line-preserving reader/writer
# ============================================================================
def _read_lines(path):
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        return f.read().splitlines()


def _section_bounds(lines, section):
    """Return (start, end) line indices of a section's body, or None."""
    header = f"[{section}]"
    start = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if start is None:
            if stripped == header:
                start = i + 1
        elif stripped.startswith("[") and stripped.endswith("]"):
            return start, i
    return (start, len(lines)) if start is not None else None


def _section_items(lines, section):
    """{key: raw value} for one section. Values keep their Qt quoting."""
    bounds = _section_bounds(lines, section)
    if not bounds:
        return {}
    items = {}
    for line in lines[bounds[0]:bounds[1]]:
        if "=" in line and not line.lstrip().startswith((";", "#")):
            key, value = line.split("=", 1)
            items[key.strip()] = value
    return items


def _profile_from_items(items, prefix=""):
    """Strip `prefix` and drop Qt's \\default companions and injected keys."""
    profile = {}
    for key, value in items.items():
        if not key.startswith(prefix) or "\\" in key:
            continue
        suffix = key[len(prefix):]
        if suffix and suffix not in INJECTED_SUFFIXES:
            profile[suffix] = value
    return profile


def _is_sdl_profile(profile):
    return any("engine:sdl" in v for v in profile.values())


def _is_joycon_mapping(profile):
    """
    True for bindings written by a built-in horizontal profile, whatever the slot's
    type says: the emulator can turn that player into a Pro Controller and save it
    so.
    """
    def same(buttons):
        pairs = [(t, s) for t, s in buttons.items() if s not in buttons]
        return all("engine:sdl" in profile.get(s, "") and profile.get(t) == profile[s]
                   for t, s in pairs)
    return any(same(spec["buttons"]) for spec in JOYCON_PROFILES.values() if "turn" in spec)


def read_controls(config_file):
    """{key: raw value} of [Controls], or {} if the file is missing/unreadable."""
    try:
        return _section_items(_read_lines(config_file), SECTION)
    except Exception:
        return {}


# ============================================================================
# TEMPLATE + PROFILES
# ============================================================================
def load_template(config_file):
    """
    The user's own SDL mapping, taken from the first connected player that is
    bound to an SDL pad. Returns {} when there is none (fresh install, or only
    keyboard bindings).
    """
    if not os.path.exists(config_file):
        return {}

    try:
        items = _section_items(_read_lines(config_file), SECTION)
    except Exception as e:
        log("EXCEPTION", "Config read exception", e)
        fatal(
            "Configuration Error",
            "Could not read the Citron config file.\n\n"
            "Please open Citron manually once to generate valid configuration files.\n"
            "Then try launching this tool again."
        )

    for i in range(MAX_PLAYERS):
        prefix = f"player_{i}_"
        if items.get(prefix + "connected", "").strip().lower() != "true":
            continue
        # A Joy-Con player holds a rotated Joy-Con profile, not the user's layout
        if items.get(prefix + TYPE_KEY, PRO_CONTROLLER).strip().strip('"') != PRO_CONTROLLER:
            continue
        profile = _profile_from_items(items, prefix)
        if _is_joycon_mapping(profile):
            log("INFO", "Joy-Con bindings on a Pro Controller, not used as default", f"player_{i}")
            continue
        if _is_sdl_profile(profile):
            log("INFO", "Default mapping taken from", f"player_{i}")
            _save_template(config_file, profile)
            return profile

    # Every pad played as a Joy-Con last time: reuse the last Pro mapping seen
    template = _cached_template(config_file)
    if template:
        log("INFO", "Default mapping taken from", TEMPLATE_CACHE_FILE)
    return template


def _template_cache_path(config_file):
    return os.path.join(os.path.dirname(config_file), TEMPLATE_CACHE_FILE)


def _save_template(config_file, profile):
    try:
        with open(_template_cache_path(config_file), "w", encoding="utf-8") as f:
            json.dump(profile, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log("WARNING", "Could not save the default mapping", e)


def _cached_template(config_file):
    try:
        with open(_template_cache_path(config_file), "r", encoding="utf-8") as f:
            profile = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log("WARNING", "Ignoring unreadable default mapping cache", e)
        return {}
    if not isinstance(profile, dict):
        return {}
    profile = {str(k): str(v) for k, v in profile.items()}
    return profile if _is_sdl_profile(profile) and not _is_joycon_mapping(profile) else {}


def load_profiles(config_file, template):
    """
    {"display name": {suffix: raw value}}, insertion-ordered.

    "RL Default" (the template) comes first, then the Joy-Con profiles, then every
    <config dir>/input/*.ini. A profile literally named "RL Default" replaces
    the built-in one. Keyboard-only profiles are skipped: the launcher assigns
    gamepads, and rebinding a keyboard profile to a pad would do nothing.
    """
    profiles = {}
    if template:
        profiles[DEFAULT_PROFILE] = template

    profiles_dir = os.path.join(os.path.dirname(config_file), "input")
    for filepath in sorted(glob.glob(os.path.join(profiles_dir, "*.ini"))):
        name = os.path.splitext(os.path.basename(filepath))[0]
        try:
            items = _section_items(_read_lines(filepath), SECTION)
            profile = _profile_from_items(items)
        except Exception as e:
            log("WARNING", "Skipping unreadable profile", filepath)
            log("EXCEPTION", "Profile load exception", e)
            continue
        if not _is_sdl_profile(profile):
            log("INFO", "Skipping non-gamepad profile", name)
            continue
        controller_type = items.get(TYPE_KEY, "").strip().strip('"')
        if controller_type in JOYCON_TYPES:
            profile[TYPE_KEY] = controller_type
        profiles[name] = profile

    # "RL Default" (even an on-disk one) first, then the Joy-Con profiles, unless
    # one on disk already uses that name. Empty = built at launch by _resolve(),
    # once the pad it is for is known
    default = profiles.pop(DEFAULT_PROFILE, {})
    joycons = {name: {} for name in JOYCON_PROFILES if name not in profiles}
    profiles = {DEFAULT_PROFILE: default, **joycons, **profiles}

    if not os.path.exists(config_file):
        fatal(
            "First Run Required",
            "No Citron configuration was found.\n\n"
            "Open Citron once, close it, and try launching this tool again.",
            "Config not found", config_file
        )

    log("INFO", "Profiles loaded", str(len(profiles)))
    return profiles


# ----------------------------------------------------------------------------
# Built-in "RL Default" per SDL driver, used when the user's own mapping was
# made on the other kind of pad (or there is none): the same button has another
# number on each. GUID byte 14 names the driver: 'h' HIDAPI (Switch Pro and
# clones in Switch mode, PlayStation), 'x' XInput (Xbox). Numbers come from
# SDL's src/joystick/hidapi/ and windows/SDL_xinputjoystick.c. guid and port
# are placeholders, see _retarget().
# ----------------------------------------------------------------------------
HIDAPI, XINPUT = "68", "78"


def _layout(driver, sdl3):
    """{suffix: raw value} of a Pro Controller on a pad using this SDL driver."""
    def bind(params):
        return f'"engine:sdl,port:0,guid:0,{params}"'

    hidapi = driver == HIDAPI
    minus, home, plus, lclick, rclick, l, r = (
        (4, 5, 6, 7, 8, 9, 10) if hidapi else (6, 10, 7, 8, 9, 4, 5))
    zl, zr, right_x, right_y = (4, 5, 2, 3) if hidapi else (2, 5, 3, 4)

    layout = {f"button_{name}": bind(f"button:{n}") for name, n in {
        "a": 1, "b": 0, "x": 3, "y": 2, "minus": minus, "plus": plus, "home": home,
        "lstick": lclick, "rstick": rclick, "l": l, "r": r,
        "slleft": l, "srleft": r, "slright": l, "srright": r}.items()}
    for name, axis in (("zl", zl), ("zr", zr)):
        layout[f"button_{name}"] = bind(f"axis:{axis},threshold:0.500000,invert:+")
    for n, way in enumerate(("up", "down", "left", "right"), start=11):
        # Only SDL2's HIDAPI drivers report the D-pad as buttons
        layout[f"button_d{way}"] = bind(
            f"button:{n}" if hidapi and not sdl3 else f"hat:0,direction:{way}")
    for name, x, y in (("lstick", 0, 1), ("rstick", right_x, right_y)):
        layout[name] = bind(f"axis_x:{x},axis_y:{y},invert_x:+,invert_y:+,deadzone:0.150000")
    if hidapi:
        layout["button_screenshot"] = bind(f"button:{11 if sdl3 else 15}")
        layout["motionleft"] = layout["motionright"] = bind("motion:0")
    return layout


def _default_for(template, guid, sdl3):
    """The user's mapping if it fits this pad's driver, else the built-in one."""
    driver = guid[28:30]
    mapped = {g[28:30] for v in template.values() for g in _GUID_VALUE_RE.findall(v)}
    if template and (driver not in (HIDAPI, XINPUT) or driver in mapped):
        return template
    log("INFO", "Using the built-in mapping for driver", driver)
    return _layout(driver, sdl3)


def _is_switch_pro(guid):
    """Nintendo 057e:2009, also what third-party pads in Switch mode report."""
    return guid[8:12] == "7e05" and guid[16:20] == "0920"


def _with_face(profile, swapped):
    """
    `profile` with the stock A/B/X/Y layout set to straight or swapped (A<->B,
    X<->Y). It sets rather than toggles, because the next launch reads back what
    this one wrote. A custom layout is kept.
    """
    straight, crossed = ["1", "0", "3", "2"], ["0", "1", "2", "3"]
    keys = ("button_a", "button_b", "button_x", "button_y")
    found = [re.search(r"(?<![a-z_])button:(\d+)", profile.get(k, "")) for k in keys]
    if [m and m.group(1) for m in found] != (straight if swapped else crossed):
        return profile
    a, b, x, y = (profile[k] for k in keys)
    return {**profile, "button_a": b, "button_b": a, "button_x": y, "button_y": x}


def _resolve(name, profiles, guid, sdl3):
    """The bindings of a selected profile for the pad with this GUID."""
    if profiles[name] and name != DEFAULT_PROFILE:
        return profiles[name]            # saved by the user in the emulator
    default = _default_for(profiles[DEFAULT_PROFILE], guid, sdl3)
    # Switch Pro pads play with A/B and X/Y swapped; any other pad must not
    # inherit that from a mapping made on one
    pro = _is_switch_pro(guid)
    if pro or any(_is_switch_pro(g.lower()) for v in default.values() for g in _GUID_VALUE_RE.findall(v)):
        default = _with_face(default, swapped=pro)
    if name == DEFAULT_PROFILE:
        return default
    spec = JOYCON_PROFILES[name]
    if "button_a" in spec["buttons"]:    # placed by position, which the swap would break
        default = _with_face(default, swapped=False)
    return _joycon_profile(default, spec)


def _joycon_profile(template, spec):
    """A copy of `template` that plays as a single Joy-Con."""
    profile = dict(template)
    profile[TYPE_KEY] = spec["type"]
    for target, source in spec["buttons"].items():
        if source in template:
            profile[target] = template[source]
    if "turn" in spec and "lstick" in template:
        profile[spec["stick"]] = _turn_stick(template["lstick"], spec["turn"])
    return profile


def _turn_stick(value, turn):
    """
    Rotate an SDL stick binding a quarter turn ("cw" or "ccw") by swapping its
    axes and fixing their signs. Citron reads x = sx * raw(axis_x) and, for
    SDL, y = sy * -raw(axis_y), where s = -1 when invert_x/invert_y is "-"
    (input_common/input_poller.cpp). Offsets follow their physical axis.
    """
    raw = value.strip()
    quoted = len(raw) >= 2 and raw[0] == raw[-1] == '"'
    body = raw[1:-1] if quoted else raw
    if "engine:sdl" not in body:
        return value

    params = dict(p.split(":", 1) if ":" in p else (p, "") for p in body.split(",") if p)
    axis_x, axis_y = params.get("axis_x", "0"), params.get("axis_y", "1")
    sign_x = -1 if params.get("invert_x", "+") == "-" else 1
    sign_y = -1 if params.get("invert_y", "+") != "+" else 1

    # user frame (ux, uy) -> Joy-Con frame: ccw (x, y) = (uy, -ux), cw (x, y) = (-uy, ux)
    # ux = sign_x * raw(axis_x), uy = sign_y * -raw(axis_y)
    if turn == "ccw":
        new_sign_x, new_sign_y = -sign_y, sign_x
    else:
        new_sign_x, new_sign_y = sign_y, -sign_x

    params["axis_x"], params["axis_y"] = axis_y, axis_x
    params["invert_x"] = "-" if new_sign_x < 0 else "+"
    params["invert_y"] = "-" if new_sign_y < 0 else "+"
    if "offset_x" in params or "offset_y" in params:
        params["offset_x"], params["offset_y"] = (params.get("offset_y", "0"),
                                                  params.get("offset_x", "0"))

    body = ",".join(f"{k}:{v}" if v != "" else k for k, v in params.items())
    return f'"{body}"' if quoted else body


# ============================================================================
# GUID
# ============================================================================
def guid_fix(raw_hex):
    """
    SDL GUID -> the form Citron stores. Citron (like yuzu) zeroes bytes 2-3, the
    controller-name CRC SDL embeds, so the same model matches regardless of
    the name the driver reports.
    """
    raw_hex = raw_hex.lower()
    if len(raw_hex) < 32:
        return raw_hex
    return raw_hex[:4] + "0000" + raw_hex[8:]


# ----------------------------------------------------------------------------
# Learning the GUIDs Citron itself sees
#
# Bytes 12-13 of an SDL GUID hold the product version, and on Windows Citron's
# SDL and the launcher's SDL do not always read the same one for the same pad
# (e.g. Citron 0x0100, launcher 0x0000). Citron matches GUIDs exactly, so a pad is
# only found when the launcher writes Citron's version. That version cannot be
# computed here, but it can be learned: any GUID in qt-config.ini or input/*.ini
# that equals the launcher's except for those bytes was written by Citron.
# Byte 15 is the other moving part: on HIDAPI Nintendo pads SDL stores there the
# type the pad answers (3 = Pro), or 0 when it does not answer in time, so one
# slow reply changes the GUID. A known non-zero type always wins over 0.
# Learned GUIDs are cached, because the player slot holding one is overwritten
# as soon as another pad is assigned to it.
# ----------------------------------------------------------------------------
_GUID_VALUE_RE = re.compile(r"(?<![A-Za-z0-9_])guid:([0-9A-Fa-f]{32})")
GUID_CACHE_FILE = "CitronLauncher-guids.json"


def _signature(guid):
    """GUID without the product version (bytes 12-13) and, on HIDAPI, the type (15)."""
    return guid[:24] + "0000" + (guid[28:30] + "00" if guid[28:30] == HIDAPI else guid[28:])


def _cache_path(config_file):
    return os.path.join(os.path.dirname(config_file), GUID_CACHE_FILE)


def _known_guids(config_file, existing, profiles):
    """
    {signature: [guid, ...]} - cached GUIDs first, then every SDL GUID found in
    [Controls] and in the loaded profiles.
    """
    known = {}
    try:
        with open(_cache_path(config_file), "r", encoding="utf-8") as f:
            for guid in json.load(f).values():
                known.setdefault(_signature(guid), []).append(guid.lower())
    except FileNotFoundError:
        pass
    except Exception as e:
        log("WARNING", "Ignoring unreadable GUID cache", e)

    values = list(existing.values())
    for profile in profiles.values():
        values.extend(profile.values())
    for value in values:
        for guid in _GUID_VALUE_RE.findall(value):
            guid = guid.lower()
            sig = _signature(guid)
            if guid not in known.setdefault(sig, []):
                known[sig].append(guid)

    return known


def _citron_guid(guid, known, config_file):
    """
    The GUID Citron uses for this pad: a known one that differs from the
    launcher's only in the bytes _signature() blanks, else the launcher's own.
    """
    candidates = [g for g in known.get(_signature(guid), [])
                  if g != guid and (g[30:] != "00" or guid[30:] == "00")]
    candidates.sort(key=lambda g: g[30:] == "00")   # an answered type first
    if not candidates:
        return guid

    learned = candidates[0]
    log("INFO", "Using Citron's GUID", f"{guid} -> {learned}")
    _remember(config_file, learned)
    return learned


def _remember(config_file, guid):
    path = _cache_path(config_file)
    try:
        with open(path, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    if cache.get(_signature(guid)) == guid:
        return
    cache[_signature(guid)] = guid
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2)
    except Exception as e:
        log("WARNING", "Could not save GUID cache", e)


def _retarget(value, guid, port):
    """Point every SDL binding in a raw value at the given pad."""
    if "engine:sdl" not in value:
        return value
    value = _GUID_RE.sub(f"guid:{guid}", value)
    return _PORT_RE.sub(f"port:{port}", value)


# ============================================================================
# WRITING THE LAUNCH CONFIG
# ============================================================================
def write_input(config_file, assignments, hardware, profiles, sdl3):
    """
    Rewrite players 0-7 in [Controls] for this launch. Every other line of
    qt-config.ini is left exactly as it was.
    """
    if not os.path.exists(config_file):
        log("WARNING", "Config not found, nothing written", config_file)
        return

    try:
        lines = _read_lines(config_file)
    except Exception as e:
        log("EXCEPTION", "Config read failed, Citron will use the old config", e)
        return
    existing = _section_items(lines, SECTION)

    known = _known_guids(config_file, existing, profiles)

    # Citron's "port" counts pads sharing a GUID, in enumeration order, across
    # every connected pad - not just the assigned ones
    enumerated = {}
    counters = {}
    for hw in hardware:
        guid = _citron_guid(guid_fix(hw["guid"]), known, config_file)
        enumerated[hw["path"]] = (guid, counters.get(guid, 0), hw["name"])
        counters[guid] = counters.get(guid, 0) + 1

    updates = {}  # key -> raw value (ordered)
    player = 0
    for assignment in assignments:
        matched = enumerated.get(assignment["path"])
        if not matched:
            continue
        guid, port, name = matched
        prefix = f"player_{player}_"
        profile = _resolve(assignment["profile_key"], profiles, guid, sdl3)
        controller_type = profile.get(TYPE_KEY, PRO_CONTROLLER)
        log("INFO", f"Saving -> Player {player+1} | {name} | Profile: {assignment['profile_key']} | type {controller_type} | port {port} | guid {guid}")

        updates[prefix + "connected"] = "true"
        updates[prefix + "type"] = controller_type
        # Bindings the profile does not define must not keep pointing at
        # whichever pad this player slot had last time
        for suffix, value in _profile_from_items(existing, prefix).items():
            if "engine:sdl" in value:
                updates[prefix + suffix] = _retarget(value, guid, port)
            elif suffix.startswith("button_"):
                # a leftover key would make it a two-device player ("Any")
                updates[prefix + suffix] = "[empty]"
        for suffix, value in profile.items():
            if suffix != TYPE_KEY:
                updates[prefix + suffix] = _retarget(value, guid, port)
        # Motion too: pads on SDL's HIDAPI driver have the gyroscope, so a profile
        # without a motion source gets the pad's own (a DSU source is kept)
        if guid[28:30] == HIDAPI:
            for suffix in ("motionleft", "motionright"):
                if "motion:" not in profile.get(suffix, ""):
                    updates[prefix + suffix] = f'"engine:sdl,motion:0,port:{port},guid:{guid}"'
        # Vibration on for every assigned pad (a strength of 0 is no vibration)
        updates[prefix + VIBRATION_KEY] = "true"
        strength = updates.get(prefix + VIBRATION_STRENGTH,
                               existing.get(prefix + VIBRATION_STRENGTH, "")).strip()
        if not strength.isdigit() or int(strength) <= 0:
            updates[prefix + VIBRATION_STRENGTH] = FULL_STRENGTH
        player += 1

    if player:
        updates[VIBRATION_KEY] = "true"
        updates[MOTION_KEY] = "true"

    for i in range(player, MAX_PLAYERS):
        updates[f"player_{i}_connected"] = "false"

    # Qt marks values equal to the built-in default with key\default=true and
    # then ignores the stored value - force every written key to be honoured
    for key in list(updates):
        updates[key + "\\default"] = "false"

    _apply(lines, SECTION, updates)

    try:
        with open(config_file, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        log("EXCEPTION", "Config write failed, Citron will use the old config", e)


def _apply(lines, section, updates):
    """Replace keys in place; append missing ones at the end of the section."""
    bounds = _section_bounds(lines, section)
    if not bounds:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        bounds = (len(lines), len(lines))

    start, end = bounds
    index = {}
    for i in range(start, end):
        if "=" in lines[i]:
            index[lines[i].split("=", 1)[0].strip()] = i

    pending = []
    for key, value in updates.items():
        if key in index:
            lines[index[key]] = f"{key}={value}"
        else:
            pending.append(f"{key}={value}")

    # insert before trailing blank lines so the section stays visually grouped
    insert_at = end
    while insert_at > start and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines[insert_at:insert_at] = pending
