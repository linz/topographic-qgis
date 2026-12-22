#!/usr/bin/env python3
"""Surface the real changes to QGIS .qgs project and .qml layer style files,
free of session churn.

QGIS rewrites a lot of per-session state into the .qgs on every open/save
(canvas view, legend expand/collapse, cached layer extents, snapping, save
timestamps, ...). That noise drowns out the real project changes in a diff.

`simplify` parses a .qgs, strips that churn and canonicalises attribute order
so output is independent of the order a given QGIS version happens to write.

Two subcommands:

    qgs-diff.py emit FILE.qgs|.qml   # churn-free XML of one file to stdout
    qgs-diff.py emit -               # ... reading the file from stdin
    qgs-diff.py diff --base BRANCH   # markdown diff of every changed .qgs/.qml
                                     # between merge-base(BRANCH) and HEAD

CI runs `diff` on a pull request: for each changed .qgs/.qml it simplifies the
merge-base version and the head version, diffs the two clean forms, and writes
a per-file markdown block (skipping files where only churn changed). That diff
is fed to an LLM for a human-readable summary. Nothing derived is committed.

A .qml layer style file is the same <qgis> XML as a <maplayer> in a .qgs, so it
goes through the same simplification. A .qml that is added or deleted outright
is described by a short digest (geometry, renderer, rules/categories, labelling,
scale range) instead of its full text: a PR adding dozens of styles would
otherwise blow the LLM input budget on thousands of lines of "+".

Removed by `simplify` (still present in the committed .qgs):
    current canvas view, legend expand/collapse and checked state, cached
    layer extents, spatial bookmarks, snapping settings, open view docks,
    GPS/sensor state, save metadata and auto timestamps, and the trailing
    ",,0,0" QFont-descriptor fields newer QGIS/Qt builds append to
    <fontProperties>.
"""

import argparse
import difflib
import os
import subprocess
import sys
import xml.etree.ElementTree as ET

# Root attributes rewritten on every save by every user.
VOLATILE_ROOT_ATTRS = ("saveDateTime", "saveUser", "saveUserFull")

# Whole top-level elements that are per-user/session state, or settings the
# team agreed to commit but not review.
DROP_TOP_LEVEL = (
    "mapcanvas",          # current view extent/rotation
    "legend",             # legacy mirror of layer-tree UI state
    "mapViewDocks",
    "mapViewDocks3D",
    "Bookmarks",
    "snapping-settings",
    "ProjectGpsSettings",
    "Sensors",
)

# Layer-tree attributes that record what the editor clicked in the panel.
# NOTE: checked state inside <visibility-presets> (map themes) is real
# configuration and is kept — only the layer-tree working state is dropped.
DROP_LAYER_TREE_ATTRS = ("checked", "expanded")


