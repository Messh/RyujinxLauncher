"""
Ryujinx/Config.py
Everything that understands Ryujinx's Config.json format.

Three jobs:
    1. load_template()  - reuse the user's own ProController mapping as the
                          default profile, so their button layout survives.
    2. load_profiles()  - discover profiles/controller/*.json.
    3. write_input()    - rewrite Config.json's "input_config" for a launch.

Core never looks inside any of this; profile payloads are opaque to it.
"""

import copy
import glob
import json
import os

from Core.Log import log, fatal

# ============================================================================
# DEFAULT CONTROLLER MAPPING TEMPLATE
# ============================================================================
# Fallback template if no existing config found (matches Nintendo Pro Controller layout)
FALLBACK_TEMPLATE = {
    "version": 1,
    "backend": "",
    "id": "",
    "name": "",
    "controller_type": "ProController",
    "player_index": "",
    "deadzone_left": 0.1,
    "deadzone_right": 0.1,
    "range_left": 1,
    "range_right": 1,
    "trigger_threshold": 0.5,
    "left_joycon_stick": {
        "joystick": "Left",
        "invert_stick_x": False,
        "invert_stick_y": False,
        "rotate90_cw": False,
        "stick_button": "LeftStick"
    },
    "right_joycon_stick": {
        "joystick": "Right",
        "invert_stick_x": False,
        "invert_stick_y": False,
        "rotate90_cw": False,
        "stick_button": "RightStick"
    },
    "motion": {
        "motion_backend": "GamepadDriver",
        "sensitivity": 100,
        "gyro_deadzone": 1,
        "enable_motion": True
    },
    "rumble": {
        "strong_rumble": 1,
        "weak_rumble": 1,
        "enable_rumble": True
    },
    "led": {
        "enable_led": False,
        "turn_off_led": False,
        "use_rainbow": False,
        "led_color": 0
    },
    "left_joycon": {
        "button_minus": "Back",
        "button_l": "LeftShoulder",
        "button_zl": "LeftTrigger",
        "button_sl": "SingleLeftTrigger0",
        "button_sr": "SingleRightTrigger0",
        "dpad_up": "DpadUp",
        "dpad_down": "DpadDown",
        "dpad_left": "DpadLeft",
        "dpad_right": "DpadRight"
    },
    "right_joycon": {
        "button_plus": "Start",
        "button_r": "RightShoulder",
        "button_zr": "RightTrigger",
        "button_sl": "SingleLeftTrigger1",
        "button_sr": "SingleRightTrigger1",
        "button_x": "X",
        "button_b": "B",
        "button_y": "Y",
        "button_a": "A"
    }
}

# Fields write_input() injects per launch, stripped from profiles on load
INJECTED_FIELDS = ("backend", "id", "name", "controller_type", "player_index")

PRO_CONTROLLER = "ProController"

# Last "RL Default" taken from a ProController entry, for launches after which
# every player was a Joy-Con
TEMPLATE_CACHE_FILE = "RyujinxLauncher-template.json"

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
# Mapping entries are (section, key) <- (template section, template key): the
# Joy-Con input takes the pad button the template binds to the source input.
# ----------------------------------------------------------------------------
_L, _R = "left_joycon", "right_joycon"
JOYCON_PROFILES = {
    "Joy-Con L Vert.": {
        "controller_type": "JoyconLeft",
        "buttons": [
            ((_L, "button_sl"), (_R, "button_r")),
            ((_L, "button_sr"), (_R, "button_zr")),
        ],
    },
    "Joy-Con R Vert.": {
        "controller_type": "JoyconRight",
        "buttons": [
            ((_R, "button_sl"), (_L, "button_l")),
            ((_R, "button_sr"), (_L, "button_zl")),
        ],
    },
    "Joy-Con L Horiz.": {
        "controller_type": "JoyconLeft",
        "buttons": [
            ((_L, "dpad_down"), (_L, "dpad_right")),
            ((_L, "dpad_left"), (_L, "dpad_down")),
            ((_L, "dpad_right"), (_L, "dpad_up")),
            ((_L, "dpad_up"), (_L, "dpad_left")),
            ((_L, "button_sl"), (_L, "button_l")),
            ((_L, "button_sr"), (_R, "button_r")),
            ((_L, "button_l"), (_L, "button_zl")),
            ((_L, "button_zl"), (_R, "button_zr")),
        ],
        "quarter_turns_cw": 1,   # Joy-Con (L) is held rotated counter-clockwise
    },
    "Joy-Con R Horiz.": {
        "controller_type": "JoyconRight",
        "buttons": [
            ((_R, "button_x"), (_R, "button_a")),   # straight layout: A right, B bottom,
            ((_R, "button_a"), (_R, "button_b")),   # X top, Y left
            ((_R, "button_y"), (_R, "button_x")),
            ((_R, "button_b"), (_R, "button_y")),
            ((_R, "button_sl"), (_L, "button_l")),
            ((_R, "button_sr"), (_R, "button_r")),
            ((_R, "button_r"), (_L, "button_zl")),
        ],
        "quarter_turns_cw": 3,   # Joy-Con (R) is held rotated clockwise
    },
}

