"""Version maths for Kubernetes versions ("1.32") and add-on versions ("v1.19.0-eksbuild.1")."""
import re

_V = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(?:-eksbuild\.(\d+))?")


def parse(v):
    """'v1.19.0-eksbuild.2' -> (1, 19, 0, 2).  '1.32' -> (1, 32, 0, 0).  Unparseable -> None."""
    m = _V.match(str(v or "").strip())
    if not m:
        return None
    return tuple(int(x) if x is not None else 0 for x in m.groups())


def minor_of(v):
    """'1.32' or '1.32.4' -> (1, 32).  Anything else -> None."""
    p = parse(v)
    return (p[0], p[1]) if p else None


def fmt(m):
    return f"{m[0]}.{m[1]}"


def sort_versions(vs):
    return sorted(vs, key=lambda v: parse(v) or (0, 0, 0, 0))


def hop_path(current, target):
    """['1.31', '1.32', '1.33'] for current 1.31, target 1.33."""
    c, t = minor_of(current), minor_of(target)
    if not c or not t or c[0] != t[0] or t[1] < c[1]:
        return []
    return [fmt((c[0], k)) for k in range(c[1], t[1] + 1)]


def needs_upgrade(current, target):
    if not target:
        return False
    c, t = parse(current), parse(target)
    return bool(c and t and c < t)


def behind(current, target):
    if not target:
        return "n/a"
    c, t = parse(current), parse(target)
    if not c or not t:
        return "unknown"
    if c >= t:
        return "up to date"
    for i, word in enumerate(("major", "minor", "patch", "build")):
        if c[i] != t[i]:
            n = t[i] - c[i] if i < 3 else t[i] - c[i]
            return f"{n} {word}"
    return "up to date"


def component_row(name, kind, current, target, note="", manual=False):
    return {"name": name, "kind": kind, "current": current, "target": target or "none available",
            "behind": behind(current, target), "upgrade": needs_upgrade(current, target),
            "note": note, "manual": manual, "has_target": bool(target)}
