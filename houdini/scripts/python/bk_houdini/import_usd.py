"""Import converted Blendkit USD assets into Solaris or Objects."""

import json
import math
import re
from pathlib import Path

import hou
from pxr import Sdf, Tf, Usd, UsdGeom, UsdLux, UsdShade

from .mtlx_cleanup import clean_asset_materials
from .usd_normals import add_vertex_normals
from .usd_viewport import add_viewport_materials, is_too_large, viewport_material


def _asset_metadata(path, asset):
    from .download import RESOLUTION_BY_PATH

    asset = asset or {}
    name = str(asset.get("name") or asset.get("displayName") or Path(path).stem)
    source = str(Path(path).expanduser().resolve())
    try:
        # Kept so the asset can be re-downloaded (e.g. at another resolution).
        asset_data = json.dumps(asset, separators=(",", ":")) if asset else ""
    except (TypeError, ValueError):
        asset_data = ""
    return {
        "blendkit.asset_name": name,
        "blendkit.asset_base_id": str(asset.get("assetBaseId") or ""),
        "blendkit.asset_id": str(asset.get("id") or ""),
        "blendkit.asset_type": str(asset.get("assetType") or ""),
        "blendkit.source_usd": source,
        "blendkit.resolution": RESOLUTION_BY_PATH.get(source, ""),
        "blendkit.asset_data": asset_data,
    }


def _label_asset_node(node, metadata):
    for key, value in metadata.items():
        if value or key not in {"blendkit.resolution", "blendkit.asset_data"}:
            node.setUserData(key, value)
    node.setComment(metadata["blendkit.asset_name"])
    node.setGenericFlag(hou.nodeFlag.DisplayComment, True)


def _notify_of_lights(node, root, asset):
    """Tell the user when a model brought lights into the stage.

    The Solaris viewport drops its default light once a stage has any light, so
    one weak lamp in a model leaves everything black. The lights are kept: the
    node's comment and a message box only explain what happened. The box waits
    until the import is finished, as it blocks (the status bar is easily missed).
    """
    if (asset or {}).get("assetType") == "scene":
        return
    prim = node.stage().GetPrimAtPath(root)
    count = sum(p.HasAPI(UsdLux.LightAPI) for p in Usd.PrimRange(prim)) if prim else 0
    if not count:
        return
    name = node.userData("blendkit.asset_name")
    lights = "1 light" if count == 1 else f"{count} lights"
    node.setComment(f"{node.comment()}\nContains {lights}")
    if hou.isUIAvailable():
        text = (
            f"{name} contains {lights}.\n\nSolaris turns off its default light when "
            "a scene has lights. If the scene looks too dark, add a light."
        )
        hou.ui.postEventCallback(
            lambda: hou.ui.displayMessage(
                text,
                severity=hou.severityType.Warning,
                title="BlendKit - Model With Lights",
            )
        )


def _reference_usd(path, parent=None, source_prim="", *, asset=None, input_node=None):
    """Create a reference branch without changing the displayed scene."""
    usd_path = Path(path).expanduser().resolve()
    if not usd_path.is_file():
        raise FileNotFoundError(f"USD file not found: {usd_path}")
    if usd_path.suffix.lower() not in {".usd", ".usda", ".usdc"}:
        raise ValueError(f"Not a USD file: {usd_path}")
    clean_asset_materials(usd_path)
    add_vertex_normals(usd_path)
    add_viewport_materials(usd_path)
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
    node = stage.createNode("reference", name)
    try:
        _label_asset_node(node, metadata)
        if input_node is not None:
            node.setInput(0, input_node)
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
    except Exception:
        node.destroy()
        raise
    return node


def _merge_asset_branch(parent, previous, branch):
    merge = previous
    while merge is not None:
        if (
            merge.type().name() == "merge"
            and merge.userData("blendkit.role") == "asset_merge"
        ):
            break
        merge = merge.input(0)
    new_merge = merge is None
    index = None
    try:
        if new_merge:
            merge = parent.createNode("merge", "blendkit_assets")
            merge.setUserData("blendkit.role", "asset_merge")
            merge.setComment("Blendkit asset branches")
            if previous is not None:
                merge.setInput(0, previous)
        index = (
            max(
                (connection.inputIndex() for connection in merge.inputConnections()),
                default=-1,
            )
            + 1
        )
        merge.setInput(index, branch)
        if new_merge:
            merge.moveToGoodPosition()
        branch.setPosition(merge.position() + hou.Vector2(index * 4, 2))
        reference = branch.input(0)
        if (
            branch.type().name() == "xform"
            and reference is not None
            and reference.type().name() == "reference"
        ):
            reference.setPosition(branch.position() + hou.Vector2(0, 2))
        output = merge if new_merge else previous
        output.stage()
        if output.errors():
            raise RuntimeError("\n".join(output.errors()))
        output.setDisplayFlag(True)
        branch.setCurrent(True, clear_all_selected=True)
        return output
    except Exception:
        if merge is not None:
            if new_merge:
                merge.destroy()
            elif index is not None:
                merge.setInput(index, None)
        if previous is not None:
            previous.setDisplayFlag(True)
        raise


