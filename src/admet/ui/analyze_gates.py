"""Gates: rules on the measured properties of the objects an analysis found.

Detection stores every object once; a gate chooses among them when the summary is computed from
the stored rows, so a gate never runs detection again. Every object gets a class from its size
against the sample's main mode, its interior brightness and its place in the frame: main,
satellite (small and dark), bubble (small and bright inside), merged (above the window), cut (by
the frame's edge), off (outside the window, none of these) or rule (an object like one the user
excluded). Each built-in gate is on or off with one parameter; a rule by example is a window on
the properties of the object clicked. The gates are kept with the file in analyze's registry.
"""

from __future__ import annotations

import math
from statistics import median, pstdev
from typing import Any

from admet.core.droplets import plug_volume_nl

CLASSES = ("main", "satellite", "bubble", "merged", "cut", "off", "rule")
CLASS_LABELS = {"main": "main", "satellite": "satellites", "bubble": "bubbles", "merged": "merged",
                "cut": "cut by the edge", "off": "off the mode", "rule": "by rule"}
# The gate each class answers to; the gate's on/off excludes the class.
CLASS_GATES = {"cut": "whole", "satellite": "satellite", "bubble": "bubble", "merged": "merged", "off": "mode"}
# The built-in gates in the order they are shown: label, the parameter and its unit.
GATES: tuple[tuple[str, str, str, str], ...] = (
    ("whole", "Whole objects only", "margin_px", "px from the edge"),
    ("mode", "Main mode ±", "pct", "%"),
    ("satellite", "Satellites: small and dark, below", "pct", "% of the mode"),
    ("bubble", "Bubbles: small and bright inside, over", "bright", "× the main brightness"),
    ("merged", "Merged: above", "pct", "% of the mode"),
)
DEFAULT_GATES: dict[str, Any] = {
    "whole": {"on": True, "margin_px": 2.0},
    "mode": {"on": True, "pct": 25.0},
    "satellite": {"on": True, "pct": 25.0},
    "bubble": {"on": True, "bright": 1.1},
    "merged": {"on": True, "pct": 25.0},
    "rules": [],
}
RULE_TOLERANCE = 0.15                  # ± share of the size and brightness a rule by example spans
SHAPE_TOLERANCE = 0.1                  # ± on circularity and solidity, which run 0 to 1
RULE_PROPERTIES = ("size", "brightness", "circularity", "solidity")


def normalize_gates(gates: dict[str, Any] | None) -> dict[str, Any]:
    """The gates with every built-in one present, as kept: unknown keys dropped, numbers as numbers."""
    given = gates if isinstance(gates, dict) else {}
    out: dict[str, Any] = {}
    for name, label, param, _unit in GATES:
        default = DEFAULT_GATES[name]
        entry = given.get(name) if isinstance(given.get(name), dict) else {}
        value = _num(entry.get(param))
        out[name] = {"on": bool(entry.get("on", default["on"])), param: value if value is not None else default[param]}
    out["rules"] = [dict(rule) for rule in given.get("rules", []) if isinstance(rule, dict) and rule.get("within")]
    return out


def gates_key(gates: dict[str, Any] | None) -> str:
    """The gates as one line of JSON, to tell two sets apart."""
    import json

    return json.dumps(normalize_gates(gates), sort_keys=True)


def object_properties(values: dict[str, Any], *, scale: float, engine: str, frame: tuple[int, int] | None = None,
                      channel_um: float = 0.0, blur_px: float = 0.0, margin_px: float = 2.0) -> dict[str, Any]:
    """One object's properties, in µm where they are sizes, from a stored row's values.

    A video's size is L, its length along the channel, the blur streak taken off; an image's is d_eq.
    Brightness is the object's interior over the frame's background, 1 being as bright as the empty
    field; None when the engine did not measure it. Cut says whether the object touches the frame's
    edge within MARGIN_PX: a video's left and right edges (the walls bound it above and below), an
    image's four; None without a bounding box or frame size.
    """
    to_um = 1.0 if values.get("diameter_um") is not None and values.get("diameter_px") is None else scale
    diameter = _num(values.get("diameter_px", values.get("equivalent_diameter", values.get("diameter"))))
    if diameter is None:
        diameter = _num(values.get("diameter_um"))
    area = _num(values.get("area_px", values.get("area")))
    if area is None:
        area = _num(values.get("area_um2"))
    length, height = _num(values.get("length_subpx")), _num(values.get("height_subpx"))
    d_eq = diameter * to_um if diameter is not None else None
    L = max(length - blur_px, 0.0) * scale if length else None
    W = height * scale if height else None
    interior, background = _num(values.get("interior_mean")), _num(values.get("background_mean"))
    brightness = interior / background if interior is not None and background else None
    x, y = _num(values.get("centroid_x", values.get("center_x"))), _num(values.get("centroid_y", values.get("center_y")))
    cut = _cut(values, frame, margin_px, edges="x" if engine == "opencv" else "all")
    size = L if L else d_eq
    if L and W and channel_um:
        volume = plug_volume_nl(L, W, channel_um)
    elif d_eq:
        volume = math.pi / 6 * d_eq ** 3 / 1e6
    else:
        volume = 0.0
    return {"size": size, "d_eq": d_eq, "length": L, "width": W, "area": area * to_um * to_um if area else None,
            "circularity": _num(values.get("circularity")), "solidity": _num(values.get("solidity")),
            "brightness": brightness, "x": x, "y": y, "cut": cut, "volume_nl": volume,
            "inclusions": _num(values.get("inclusions"))}


