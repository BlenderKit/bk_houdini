"""Clean up exported MaterialX files before Houdini loads them."""

import logging
import xml.etree.ElementTree as ET
from pathlib import Path

LOG = logging.getLogger(__name__)

_FLAT = (0.5, 0.5, 1.0)
_CONNECTIONS = ("nodename", "nodegraph", "interfacename", "output")


def _is_flat(value):
    try:
        parts = [float(part) for part in value.split(",")]
    except (AttributeError, ValueError):
        return False
    if len(parts) != 3:
        return False
    # MaterialX treats a zero vector as an untouched normal too.
    return all(abs(a - b) < 1e-4 for a, b in zip(parts, _FLAT)) or not any(parts)


def _is_flat_normal_map(node):
    """A normalmap whose ``in`` is a constant flat normal: no texture feeds it."""
    if node.tag != "normalmap":
        return False
    inputs = [i for i in node.findall("input") if i.get("name") == "in"]
    if not inputs:
        return True
    source = inputs[0]
    if any(source.get(key) for key in _CONNECTIONS):
        return False
    return _is_flat(source.get("value"))


def _drop_flat_normal_maps(root):
    """Remove flat normal maps and the inputs they feed; True when changed.

    Such a node leaves the normal unchanged in Blender, but MaterialX still
    builds it from the tangent frame. Meshes without UVs have no tangents, so
    the result is invalid and the surface renders dark.
    """
    changed = False
    for graph in [root, *root.iter("nodegraph")]:
        for node in list(graph):
            if not _is_flat_normal_map(node):
                continue
            name = node.get("name")
            graph.remove(node)
            changed = True
            for consumer in list(graph):
                for inp in consumer.findall("input"):
                    if inp.get("nodename") == name:
                        consumer.remove(inp)
            if graph is root:
                continue
            # Outputs of the node graph that exposed the normal map.
            for out in [
                o for o in graph.findall("output") if o.get("nodename") == name
            ]:
                graph.remove(out)
                for consumer in root:
                    for inp in consumer.findall("input"):
                        if inp.get("nodegraph") == graph.get("name") and inp.get(
                            "output"
                        ) == out.get("name"):
                            consumer.remove(inp)
    for graph in list(root.findall("nodegraph")):
        if len(graph) == 0:
            root.remove(graph)
    return changed


def clean_mtlx_file(path):
    """Rewrite *path* without flat normal maps; True when the file changed."""
    try:
        tree = ET.parse(path)
    except (OSError, ET.ParseError) as exc:
        LOG.warning("Could not read MaterialX file %s: %s", path, exc)
        return False
    if not _drop_flat_normal_maps(tree.getroot()):
        return False
    ET.indent(tree, "  ")
    try:
        tree.write(path, encoding="utf-8", xml_declaration=True)
    except OSError as exc:
        LOG.warning("Could not rewrite MaterialX file %s: %s", path, exc)
        return False
    LOG.info("Removed flat normal maps from %s", path)
    return True


def clean_asset_materials(usd_path):
    """Clean the MaterialX files exported next to *usd_path*."""
    folder = Path(usd_path).parent / "materials"
    if not folder.is_dir():
        return []
    return [path for path in sorted(folder.glob("*.mtlx")) if clean_mtlx_file(path)]