def _asset_branch_of(previous, prim_path):
    """The asset-merge input whose referenced asset contains ``prim_path``.

    Returns ``(merge, index)``, or None when the prim is not in a Blendkit
    asset branch (for example the user's own geometry).
    """
    merge = previous
    while merge is not None and not (
        merge.type().name() == "merge"
        and merge.userData("blendkit.role") == "asset_merge"
    ):
        merge = merge.input(0)
    if merge is None:
        return None
    for connection in merge.inputConnections():
        top = connection.inputNode()
        while top.input(0) is not None:
            top = top.input(0)
        if top.type().name().split("::")[0] != "reference":
            continue
        root = top.parm("primpath1").eval()
        if prim_path == root or prim_path.startswith(root + "/"):
            return merge, connection.inputIndex()
    return None


def _insert_into_branch(merge, index, first, last):
    """Wire ``first``..``last`` between an asset branch's end and the merge."""
    end = merge.input(index)
    upstream = end
    while upstream is not None:  # make room above the merge
        upstream.move(hou.Vector2(0, 2))
        upstream = upstream.input(0)
    first.setPosition(end.position() - hou.Vector2(0, 1))
    last.setPosition(end.position() - hou.Vector2(0, 2))
    merge.setInput(index, last)
    return end


def import_usd(path: str, parent=None, source_prim="", *, asset=None) -> hou.LopNode:
    """Import an independent USD reference into the shared Solaris asset merge."""
    stage = parent if parent is not None else hou.node("/stage")
    if stage is None:
        raise RuntimeError("The /stage Solaris network is not available.")
    previous = stage.displayNode()
    node = _reference_usd(path, stage, source_prim, asset=asset)
    try:
        _merge_asset_branch(stage, previous, node)
        _notify_of_lights(node, node.parm("primpath1").eval(), asset)
        return node
    except Exception:
        node.destroy()
        if previous is not None:
            previous.setDisplayFlag(True)
        raise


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


def obj_meters_per_unit():
    output, errors = hou.hscript("unitlength")
    match = re.fullmatch(r"Unit Length:\s*([0-9.eE+-]+)\s+meters\s*", output)
    if errors or match is None:
        raise RuntimeError(f"Could not read Houdini scene units: {errors or output}")
    units = float(match[1])
    if not math.isfinite(units) or units <= 0:
        raise ValueError("Houdini requires a positive scene unit length.")
    return units


def _usd_basis_transform(source, target_up, target_units):
    source_units = UsdGeom.GetStageMetersPerUnit(source)
    if any(
        not math.isfinite(value) or value <= 0 for value in (source_units, target_units)
    ):
        raise ValueError("USD placement requires positive metersPerUnit.")
    axis = hou.Matrix4(1)
    source_up = UsdGeom.GetStageUpAxis(source)
    if source_up != target_up:
        axis = hou.Vector3(
            (0, 0, 1) if source_up == "Z" else (0, 1, 0)
        ).matrixToRotateTo(hou.Vector3((0, 0, 1) if target_up == "Z" else (0, 1, 0)))
    scale = source_units / target_units
    return axis * hou.hmath.buildScale(scale, scale, scale)


def place_obj_usd(
    path,
    parent=None,
    position=(0, 0, 0),
    normal=(0, 1, 0),
    yaw=0.0,
    *,
    asset=None,
    restore_materials=None,
):
    """Import an OBJ asset, restoring original materials according to preferences."""
    parent = parent if parent is not None else hou.node("/obj")
    if parent is None or parent.childTypeCategory() != hou.objNodeTypeCategory():
        raise ValueError("OBJ import requires an Objects (/obj) network.")
    usd_path = Path(path).expanduser().resolve()
    if not usd_path.is_file():
        raise FileNotFoundError(f"USD file not found: {usd_path}")
    if usd_path.suffix.lower() not in {".usd", ".usda", ".usdc"}:
        raise ValueError(f"Not a USD file: {usd_path}")
    clean_asset_materials(usd_path)
    add_vertex_normals(usd_path)
    try:
        source = Usd.Stage.Open(str(usd_path))
    except Tf.ErrorException as exc:
        raise ValueError(f"Could not open USD file: {usd_path}\n{exc}") from exc
    if source is None:
        raise ValueError(f"Could not open USD file: {usd_path}")
    if asset and asset.get("assetType") == "material":
        raise ValueError("Standalone material assignment requires Solaris (/stage).")
    basis = _usd_basis_transform(source, "Y", obj_meters_per_unit())
    transform = placement_transform(position, normal, yaw)
    metadata = _asset_metadata(usd_path, asset)
    name = Tf.MakeValidIdentifier("blendkit_" + metadata["blendkit.asset_name"])
    if restore_materials is None:
        from . import settings

        restore_materials = settings.load().obj_unpack_original_materials
    obj = parent.createNode("geo", name, run_init_scripts=False)
    original_materials = {}
    try:
        usd = obj.createNode("usdimport", "usd_import")
        usd.parm("filepath1").set(str(usd_path))
        usd.parm("pivot").set(0)
        normalized = obj.createNode("xform", "axis_units")
        normalized.setInput(0, usd)
        normalized.parmTuple("t").set(basis.extractTranslates())
        normalized.parmTuple("r").set(basis.extractRotates())
        normalized.parmTuple("s").set(basis.extractScales())
        geometry = normalized.geometry()
        if normalized.errors():
            raise RuntimeError("\n".join(normalized.errors()))
        if not geometry.prims():
            raise ValueError("The converted USD contains no importable geometry.")
        normalized.setDisplayFlag(True)
        normalized.setRenderFlag(True)
        obj.setWorldTransform(transform)
        for node in (obj, usd, normalized):
            _label_asset_node(node, metadata)
        if restore_materials:
            from . import obj_material

            original_materials, unsupported = obj_material.restore_original_materials(
                obj, allow_unpack=True, allow_unbound=True
            )
        obj.layoutChildren()
        obj.moveToGoodPosition()
        obj.setDisplayFlag(True)
        obj.setCurrent(True, clear_all_selected=True)
        if restore_materials:
            obj_material.report_unsupported_materials(
                obj, original_materials, unsupported
            )
        return obj
    except Exception:
        obj.destroy()
        for node in original_materials.values():
            node.destroy()
        raise