JOYCON_TYPES = ("JoyconLeft", "JoyconRight")

# Ryujinx names face buttons by the label on the pad, so the same position is
# "A" on a Nintendo pad and "B" on an Xbox one. These are Ryujinx's own defaults
# for each (Ryujinx.Input/InputConfigDefaults.cs). Switch Pro pads get the Xbox
# one on purpose: A/B and X/Y swapped, as third-party pads in Switch mode need.
DEFAULT_PROFILE = "RL Default"
NINTENDO_FACE = {"button_a": "A", "button_b": "B", "button_x": "X", "button_y": "Y"}
XBOX_FACE = {"button_a": "B", "button_b": "A", "button_x": "Y", "button_y": "X"}


# ============================================================================
# TEMPLATE
# ============================================================================
def load_template(config_file, backend_string):
    """
    Load the default controller mapping from the user's Config.json.

    Reuses the first SDL ProController entry found, so the user's own button
    layout, deadzones and motion settings become the "RL Default" profile.

    Returns:
        dict: The mapping template, or FALLBACK_TEMPLATE if none was found.
    """
    template = copy.deepcopy(FALLBACK_TEMPLATE)
    template["backend"] = backend_string

    if not os.path.exists(config_file):
        return template

    try:
        with open(config_file, 'r') as f:
            data = json.load(f)
        found = False
        if "input_config" in data and isinstance(data["input_config"], list):
            for entry in data["input_config"]:
                if (entry.get("backend") in ("GamepadSDL2", "GamepadSDL3") and
                        entry.get("controller_type") == PRO_CONTROLLER):
                    template = copy.deepcopy(entry)
                    found = True
                    break
        if found:
            _save_template(config_file, template)
        else:
            # Every pad played as a Joy-Con last time: reuse the last Pro mapping
            cached = _cached_template(config_file)
            if cached:
                log("INFO", "Default mapping taken from", TEMPLATE_CACHE_FILE)
                template = cached
                template["backend"] = backend_string
    except Exception as e:
        log("ERROR", "Config file corrupted", config_file)
        log("EXCEPTION", "Config read exception", e)
        # Corrupted config - stop the launcher immediately
        fatal(
            "Configuration Error",
            "Could not read Ryujinx Config file.\n\n"
            "Please open Ryujinx manually once to generate valid configuration files.\n"
            "Then try launching this tool again."
        )

    return template


def _template_cache_path(config_file):
    return os.path.join(os.path.dirname(config_file), TEMPLATE_CACHE_FILE)


