"""Reference a converted Blendkit USD asset in Solaris."""

from pathlib import Path

import hou
from pxr import Sdf, Tf, Usd, UsdGeom, UsdShade


def _asset_metadata(path, asset):
    asset = asset or {}
    name = str(asset.get("name") or asset.get("displayName") or Path(path).stem)
    return {
        "blendkit.asset_name": name,
        "blendkit.asset_base_id": str(asset.get("assetBaseId") or ""),
        "blendkit.asset_id": str(asset.get("id") or ""),
        "blendkit.asset_type": str(asset.get("assetType") or ""),
        "blendkit.source_usd": str(Path(path).expanduser().resolve()),
    }


def _label_asset_node(node, metadata):
    for key, value in metadata.items():
        node.setUserData(key, value)
    node.setComment(metadata["blendkit.asset_name"])
    node.setGenericFlag(hou.nodeFlag.DisplayComment, True)


def import_usd(path: str, parent=None, source_prim="", *, asset=None) -> hou.LopNode:
    """Append a USD reference to the displayed Solaris network."""
    usd_path = Path(path).expanduser().resolve()
    if not usd_path.is_file():
        raise FileNotFoundError(f"USD file not found: {usd_path}")
    if usd_path.suffix.lower() not in {".usd", ".usda", ".usdc"}:
        raise ValueError(f"Not a USD file: {usd_path}")
    try:
        layer = Sdf.Layer.FindOrOpen(str(usd_path))
    except Tf.ErrorException as exc:
        raise ValueError(f"Could not open USD file: {usd_path}\n{exc}") from exc
    if layer is None:
        raise ValueError(f"Could not open USD file: {usd_path}")

    stage = parent if parent is not None else hou.node("/stage")
    if stage is None:
        raise RuntimeError("The /stage Solaris network is not available.")

    metadata = _asset_metadata(usd_path, asset)
    name = Tf.MakeValidIdentifier("blendkit_" + metadata["blendkit.asset_name"])
    previous = stage.displayNode()
    node = stage.createNode("reference", name)
    try:
        _label_asset_node(node, metadata)
        if previous is not None:
            node.setInput(0, previous)
        node.parm("primpath1").set(f"/Blendkit/{node.name()}")
        node.parm("filepath1").set(str(usd_path))
        if source_prim:
            node.parm("filerefprim1").set("")
            node.parm("filerefprimpath1").set(source_prim)
        node.stage()
        errors = node.errors()
        if errors:
            raise RuntimeError("\n".join(errors))
        node.moveToGoodPosition()
        node.setDisplayFlag(True)
        node.setCurrent(True, clear_all_selected=True)
    except Exception:
        node.destroy()
        raise
    return node


def placement_transform(position, normal, yaw=0.0):
    up = hou.Vector3(0, 1, 0)
    direction = hou.Vector3(normal)
    if direction.length() < 1e-8:
        raise ValueError("Placement requires a non-zero surface normal.")
    return (
        hou.hmath.buildRotate(0, yaw, 0)
        * up.matrixToRotateTo(direction.normalized())
        * hou.hmath.buildTranslate(position)
    )


def place_usd(
    path,
    parent,
    position=(0, 0, 0),
    normal=(0, 1, 0),
    yaw=0.0,
    material_target="",
    *,
    asset=None,
):
    """Reference and transform an asset, or bind its material to a picked USD prim."""
    try:
        source = Usd.Stage.Open(str(path))
    except Tf.ErrorException as exc:
        raise ValueError(f"Could not open USD file: {path}\n{exc}") from exc
    if source is None:
        raise ValueError(f"Could not open USD file: {path}")
    source_prim = ""
    if material_target:
        materials = [prim for prim in source.Traverse() if prim.IsA(UsdShade.Material)]
        if not materials:
            raise ValueError("The exported asset contains no USD material.")
        source_prim = str(materials[0].GetPath())

    previous = parent.displayNode()
    created = []
    try:
        node = import_usd(path, parent=parent, source_prim=source_prim, asset=asset)
        created.append(node)
        root = node.parm("primpath1").eval()
        target_stage = node.stage()
        if material_target:
            if not target_stage.GetPrimAtPath(material_target):
                raise ValueError(
                    f"Placement target no longer exists: {material_target}"
                )
            result = parent.createNode("assignmaterial", node.name() + "_material")
            created.append(result)
            result.setInput(0, node)
            result.parm("primpattern1").set(material_target)
            result.parm("matspecpath1").set(root)
        else:
            axis = hou.Matrix4(1)
            if UsdGeom.GetStageUpAxis(source) != UsdGeom.GetStageUpAxis(target_stage):
                source_up = (
                    (0, 0, 1) if UsdGeom.GetStageUpAxis(source) == "Z" else (0, 1, 0)
                )
                target_up = (
                    (0, 0, 1)
                    if UsdGeom.GetStageUpAxis(target_stage) == "Z"
                    else (0, 1, 0)
                )
                axis = hou.Vector3(source_up).matrixToRotateTo(hou.Vector3(target_up))
            scale = UsdGeom.GetStageMetersPerUnit(
                source
            ) / UsdGeom.GetStageMetersPerUnit(target_stage)
            transform = (
                axis
                * hou.hmath.buildScale(scale, scale, scale)
                * placement_transform(position, normal, yaw)
            )
            result = parent.createNode("xform", node.name() + "_placement")
            created.append(result)
            result.setInput(0, node)
            result.parm("primpattern").set(root)
            result.parmTuple("t").set(transform.extractTranslates())
            result.parmTuple("r").set(transform.extractRotates())
            result.parmTuple("s").set(transform.extractScales())
        _label_asset_node(result, _asset_metadata(path, asset))
        result.stage()
        if result.errors():
            raise RuntimeError("\n".join(result.errors()))
        result.moveToGoodPosition()
        result.setDisplayFlag(True)
        result.setCurrent(True, clear_all_selected=True)
        return result
    except Exception:
        for node in reversed(created):
            node.destroy()
        if previous is not None:
            previous.setDisplayFlag(True)
        raise


def choose_and_import() -> None:
    """Prompt for a USD file from a Houdini shelf tool."""
    path = hou.ui.selectFile(
        title="Import Blendkit USD",
        file_type=hou.fileType.Any,
        pattern="*.usd *.usda *.usdc",
    )
    if not path:
        return
    try:
        import_usd(hou.expandString(path))
    except (OSError, ValueError, RuntimeError, hou.Error) as exc:
        hou.ui.displayMessage(str(exc), severity=hou.severityType.Error)