def simplify(root):
    for attr in VOLATILE_ROOT_ATTRS:
        if attr in root.attrib:
            root.attrib[attr] = ""

    for tag in DROP_TOP_LEVEL:
        for el in root.findall(tag):
            root.remove(el)

    # Cached layer extents: rewritten whenever local source data differs.
    for maplayer in root.iter("maplayer"):
        for tag in ("extent", "wgs84extent"):
            for el in maplayer.findall(tag):
                maplayer.remove(el)

    for tag in ("layer-tree-group", "layer-tree-layer"):
        for el in root.iter(tag):
            for attr in DROP_LAYER_TREE_ATTRS:
                el.attrib.pop(attr, None)
    for props in root.iter("customproperties"):
        for option in props.iter("Option"):
            for child in list(option):
                if child.get("name") == "expandedLegendNodes":
                    option.remove(child)

    # QFont descriptor churn: newer QGIS/Qt builds append extra trailing fields
    # to <fontProperties description="..."> (styleName + flags), so the same
    # font diffs as e.g. "...,1" vs "...,1,,0,0". Strip the trailing empty
    # fields so a font that only changed build produces no diff.
    for fp in root.iter("fontProperties"):
        desc = fp.get("description")
        if desc and desc.endswith(",,0,0"):
            fp.set("description", desc[: -len(",,0,0")])

    # Map themes (visibility-presets) are real config — keep which layers and
    # styles each theme turns on (visible=/style=). But QGIS rewrites legend UI
    # state into each preset on every save: drop the expanded= flag and the
    # <expanded-legend-nodes> records, and sort the <layer> entries by id so a
    # reordered-but-unchanged theme produces no diff.
    for preset in root.iter("visibility-preset"):
        for tag in ("expanded-legend-nodes", "expanded-group-nodes"):
            for el in preset.findall(tag):
                preset.remove(el)
        for layer in preset.findall("layer"):
            layer.attrib.pop("expanded", None)
        # Order within a theme (its layers and its checked-group/legend-node
        # containers) is serialisation order, not config — sort recursively so a
        # reordered-but-unchanged theme produces no diff. Keeps which layers,
        # groups and legend nodes the theme turns on; only the order is dropped.
        for el in preset.iter():
            el[:] = sorted(el, key=lambda c: (c.tag, c.get("id", "")))

    # Default canvas view extent, like <mapcanvas> — current view, not config.
    for vs in root.findall("ProjectViewSettings"):
        for el in vs.findall("DefaultViewExtent"):
            vs.remove(el)

    # Embedded-attachment refs (project style db, icc profile, ...) get a fresh
    # random token on every save — normalise so the churn doesn't diff.
    for el in root.iter():
        for attr, val in el.attrib.items():
            if val.startswith("attachment:///"):
                el.attrib[attr] = "attachment:///"

    # Keep project metadata, scrub its auto timestamps.
    for md in root.findall("projectMetadata"):
        for el in md.iter("creation"):
            el.text = ""
        for el in md.iter("date"):
            if "value" in el.attrib:
                el.attrib["value"] = ""


def canonicalize(root):
    """Sort attributes so output is independent of the attribute order a
    given QGIS version happens to write."""
    for el in root.iter():
        if len(el.attrib) > 1:
            items = sorted(el.attrib.items())
            el.attrib.clear()
            el.attrib.update(items)


def simplified(data: bytes) -> str:
    """Churn-free, canonicalised XML for one .qgs (empty input -> empty)."""
    if not data.strip():
        return ""
    root = ET.fromstring(data)
    simplify(root)
    canonicalize(root)
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode") + "\n"


GEOMETRY_TYPES = {"0": "point", "1": "line", "2": "polygon", "3": "unknown", "4": "no geometry"}


def _rule_lines(rules_el, child_tag: str, depth: int = 0) -> list:
    """One line per rule (nested rules indented), with label and filter."""
    lines = []
    for rule in rules_el.findall(child_tag):
        parts = [rule.get("label") or rule.get("description") or "(no label)"]
        if rule.get("filter"):
            parts.append(f"filter: {rule.get('filter')}")
        if rule.get("scalemindenom") or rule.get("scalemaxdenom"):
            parts.append(
                f"scale 1:{rule.get('scalemaxdenom', '0')}-1:{rule.get('scalemindenom', '0')}"
            )
        if rule.get("active") == "0":
            parts.append("inactive")
        lines.append("  " * depth + "- " + "; ".join(parts))
        lines += _rule_lines(rule, child_tag, depth + 1)
    return lines