def _assign_viewport_material(reference, assign, path, source_prim):
    """Also assign the copy of the material that the viewport shows on large meshes."""
    copy = viewport_material(path, source_prim)
    root = assign.parm("matspecpath1").eval()
    if copy:
        root += "_viewport"
        reference.parm("num_files").set(2)
        reference.parm("primpath2").set(root)
        reference.parm("filepath2").set(reference.parm("filepath1").eval())
        reference.parm("filerefprim2").set("")
        reference.parm("filerefprimpath2").set(copy)
    assign.parm("nummaterials").set(2)
    assign.parm("primpattern2").set(assign.parm("primpattern1").eval())
    assign.parm("matspecpath2").set(root)
    assign.parm("bindpurpose2").set("preview")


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
    # A material for a Blendkit asset joins that asset's branch before the
    # merge; other targets get it after the current display node.
    branch = _asset_branch_of(previous, material_target) if material_target else None
    if branch is not None:
        material_input = branch[0].input(branch[1])
    else:
        material_input = previous
    created = []
    rewired = None
    try:
        node = _reference_usd(
            path,
            parent=parent,
            source_prim=source_prim,
            asset=asset,
            input_node=material_input if material_target else None,
        )
        created.append(node)
        root = node.parm("primpath1").eval()
        target_stage = previous.stage() if previous is not None else node.stage()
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
            if is_too_large(target_stage.GetPrimAtPath(material_target)):
                _assign_viewport_material(node, result, path, source_prim)
        else:
            transform = _usd_basis_transform(
                source,
                UsdGeom.GetStageUpAxis(target_stage),
                UsdGeom.GetStageMetersPerUnit(target_stage),
            ) * placement_transform(position, normal, yaw)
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
        if material_target and branch is not None:
            merge, index = branch
            rewired = _insert_into_branch(merge, index, node, result)
            output = previous
            output.stage()
            if output.errors():
                raise RuntimeError("\n".join(output.errors()))
            output.setDisplayFlag(True)
            result.setCurrent(True, clear_all_selected=True)
        elif material_target:
            result.moveToGoodPosition()
            result.setDisplayFlag(True)
            result.setCurrent(True, clear_all_selected=True)
        else:
            result.moveToGoodPosition()
            _merge_asset_branch(parent, previous, result)
            _notify_of_lights(result, root, asset)
        return result
    except Exception:
        if rewired is not None:
            branch[0].setInput(branch[1], rewired)
        for node in reversed(created):
            node.destroy()
        if previous is not None:
            previous.setDisplayFlag(True)
        raise


def choose_and_import(context="solaris") -> None:
    """Prompt for a USD file from a Houdini shelf tool."""
    path = hou.ui.selectFile(
        title="Import Blendkit USD in Solaris (Recommended)"
        if context == "solaris"
        else "Import Blendkit USD in OBJ (Basic)",
        file_type=hou.fileType.Any,
        pattern="*.usd *.usda *.usdc",
    )
    if not path:
        return
    try:
        if context not in {"solaris", "obj"}:
            raise ValueError("Import context must be 'solaris' or 'obj'.")
        expanded_path = hou.text.expandString(path)
        viewer = hou.ui.curDesktop().paneTabOfType(hou.paneTabType.SceneViewer)
        parent = viewer.pwd() if viewer else None
        category = (
            hou.lopNodeTypeCategory()
            if context == "solaris"
            else hou.objNodeTypeCategory()
        )
        if parent is None or parent.childTypeCategory() != category:
            parent = hou.node("/stage" if context == "solaris" else "/obj")
        if context == "obj":
            place_obj_usd(expanded_path, parent)
        else:
            import_usd(expanded_path, parent=parent)
    except (OSError, ValueError, RuntimeError, hou.Error) as exc:
        hou.ui.displayMessage(str(exc), severity=hou.severityType.Error)