def _cut(values: dict[str, Any], frame: tuple[int, int] | None, margin: float, *, edges: str) -> bool | None:
    x, y = _num(values.get("bbox_x")), _num(values.get("bbox_y"))
    w, h = _num(values.get("bbox_width")), _num(values.get("bbox_height"))
    if frame is None or x is None or w is None or not frame[0]:
        return None
    width, height = frame
    if x <= margin or x + w >= width - margin:
        return True
    if edges == "all" and (y is None or h is None or not height):
        return None
    return edges == "all" and (y <= margin or y + h >= height - margin)


def mode_size(sizes: list[float], pct: float) -> float:
    """The main mode: the median of the sizes within ±PCT % of the densest size, the window moved onto
    its own median until it settles; 0 without sizes."""
    sizes = [s for s in sizes if s and s > 0]
    if not sizes:
        return 0.0
    low, high = min(sizes), max(sizes)
    if high > low:
        bins = 24
        counts = [0] * bins
        for s in sizes:
            counts[min(bins - 1, int((s - low) / (high - low) * bins))] += 1
        densest = max(range(bins), key=lambda i: (counts[i], -i))
        centre = low + (high - low) * (densest + 0.5) / bins
    else:
        centre = low
    for _ in range(5):
        inside = [s for s in sizes if abs(s - centre) <= centre * pct / 100]
        if not inside:
            break
        moved = median(inside)
        if abs(moved - centre) < 1e-9:
            break
        centre = moved
    return float(centre)


def fit(objects: list[dict[str, Any]], gates: dict[str, Any] | None) -> tuple[float, float]:
    """What the classes are judged against: the main mode's size and the main objects' median interior
    brightness (0 when none was measured)."""
    pct = float(normalize_gates(gates)["mode"]["pct"])
    mode = mode_size([o.get("size") for o in objects], pct)
    inside = [o["brightness"] for o in objects if o.get("brightness") is not None and o.get("size") and mode
              and abs(o["size"] - mode) <= mode * pct / 100]
    return mode, float(median(inside)) if inside else 0.0


def classify_one(props: dict[str, Any], gates: dict[str, Any] | None, mode: float, main_brightness: float) -> str:
    """One object's class against a fitted mode and main brightness (see the module's words)."""
    gates = normalize_gates(gates)
    size = props.get("size") or 0.0
    brightness = props.get("brightness")
    if any(rule.get("exclude", True) and rule_matches(rule, props) for rule in gates["rules"]):
        return "rule"
    if props.get("cut"):
        return "cut"
    if not mode or not size:
        return "main"
    if size < mode * (1 - float(gates["satellite"]["pct"]) / 100):
        lit = brightness is not None and main_brightness and brightness >= main_brightness * float(gates["bubble"]["bright"])
        return "bubble" if lit else "satellite"
    if size > mode * (1 + float(gates["merged"]["pct"]) / 100):
        return "merged"
    if abs(size - mode) > mode * float(gates["mode"]["pct"]) / 100:
        return "off"
    return "main"


def classify(objects: list[dict[str, Any]], gates: dict[str, Any] | None) -> list[str]:
    """Each object's class under the gates, in the objects' order."""
    mode, main_brightness = fit(objects, gates)
    return [classify_one(props, gates, mode, main_brightness) for props in objects]


def excluded_classes(gates: dict[str, Any] | None) -> set[str]:
    """The classes the gates leave out of the summary: a class whose gate is on, every class outside the
    window when the mode gate is on, and what a rule excluded."""
    gates = normalize_gates(gates)
    out = {"rule"}
    for name, gate in CLASS_GATES.items():
        if gates[gate]["on"]:
            out.add(name)
    if gates["mode"]["on"]:
        out |= {"satellite", "bubble", "merged", "off"}
    return out