def qml_digest(data: bytes) -> str:
    """Short plain-text description of a .qml layer style file."""
    root = ET.fromstring(data)
    out = []
    geom = root.findtext("layerGeometryType")
    if geom is not None:
        out.append(f"geometry: {GEOMETRY_TYPES.get(geom.strip(), geom.strip())}")
    if root.get("hasScaleBasedVisibilityFlag") == "1":
        out.append(
            f"layer scale range: 1:{root.get('maxScale', '0')}-1:{root.get('minScale', '0')}"
        )
    if root.get("styleCategories"):
        out.append(f"style categories: {root.get('styleCategories')}")

    renderer = root.find("renderer-v2")
    if renderer is not None:
        rtype = renderer.get("type", "?")
        extra = []
        for attr in ("attr", "referencescale"):
            if renderer.get(attr):
                extra.append(f"{attr}={renderer.get(attr)}")
        out.append(f"renderer: {rtype}" + (f" ({', '.join(extra)})" if extra else ""))
        rules = renderer.find("rules")
        if rules is not None:
            out += _rule_lines(rules, "rule")
        for container, tag in (("categories", "category"), ("ranges", "range")):
            el = renderer.find(container)
            if el is not None:
                for item in el.findall(tag):
                    label = item.get("label") or item.get("value") or ""
                    bounds = (
                        f" [{item.get('lower')}-{item.get('upper')}]"
                        if tag == "range"
                        else f" (value {item.get('value')})"
                    )
                    off = "; inactive" if item.get("render") == "false" else ""
                    out.append(f"- {label}{bounds}{off}")

    labeling = root.find("labeling")
    if root.get("labelsEnabled") == "1" and labeling is not None:
        out.append(f"labelling: {labeling.get('type', '?')}")
        rules = labeling.find("rules")
        if rules is not None:
            out += _rule_lines(rules, "rule")
        settings = labeling.find("settings")
        if settings is not None:
            ts = settings.find("text-style")
            if ts is not None:
                out.append(
                    f"- field/expression: {ts.get('fieldName')}; font: "
                    f"{ts.get('fontFamily')} {ts.get('namedStyle', '')} {ts.get('fontSize')}"
                )
    else:
        out.append("labelling: off")

    widgets = [
        f.get("name") for f in root.iter("field") if f.find("editWidget") is not None
    ]
    if widgets:
        out.append(f"edit form fields: {len(widgets)} ({', '.join(widgets)})")
    return "\n".join(out) + "\n"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def _read_at(ref: str, path: str) -> bytes:
    """Raw bytes of `path` at git `ref`; empty if absent there."""
    show = subprocess.run(["git", "show", f"{ref}:{path}"], capture_output=True)
    return show.stdout if show.returncode == 0 else b""


def _simplified_at(ref: str, path: str) -> str:
    """Simplified XML of `path` at git `ref`; empty string if absent there."""
    return simplified(_read_at(ref, path))


def build_diff(base_ref: str) -> str:
    """Markdown diff of every changed .qgs/.qml between merge-base(base_ref) and HEAD."""
    if not _git("rev-parse", "--verify", "--quiet", f"origin/{base_ref}").strip():
        subprocess.run(
            ["git", "fetch", "--no-tags", "--quiet", "origin", base_ref], check=True
        )
    merge_base = _git("merge-base", f"origin/{base_ref}", "HEAD").strip()
    changed = _git(
        "diff", "--name-only", merge_base, "HEAD", "--", "*.qgs", "*.qml"
    ).splitlines()

    blocks = []
    for path in changed:
        base_raw = _read_at(merge_base, path)
        head_raw = open(path, "rb").read() if os.path.exists(path) else b""
        if path.endswith(".qml") and not (base_raw.strip() and head_raw.strip()):
            # Whole style file added or deleted: digest, not full text.
            status = "added" if head_raw.strip() else "deleted"
            digest = qml_digest(head_raw or base_raw)
            blocks.append(
                f"### {path}\n_Layer style file {status}. Digest:_\n```\n{digest}```\n\n"
            )
            continue
        base = simplified(base_raw)
        head = simplified(head_raw)
        if base == head:
            continue  # only churn changed
        body = "".join(
            difflib.unified_diff(
                base.splitlines(keepends=True),
                head.splitlines(keepends=True),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                # Style files are long one-line elements (a <text-style> line
                # alone is ~1 KB): 2 lines keeps the owning <rule> in view
                # without context swamping the input budget.
                n=2 if path.endswith(".qml") else 3,
            )
        )
        blocks.append(f"### {path}\n```diff\n{body}```\n\n")
    return "".join(blocks)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    emit = sub.add_parser("emit", help="churn-free XML of one .qgs/.qml to stdout")
    emit.add_argument("file", help="path to a .qgs or .qml, or - for stdin")
    diff = sub.add_parser("diff", help="markdown diff of changed .qgs/.qml files")
    diff.add_argument("--base", required=True, help="PR base branch name")
    args = parser.parse_args(argv)

    if args.cmd == "emit":
        data = sys.stdin.buffer.read() if args.file == "-" else open(args.file, "rb").read()
        sys.stdout.write(simplified(data))
    else:
        sys.stdout.write(build_diff(args.base))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