def _save_template(config_file, template):
    try:
        with open(_template_cache_path(config_file), 'w', encoding='utf-8') as f:
            json.dump(template, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log("WARNING", "Could not save the default mapping", e)


def _cached_template(config_file):
    try:
        with open(_template_cache_path(config_file), 'r', encoding='utf-8') as f:
            template = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        log("WARNING", "Ignoring unreadable default mapping cache", e)
        return None
    if not isinstance(template, dict) or template.get("controller_type") != PRO_CONTROLLER:
        return None
    return template


# ============================================================================
# PROFILES
# ============================================================================
def load_profiles(config_file, template):
    """
    Load controller profiles from Ryujinx's profiles/controller/ directory.

    The first entry is always "RL Default", built from `template`. Remaining
    entries come from *.json files on disk. Fields that write_input() injects
    at launch time are stripped so the correct values are used then. A profile
    file literally named "RL Default.json" overrides the built-in default.

    Returns:
        dict: {"display_name": data_dict, ...}
    """
    profiles = {DEFAULT_PROFILE: copy.deepcopy(template)}

    profiles_dir = os.path.join(os.path.dirname(config_file), "profiles", "controller")

    if os.path.isdir(profiles_dir):
        for filepath in sorted(glob.glob(os.path.join(profiles_dir, "*.json"))):
            try:
                with open(filepath, 'r') as f:
                    raw = json.load(f)
                # Strip fields that write_input() will inject at launch time
                controller_type = raw.get("controller_type")
                for key in INJECTED_FIELDS:
                    raw.pop(key, None)
                if controller_type in JOYCON_TYPES:
                    raw["controller_type"] = controller_type
                display_name = os.path.splitext(os.path.basename(filepath))[0]
                profiles[display_name] = raw
            except Exception as e:
                log("WARNING", "Skipping corrupted profile", filepath)
                log("EXCEPTION", "Profile load exception", e)

    # Joy-Con profiles right after "RL Default" (even an on-disk one), unless a
    # profile on disk already uses that name. Empty = built at launch by
    # _resolve(), once the pad it is for is known
    default = profiles.pop(DEFAULT_PROFILE)
    joycons = {name: {} for name in JOYCON_PROFILES if name not in profiles}
    profiles = {DEFAULT_PROFILE: default, **joycons, **profiles}

    log("INFO", "Profiles loaded", str(len(profiles)))
    return profiles


def _is_nintendo(ryu_id):
    return "-057e-" in ryu_id.lower()


def _is_switch_pro(ryu_id):
    """Nintendo 057e:2009, also what third-party pads in Switch mode report."""
    return "-057e-0000-0920-" in ryu_id.lower()


def _kind(ryu_id):
    return _is_nintendo(ryu_id), _is_switch_pro(ryu_id)


def _with_face(profile, ryu_id, swap_pro=True):
    """Give a stock A/B/X/Y layout the one for this pad; a custom one is kept."""
    right = profile.get("right_joycon")
    if isinstance(right, dict) and {k: right.get(k) for k in NINTENDO_FACE} in (NINTENDO_FACE, XBOX_FACE):
        straight = _is_nintendo(ryu_id) and not (swap_pro and _is_switch_pro(ryu_id))
        right.update(NINTENDO_FACE if straight else XBOX_FACE)
    return profile


def _resolve(name, profiles, ryu_id):
    """A copy of the selected profile, adapted to the pad with this id."""
    if profiles[name] and name != DEFAULT_PROFILE:
        return copy.deepcopy(profiles[name])      # saved by the user in Ryujinx
    default = copy.deepcopy(profiles[DEFAULT_PROFILE])
    if name != DEFAULT_PROFILE:
        spec = JOYCON_PROFILES[name]
        # Horizontal R is placed by position, which the Switch Pro swap would break
        by_position = any(key == "button_a" for (_, key), _ in spec["buttons"])
        return _joycon_profile(_with_face(default, ryu_id, swap_pro=not by_position), spec)
    # Apart from Switch Pro pads, the user's own mapping only changes on a pad
    # of another kind than the one it was made on
    made_on = default.get("id")
    if _is_switch_pro(ryu_id) or (made_on and _kind(made_on) != _kind(ryu_id)):
        _with_face(default, ryu_id)
    return default


def _joycon_profile(template, spec):
    """A copy of `template` that plays as a single Joy-Con."""
    profile = copy.deepcopy(template)
    profile["controller_type"] = spec["controller_type"]

    for (section, key), (src_section, src_key) in spec["buttons"]:
        source = template.get(src_section)
        if isinstance(source, dict) and src_key in source:
            profile.setdefault(section, {})[key] = source[src_key]

    if "quarter_turns_cw" not in spec:
        return profile           # vertical: each half keeps its own stick

    left = copy.deepcopy(template.get("left_joycon_stick") or {"joystick": "Left"})
    if spec["controller_type"] == "JoyconRight":
        # the right Joy-Con's stick is driven by the pad's left stick (and its
        # click); the physical right stick moves to the unused left slot
        right = copy.deepcopy(template.get("right_joycon_stick") or {"joystick": "Right"})
        profile["left_joycon_stick"] = right
        profile["right_joycon_stick"] = left
    else:
        profile["left_joycon_stick"] = left
    _turn_stick(left, spec["quarter_turns_cw"])
    return profile


def _turn_stick(stick, quarter_turns_cw):
    """
    Add quarter turns (clockwise) to a stick config. Ryujinx applies
    invert_stick_x/y first, then rotate90_cw as (x, y) -> (y, -x)
    (Ryujinx.Input.SDL3/SDL3Gamepad.cs GetStick). Two turns are both axes
    inverted, which commutes with the rotation.
    """
    turns = (quarter_turns_cw + (1 if stick.get("rotate90_cw") else 0)) % 4
    if turns >= 2:
        stick["invert_stick_x"] = not stick.get("invert_stick_x", False)
        stick["invert_stick_y"] = not stick.get("invert_stick_y", False)
    stick["rotate90_cw"] = bool(turns % 2)


# ============================================================================
# GUID FORMATTING
# ============================================================================
def guid_fix(raw_hex, version):
    """
    Convert an SDL2/SDL3 GUID into Ryujinx's expected format.

    Ryujinx uses the structure 000000XX-YYZZ-AABB-CCCC-DDDDDDDDDDDD, and the
    first block differs between major Ryujinx versions.

    Args:
        raw_hex (str): Raw 32-character hex GUID from SDL2/SDL3
        version (str): Detected Ryujinx version

    Returns:
        str: Reformatted GUID for Ryujinx
    """
    if len(raw_hex) < 32:
        return raw_hex  # Invalid GUID, return as-is

    if version == "1.1.1403":
        # v1.1.1403: Standard endian swap of first 4 bytes (e.g. 8d930003)
        part1 = raw_hex[6:8] + raw_hex[4:6] + raw_hex[2:4] + raw_hex[:2]
    else:
        # v1.3.1/v1.3.2/v1.3.3: Bus ID masked (e.g. 00000003)
        bus_id = raw_hex[:2]
        part1 = f"000000{bus_id}"
    part2 = raw_hex[10:12] + raw_hex[8:10]   # Endian swap
    part3 = raw_hex[14:16] + raw_hex[12:14]  # Endian swap
    part4_a = raw_hex[16:20]
    part4_b = raw_hex[20:]

    return f"{part1}-{part2}-{part3}-{part4_a}-{part4_b}"


def enable_rumble(entry):
    """Vibration on for every assigned pad; strengths of 0 become full."""
    rumble = entry.get("rumble")
    if not isinstance(rumble, dict):
        rumble = entry["rumble"] = {}
    rumble["enable_rumble"] = True
    for key in ("strong_rumble", "weak_rumble"):
        if not rumble.get(key):
            rumble[key] = 1


def enable_motion(entry):
    """Motion on for every assigned pad; a CemuHook (DSU) source is kept."""
    motion = entry.get("motion")
    if not isinstance(motion, dict):
        motion = entry["motion"] = copy.deepcopy(FALLBACK_TEMPLATE["motion"])
    motion["enable_motion"] = True
    if not motion.get("sensitivity"):
        motion["sensitivity"] = 100


# ============================================================================
# WRITING THE LAUNCH CONFIG
# ============================================================================
def write_input(config_file, assignments, hardware, profiles, version, backend_string):
    """
    Rewrite the "input_config" section of Config.json for this launch.

    Only that key is replaced - the rest of the user's settings are preserved.

    Args:
        config_file    (str):        Path to Config.json
        assignments    (list[dict]): Player order: {"path", "name", "profile_key"}
        hardware       (list[dict]): Fresh SDL scan: {"path", "guid", "name"}
        profiles       (dict):       {profile_key: mapping dict}
        version        (str):        Detected Ryujinx version
        backend_string (str):        "GamepadSDL2" or "GamepadSDL3"
    """
    if not os.path.exists(config_file):
        return  # No config file to modify

    try:
        with open(config_file, 'r') as f:
            data = json.load(f)
    except Exception:
        return  # Corrupted config

    # Ryujinx identifies duplicate pads by an index prefix on the GUID, counted
    # in OS enumeration order across every connected pad - not just assigned ones
    enumerated = []
    guid_counters = {}
    for hw in hardware:
        base_guid = guid_fix(hw["guid"], version)
        idx = guid_counters.get(base_guid, 0)
        guid_counters[base_guid] = idx + 1
        enumerated.append({
            "path": hw["path"],
            "ryu_id": f"{idx}-{base_guid}",
            "name": hw["name"]
        })

    new_input = []

    for i, assignment in enumerate(assignments):
        # Find hardware entry matching this assignment's HID path
        matched_hw = next(
            (x for x in enumerated if x["path"] == assignment["path"]),
            None
        )
        if not matched_hw:
            continue

        # Use the profile selected for this controller
        entry = _resolve(assignment["profile_key"], profiles, matched_hw["ryu_id"])
        log("INFO", f"Saving -> Player {i+1} | {matched_hw['name']} | Profile: {assignment['profile_key']}")

        entry["id"] = matched_hw["ryu_id"]      # Correct GUID with index
        enable_rumble(entry)
        enable_motion(entry)

        if version == "1.1.1403":
            # Ryujinx (v1.1.1403) knows neither key
            entry.pop("led", None)
            entry.pop("name", None)
        elif version == "1.3.1":
            # Ryujinx (v1.3.1) has led but not name
            entry.pop("name", None)
        else:
            # Ryujinx (v1.3.2/v1.3.3/newer)
            entry["name"] = matched_hw["name"]

        entry["player_index"] = f"Player{i+1}"
        entry["backend"] = backend_string
        # On-disk profiles keep only a single Joy-Con type, any other plays as Pro
        entry.setdefault("controller_type", PRO_CONTROLLER)
        new_input.append(entry)

    # Write updated config
    data["input_config"] = new_input
    try:
        with open(config_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log("EXCEPTION", "Config write failed, Ryujinx will use the old config", e)