def gate_report(objects: list[dict[str, Any]], classes: list[str], gates: dict[str, Any] | None) -> dict[str, Any]:
    """What the gates did: the mode, the main objects' median size and CV, and per class its count, its
    share of the volume and whether it was excluded."""
    gates = normalize_gates(gates)
    excluded = excluded_classes(gates)
    total_volume = sum(o.get("volume_nl") or 0.0 for o in objects)
    per_class: dict[str, dict[str, Any]] = {}
    for name in CLASSES:
        members = [o for o, c in zip(objects, classes) if c == name]
        volume = sum(o.get("volume_nl") or 0.0 for o in members)
        per_class[name] = {"count": len(members), "volume_pct": round(volume / total_volume * 100, 2) if total_volume else 0.0,
                           "excluded": name in excluded}
    kept = [o for o, c in zip(objects, classes) if c not in excluded]
    sizes = [o["size"] for o in kept if o.get("size")]
    centre = median(sizes) if sizes else 0.0
    mode, main_brightness = fit(objects, gates)
    return {"objects": len(objects), "kept": len(kept),
            "excluded": sum(1 for c in classes if c in excluded),
            "mode": round(mode, 3), "main_brightness": round(main_brightness, 4),
            "median": round(centre, 3),
            "cv_pct": round(pstdev(sizes) / centre * 100, 3) if len(sizes) > 1 and centre else 0.0,
            "classes": per_class}


def report_text(report: dict[str, Any] | None) -> str:
    """The exclusions in one line: "3 satellites 0.4 % · 1 merged 2.1 %"; empty when nothing was excluded."""
    if not report:
        return ""
    parts = []
    for name in CLASSES:
        entry = (report.get("classes") or {}).get(name) or {}
        if entry.get("excluded") and entry.get("count"):
            parts.append(f"{entry['count']} {CLASS_LABELS[name]} {entry.get('volume_pct', 0):g} %")
    return " · ".join(parts)


# -- rules by example ---------------------------------------------------------------------

def rule_from(props: dict[str, Any], *, tolerance: float = RULE_TOLERANCE, exclude: bool = True) -> dict[str, Any]:
    """A rule that takes objects like this one: its size and brightness within ±TOLERANCE, its shape
    within ±0.1; a property the object lacks is not part of the rule."""
    within: dict[str, list[float]] = {}
    for key in RULE_PROPERTIES:
        value = props.get(key)
        if value is None:
            continue
        if key in ("circularity", "solidity"):
            within[key] = [round(max(value - SHAPE_TOLERANCE, 0.0), 3), round(min(value + SHAPE_TOLERANCE, 1.0), 3)]
        else:
            within[key] = [round(value * (1 - tolerance), 3), round(value * (1 + tolerance), 3)]
    return {"exclude": bool(exclude), "within": within}


def rule_matches(rule: dict[str, Any], props: dict[str, Any]) -> bool:
    """Whether an object is within every bound of the rule; an object lacking one of the rule's properties
    is not matched."""
    within = rule.get("within") if isinstance(rule.get("within"), dict) else {}
    if not within:
        return False
    for key, bounds in within.items():
        value = props.get(key)
        if value is None or not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
            return False
        if not float(bounds[0]) <= float(value) <= float(bounds[1]):
            return False
    return True


def exclude_like(gates: dict[str, Any] | None, props: dict[str, Any]) -> dict[str, Any]:
    """The gates with a rule excluding objects like this one; the same rule is not written twice."""
    gates = normalize_gates(gates)
    rule = rule_from(props)
    if rule["within"] and rule not in gates["rules"]:
        gates["rules"].append(rule)
    return gates


def include_like(gates: dict[str, Any] | None, props: dict[str, Any]) -> dict[str, Any]:
    """The gates without every rule this object matches."""
    gates = normalize_gates(gates)
    gates["rules"] = [rule for rule in gates["rules"] if not rule_matches(rule, props)]
    return gates


def rule_text(rule: dict[str, Any]) -> str:
    """A rule in words: "size 118–160 µm · brightness 0.85–1.15"."""
    units = {"size": " µm"}
    parts = [f"{key} {bounds[0]:g}–{bounds[1]:g}{units.get(key, '')}"
             for key, bounds in (rule.get("within") or {}).items() if isinstance(bounds, (list, tuple))]
    return ("exclude " if rule.get("exclude", True) else "keep ") + ", ".join(parts)


def properties_text(props: dict[str, Any], klass: str = "") -> list[tuple[str, str]]:
    """An object's properties as (label, value) lines for its card."""
    lines: list[tuple[str, str]] = []
    if klass:
        lines.append(("Class", CLASS_LABELS.get(klass, klass)))
    if props.get("length") and props.get("width"):
        lines.append(("L × W", f"{props['length']:.1f} × {props['width']:.1f} µm"))
    if props.get("d_eq"):
        lines.append(("d_eq", f"{props['d_eq']:.1f} µm"))
    if props.get("volume_nl"):
        lines.append(("Volume", f"{props['volume_nl']:.3f} nL"))
    for key, label in (("circularity", "Circularity"), ("solidity", "Solidity")):
        if props.get(key) is not None:
            lines.append((label, f"{props[key]:.2f}"))
    if props.get("brightness") is not None:
        lines.append(("Inside", f"{props['brightness']:.2f} × the background"))
    if props.get("inclusions") is not None:
        lines.append(("Inclusions", f"{int(props['inclusions'])}"))
    if props.get("x") is not None and props.get("y") is not None:
        lines.append(("Position", f"{props['x']:.0f}, {props['y']:.0f} px" + (" · cut by the edge" if props.get("cut") else "")))
    return lines


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None
