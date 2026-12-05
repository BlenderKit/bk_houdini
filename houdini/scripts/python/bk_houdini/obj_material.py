"""Basic OBJ materials from the shared exporter's USD Preview Surface fallback."""

import logging
import math
from pathlib import Path

import hou
from pxr import Sdf, Tf, Usd, UsdGeom, UsdShade

from .import_usd import _asset_metadata, _label_asset_node, obj_meters_per_unit

log = logging.getLogger(__name__)
SOLARIS_HELP = "Use Solaris (recommended) for full MaterialX and procedural materials."
PARAMETERS = {
    "diffuseColor": ("basecolor", (0.18, 0.18, 0.18)),
    "emissiveColor": ("emitcolor", (0, 0, 0)),
    "metallic": ("metallic", 0),
    "roughness": ("rough", 0.5),
    "clearcoat": ("coat", 0),
    "clearcoatRoughness": ("coatrough", 0.01),
    "ior": ("ior", 1.5),
    "specular": ("reflect", 0.5),
}


def validate_target(target, expected_session_id=None):
    if (
        not isinstance(target, hou.ObjNode)
        or target.childTypeCategory() != hou.sopNodeTypeCategory()
        or not isinstance(target.displayNode(), hou.SopNode)
        or (
            expected_session_id is not None
            and target.sessionId() != expected_session_id
        )
    ):
        raise ValueError(
            "The material target no longer exists or is not a Geometry OBJ."
        )
    parm = target.parm("shop_materialpath")
    if parm is None or parm.isLocked() or not target.isEditable():
        raise ValueError(f"The material assignment on {target.path()} is not editable.")
    return parm


def _sources(target):
    display = target.displayNode()
    return tuple(dict.fromkeys((display, target.renderNode() or display)))


def _packed(sop):
    return any(
        "packedfulltransform" in prim.intrinsicNames()
        for prim in sop.geometry().prims()
    )


def requires_unpack(target):
    validate_target(target)
    return any(_packed(sop) for sop in _sources(target))


def _preview_material(stage):
    bound = {}
    for prim in stage.Traverse():
        if prim.IsA(UsdGeom.Gprim) or prim.IsA(UsdGeom.Subset):
            material, _ = UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial()
            if material:
                bound[material.GetPath()] = material
    materials = list(bound.values()) or [
        UsdShade.Material(prim)
        for prim in stage.Traverse()
        if prim.IsA(UsdShade.Material)
    ]
    if len(materials) != 1:
        raise ValueError(
            f"Expected one material on the exported preview; found {len(materials)}. "
            + SOLARIS_HELP
        )
    return _surface_shader(materials[0])


def _surface_shader(material):
    shader, output, _ = material.ComputeSurfaceSource()
    if (
        not shader
        or shader.GetIdAttr().Get() != "UsdPreviewSurface"
        or output != "surface"
    ):
        raise ValueError(
            "This material has no USD Preview Surface fallback. " + SOLARIS_HELP
        )
    displacement, _, _ = material.ComputeDisplacementSource()
    if displacement and displacement.GetPath() != shader.GetPath():
        raise ValueError(
            "Separate displacement shader networks are not supported in OBJ. "
            + SOLARIS_HELP
        )
    return shader


def _resolve(port, visited=()):
    path = port.GetAttr().GetPath()
    if path in visited:
        raise ValueError(f"Cyclic material connection at {path}. " + SOLARIS_HELP)
    sources, invalid = port.GetConnectedSources()
    if invalid or len(sources) > 1:
        raise ValueError(
            f"Invalid or ambiguous material connection at {path}. " + SOLARIS_HELP
        )
    if not sources:
        return port
    source = sources[0]
    if (
        source.sourceType == UsdShade.AttributeType.Output
        and source.source.GetPrim().IsA(UsdShade.Shader)
    ):
        return UsdShade.Shader(source.source.GetPrim()), str(source.sourceName)
    connected = (
        source.source.GetInput(source.sourceName)
        if source.sourceType == UsdShade.AttributeType.Input
        else source.source.GetOutput(source.sourceName)
    )
    if not connected:
        raise ValueError(f"Missing material connection at {path}. " + SOLARIS_HELP)
    return _resolve(connected, visited + (path,))


def _texture_path(value, port):
    path = value.resolvedPath
    if not path:
        stack = port.GetAttr().GetPropertyStack()
        if not stack:
            raise ValueError(f"Texture has no source layer: {value.path}")
        path = Sdf.ComputeAssetPathRelativeToLayer(stack[0].layer, value.path)
    file = Path(path).expanduser()
    exists = (
        any(file.parent.glob(file.name.replace("<UDIM>", "[0-9][0-9][0-9][0-9]")))
        if "<UDIM>" in file.name
        else file.is_file()
    )
    if not exists:
        raise FileNotFoundError(f"Material texture not found: {file}")
    return str(file.resolve())


def _value(shader, name, default):
    port = shader.GetInput(name)
    if not port:
        return default
    resolved = _resolve(port)
    if isinstance(resolved, tuple):
        raise ValueError(  # noqa: TRY004
            f"Unsupported OBJ connection at {port.GetAttr().GetPath()}. " + SOLARIS_HELP
        )
    value = resolved.Get()
    if value is None:
        raise ValueError(f"Material input has no value: {resolved.GetAttr().GetPath()}")
    return value


def _numeric(value, size):
    values = (value,) if isinstance(value, (int, float)) else tuple(value)
    if len(values) != size or any(
        not isinstance(item, (int, float)) or not math.isfinite(item) for item in values
    ):
        raise ValueError(f"Invalid OBJ material value: {value}")
    return values


def _uv_transform(texture):
    port = texture.GetInput("st")
    if not port:
        raise ValueError("Texture has no UV coordinates. " + SOLARIS_HELP)
    resolved = _resolve(port)
    transform = ((0, 0), 0, (1, 1))
    if (
        isinstance(resolved, tuple)
        and resolved[0].GetIdAttr().Get() == "UsdTransform2d"
    ):
        shader, output = resolved
        if output != "result":
            raise ValueError("Unsupported UV transform output. " + SOLARIS_HELP)
        transform = (
            _numeric(_value(shader, "translation", (0, 0)), 2),
            _numeric(_value(shader, "rotation", 0), 1)[0],
            _numeric(_value(shader, "scale", (1, 1)), 2),
        )
        port = shader.GetInput("in")
        resolved = _resolve(port) if port else None
    if (
        not isinstance(resolved, tuple)
        or resolved[0].GetIdAttr().Get() != "UsdPrimvarReader_float2"
        or resolved[1] != "result"
        or _value(resolved[0], "varname", "") not in {"st", "uv"}
    ):
        raise ValueError(
            "OBJ materials require the standard st/uv UV set. " + SOLARIS_HELP
        )
    return transform


def _texture(node, parameter, shader, output, *, normal=False, units=1.0):
    if shader.GetIdAttr().Get() != "UsdUVTexture":
        raise ValueError(
            f"Unsupported OBJ shader: {shader.GetIdAttr().Get()}. " + SOLARIS_HELP
        )
    file_input = shader.GetInput("file")
    if not file_input:
        raise ValueError("Texture has no file input. " + SOLARIS_HELP)
    file_port = _resolve(file_input)
    if isinstance(file_port, tuple) or not isinstance(file_port.Get(), Sdf.AssetPath):
        raise ValueError("Texture requires a constant file path. " + SOLARIS_HELP)  # noqa: TRY004
    path = _texture_path(file_port.Get(), file_port)
    scale = _numeric(_value(shader, "scale", (1, 1, 1, 1)), 4)
    bias = _numeric(_value(shader, "bias", (0, 0, 0, 0)), 4)
    if normal and output == "rgb":
        encodings = {
            ((2, 2, 2), (-1, -1, -1)): ("0", False),
            ((2, -2, 2), (-1, 1, -1)): ("0", True),
            ((1, 1, 1), (0, 0, 0)): ("1", False),
        }
        encoding = (scale[:3], bias[:3])
        if encoding not in encodings:
            raise ValueError("Unsupported normal texture scale/bias. " + SOLARIS_HELP)
        space, flip_y = encodings[encoding]
        node.parm("baseBumpAndNormal_enable").set(True)
        node.parm("baseBumpAndNormal_type").set("normal")
        node.parm("baseNormal_space").set(space)
        node.parm("baseNormal_flipY").set(flip_y)
        parameter, file_name, wrap_name, color_name = (
            "baseNormal",
            "texture",
            "wrap",
            "colorspace",
        )
    elif parameter == "dispTex":
        if output not in {"r", "g", "b"}:
            raise ValueError("Height maps require an RGB channel. " + SOLARIS_HELP)
        channel = {"r": 0, "g": 1, "b": 2}[output]
        factor, offset = scale[channel], bias[channel]
        if factor == 0 and offset != 0:
            raise ValueError(
                "Constant biased height maps require Solaris. " + SOLARIS_HELP
            )
        node.parm("dispTex_enable").set(factor != 0)
        node.parm("dispTex_type").set("disp")
        node.parm("dispTex_channel").set(str(channel + 1))
        node.parm("dispTex_scale").set(_numeric(factor * units, 1)[0])
        # Houdini applies (texture + offset) * scale; USD applies texture * scale + bias.
        node.parm("dispTex_offset").set(
            _numeric(offset / factor if factor else 0, 1)[0]
        )
        file_name, wrap_name, color_name = "texture", "wrap", "colorSpace"
    else:
        if scale != (1, 1, 1, 1) or bias != (0, 0, 0, 0):
            raise ValueError(
                "Texture scale/bias is not supported in basic OBJ materials. "
                + SOLARIS_HELP
            )
        node.parm(parameter + "_useTexture").set(True)
        if output == "rgb" and parameter in {"basecolor", "emitcolor"}:
            node.parmTuple(parameter).set((1, 1, 1))
        elif output in {"r", "g", "b"} and node.parm(parameter + "_monoChannel"):
            node.parm(parameter + "_monoChannel").set(
                {"r": "1", "g": "2", "b": "3"}[output]
            )
            node.parm(parameter).set(1)
        else:
            raise ValueError(
                f"Unsupported texture channel for {parameter}: {output}. "
                + SOLARIS_HELP
            )
        file_name, wrap_name, color_name = "texture", "textureWrap", "textureColorSpace"
    wrap_s = _value(shader, "wrapS", "repeat")
    wrap_t = _value(shader, "wrapT", "repeat")
    wraps = {"repeat": "repeat", "clamp": "streak", "black": "decal"}
    if wrap_s != wrap_t or wrap_s not in wraps:
        raise ValueError(
            "Unsupported texture wrapping in basic OBJ materials. " + SOLARIS_HELP
        )
    color = _value(shader, "sourceColorSpace", "auto")
    if color not in {"auto", "sRGB", "raw"}:
        raise ValueError(f"Unsupported texture color space: {color}. " + SOLARIS_HELP)
    node.parm(f"{parameter}_{file_name}").set(path)
    node.parm(f"{parameter}_{wrap_name}").set(wraps[wrap_s])
    node.parm(f"{parameter}_{color_name}").set(color)
    return _uv_transform(shader)


def _build_material(node, shader, units):
    supported = set(PARAMETERS) | {
        "normal",
        "opacity",
        "opacityThreshold",
        "useSpecularWorkflow",
        "specularColor",
        "displacement",
        "occlusion",
    }
    if any(str(port.GetBaseName()) not in supported for port in shader.GetInputs()):
        raise ValueError(
            "Unsupported USD Preview input in basic OBJ materials. " + SOLARIS_HELP
        )
    if _value(shader, "useSpecularWorkflow", 0) != 0:
        raise ValueError(
            "Specular workflow is not supported in basic OBJ materials. " + SOLARIS_HELP
        )
    if _value(shader, "occlusion", 1) != 1:
        raise ValueError("AO networks require Solaris. " + SOLARIS_HELP)
    node.parm("basecolor_usePointColor").set(False)
    node.parm("basecolor_usePackedColor").set(False)
    node.parm("emitint").set(1)
    transform = None
    diffuse_texture = None
    for name, (parameter, default) in PARAMETERS.items():
        port = shader.GetInput(name)
        resolved = _resolve(port) if port else None
        if isinstance(resolved, tuple):
            if name == "specular":
                raise ValueError(
                    "Specular-level textures require Solaris. " + SOLARIS_HELP
                )
            texture, output = resolved
            uv = _texture(node, parameter, texture, output)
            if transform is not None and uv != transform:
                raise ValueError(
                    "Different per-texture UV transforms require Solaris. "
                    + SOLARIS_HELP
                )
            transform = uv
            if name == "diffuseColor":
                diffuse_texture = texture.GetPath()
        else:
            value = _value(shader, name, default)
            values = _numeric(value, len(node.parmTuple(parameter)))
            if name == "specular":
                # Blender's 0.5 specular level corresponds to full Fresnel reflectivity.
                values = (values[0] * 2,)
            node.parmTuple(parameter).set(values)
    opacity = shader.GetInput("opacity")
    resolved = _resolve(opacity) if opacity else None
    if isinstance(resolved, tuple):
        texture, output = resolved
        if texture.GetPath() != diffuse_texture or output != "a":
            raise ValueError(
                "OBJ opacity textures must use the base-color texture alpha. "
                + SOLARIS_HELP
            )
        node.parm("basecolor_useTextureAlpha").set(True)
    else:
        node.parm("opac").set(_numeric(_value(shader, "opacity", 1), 1)[0])
    threshold = _numeric(_value(shader, "opacityThreshold", 0), 1)[0]
    node.parm("alphablendmode").set("mask" if threshold > 0 else "blend")
    node.parm("alphacutoff").set(threshold)
    normal = shader.GetInput("normal")
    resolved = _resolve(normal) if normal else None
    if isinstance(resolved, tuple):
        uv = _texture(node, "normal", *resolved, normal=True)
        if transform is not None and uv != transform:
            raise ValueError(
                "Different per-texture UV transforms require Solaris. " + SOLARIS_HELP
            )
        transform = uv
    elif normal and tuple(_numeric(_value(shader, "normal", (0, 0, 1)), 3)) not in {
        (0, 0, 1),
        (0, 0, 0),
    }:
        raise ValueError(
            "Constant tangent-space normals require Solaris. " + SOLARIS_HELP
        )
    displacement = shader.GetInput("displacement")
    resolved = _resolve(displacement) if displacement else None
    if isinstance(resolved, tuple):
        uv = _texture(node, "dispTex", *resolved, units=units)
        if transform is not None and uv != transform:
            raise ValueError(
                "Different per-texture UV transforms require Solaris. " + SOLARIS_HELP
            )
        transform = uv
    elif _numeric(_value(shader, "displacement", 0), 1)[0] != 0:
        raise ValueError("Constant displacement requires Solaris. " + SOLARIS_HELP)
    if transform is not None:
        translation, rotation, scale = transform
        node.parmTuple("uvtrans").set(translation)
        node.parm("uvrot").set(rotation)
        node.parmTuple("uvscale").set(scale)
    return transform is not None


def _material_source(path):
    usd_path = Path(path).expanduser().resolve()
    if not usd_path.is_file():
        raise FileNotFoundError(f"USD file not found: {usd_path}")
    try:
        stage = Usd.Stage.Open(str(usd_path))
    except Tf.ErrorException as exc:
        raise ValueError(f"Could not open material USD: {usd_path}\n{exc}") from exc
    if stage is None:
        raise ValueError(f"Could not open material USD: {usd_path}")
    source_units, target_units = (
        UsdGeom.GetStageMetersPerUnit(stage),
        obj_meters_per_unit(),
    )
    if any(
        not math.isfinite(value) or value <= 0 for value in (source_units, target_units)
    ):
        raise ValueError("Material displacement requires positive scene unit lengths.")
    return usd_path, stage, source_units / target_units


def _validate_uv(geometry):
    uv = geometry.findVertexAttrib("uv") or geometry.findPointAttrib("uv")
    if uv is None or uv.dataType() != hou.attribData.Float or uv.size() not in (2, 3):
        raise ValueError(
            "This textured OBJ material needs a uv attribute. Add UVs first. "
            + SOLARIS_HELP
        )


def assign_material(
    path, target, *, asset=None, expected_session_id=None, allow_unpack=False
):
    """Assign a native Principled Shader, explicitly unpacking only with consent."""
    parm = validate_target(target, expected_session_id)
    display, render = target.displayNode(), target.renderNode()
    sources = _sources(target)
    packed = {sop: _packed(sop) for sop in sources}
    if any(packed.values()) and not allow_unpack:
        raise ValueError(
            "This OBJ contains packed geometry. Confirm Unpack and Assign before downloading."
        )
    usd_path, stage, units = _material_source(path)
    shader = _preview_material(stage)
    metadata = _asset_metadata(usd_path, asset)
    name = Tf.MakeValidIdentifier("blendkit_" + metadata["blendkit.asset_name"])
    parent = hou.node("/mat")
    if parent is None:
        raise RuntimeError("The /mat material network is not available.")
    previous_keys = parm.keyframes()
    previous_value = parm.unexpandedString() if not previous_keys else None
    changed = False
    container = parent.createNode("principledshader::2.0", name)
    created = []
    try:
        textured = _build_material(container, shader, units)
        _label_asset_node(container, metadata)
        container.setComment(
            metadata["blendkit.asset_name"]
            + "\nOBJ basic USD Preview Surface; Solaris recommended."
        )
        container.moveToGoodPosition()
        assignments = {}
        for sop in sources:
            source = sop
            if packed[sop]:
                source = target.createNode("unpack", name + "_unpack")
                created.append(source)
                source.setInput(0, sop)
                source.parm("limit_iterations").set(False)
                source.parm("convertpolysoup").set(True)
                _label_asset_node(source, metadata)
            geometry = source.geometry()
            if textured:
                _validate_uv(geometry)
            assignment = target.createNode("material", name + "_assign")
            created.append(assignment)
            assignment.setInput(0, source)
            assignment.parm("shop_materialpath1").set(container.path())
            _label_asset_node(assignment, metadata)
            assignment.moveToGoodPosition()
            assignments[sop] = assignment
        changed = True
        parm.deleteAllKeyframes()
        parm.set(container.path(), follow_parm_reference=False)
        assignments[display].setDisplayFlag(True)
        assignments[render or display].setRenderFlag(True)
        return container
    except Exception:
        try:
            if changed:
                parm.deleteAllKeyframes()
                if previous_keys:
                    parm.setKeyframes(previous_keys)
                else:
                    parm.set(previous_value, follow_parm_reference=False)
        finally:
            for node in reversed(created):
                node.destroy()
            display.setDisplayFlag(True)
            if render is not None:
                render.setRenderFlag(True)
            container.destroy()
        raise


def _original_source(target, expected_session_id=None):
    parm = validate_target(target, expected_session_id)
    path = target.userData("blendkit.source_usd")
    if not path:
        raise ValueError("Select an imported Blendkit Geometry OBJ with a source USD.")
    if not Path(path).is_file():
        raise FileNotFoundError(f"Original USD file not found: {path}")
    return parm, path


def restore_original_materials(
    target, *, expected_session_id=None, allow_unpack=False, allow_unbound=False
):
    """Restore original per-part bindings, reporting unsupported basic materials."""
    parm, path = _original_source(target, expected_session_id)
    usd_path, stage, units = _material_source(path)
    display, render = target.displayNode(), target.renderNode()
    sources = _sources(target)
    packed = {sop: _packed(sop) for sop in sources}
    if any(packed.values()) and not allow_unpack:
        raise ValueError("Confirm Unpack and Restore before restoring OBJ materials.")
    parent = hou.node("/mat")
    if parent is None:
        raise RuntimeError("The /mat material network is not available.")
    metadata = {
        key: target.userData(key) or value
        for key, value in _asset_metadata(usd_path, None).items()
    }
    name = Tf.MakeValidIdentifier("blendkit_" + metadata["blendkit.asset_name"])
    previous_keys = parm.keyframes()
    previous_value = parm.unexpandedString() if not previous_keys else None
    previous_material = parm.evalAsString()
    created, materials, unsupported = [], {}, {}
    changed = False
    try:
        geometry_sources, bindings = {}, {}
        for sop in sources:
            source = sop
            if packed[sop]:
                source = target.createNode("unpack", name + "_original_unpack")
                created.append(source)
                source.setInput(0, sop)
                source.parm("limit_iterations").set(False)
                source.parm("convertpolysoup").set(True)
                _label_asset_node(source, metadata)
            geometry = source.geometry()
            provenance = geometry.findPrimAttrib("usdmaterialpath")
            if provenance is None and allow_unbound:
                paths = set()
            elif (
                provenance is None
                or provenance.dataType() != hou.attribData.String
                or provenance.size() != 1
            ):
                raise ValueError(
                    f"{sop.path()} has no original USD material provenance "
                    "(usdmaterialpath). Keep that attribute when editing geometry."
                )
            else:
                paths = set(geometry.primStringAttribValues("usdmaterialpath")) - {""}
            for material_path in paths:
                prim = stage.GetPrimAtPath(material_path)
                if not prim or not prim.IsA(UsdShade.Material):
                    raise ValueError(
                        f"Original material {material_path} was not found in {usd_path}."
                    )
            geometry_sources[sop], bindings[sop] = source, paths
        all_paths = set().union(*bindings.values())
        for material_path in sorted(all_paths):
            material = UsdShade.Material(stage.GetPrimAtPath(material_path))
            container = parent.createNode(
                "principledshader::2.0",
                name + "_" + Tf.MakeValidIdentifier(material.GetPrim().GetName()),
            )
            materials[material_path] = container
            try:
                textured = _build_material(container, _surface_shader(material), units)
            except (ValueError, FileNotFoundError) as exc:
                container.destroy()
                del materials[material_path]
                unsupported[material_path] = str(exc)
                continue
            if textured:
                for sop in sources:
                    if material_path in bindings[sop]:
                        _validate_uv(geometry_sources[sop].geometry())
            _label_asset_node(container, metadata)
            container.setUserData("blendkit.usd_material_path", material_path)
            container.setComment(
                metadata["blendkit.asset_name"]
                + "\n"
                + material_path
                + "\nOBJ basic USD Preview Surface; Solaris recommended."
            )
            container.moveToGoodPosition()
        if not materials and not allow_unbound:
            details = "\n".join(
                f"{path}: {reason}" for path, reason in unsupported.items()
            )
            raise ValueError(
                "No original materials could be restored in OBJ. "
                + (details or "The geometry has no bound original materials.")
                + "\n"
                + SOLARIS_HELP
            )
        assignments = {}
        for sop, source in geometry_sources.items():
            prepare = target.createNode("attribwrangle", name + "_original_bindings")
            created.append(prepare)
            prepare.setInput(0, source)
            prepare.parm("class").set(1)
            prepare.addSpareParmTuple(
                hou.StringParmTemplate("fallback_material", "Previous OBJ Material", 1)
            )
            prepare.parm("fallback_material").set(previous_material)
            # Preserve the effective OBJ fallback on unsupported parts before clearing it.
            prepare.parm("snippet").set(
                'if (s@shop_materialpath == "") '
                's@shop_materialpath = chs("fallback_material");\n'
                'if (s@usdmaterialpath == "") s@shop_materialpath = "";'
            )
            _label_asset_node(prepare, metadata)
            assignment = target.createNode("material", name + "_original_materials")
            created.append(assignment)
            assignment.setInput(0, prepare)
            paths = sorted(bindings[sop] & materials.keys())
            assignment.parm("num_materials").set(len(paths))
            for index, material_path in enumerate(paths, 1):
                assignment.parm(f"group{index}").set(
                    f'@usdmaterialpath="{material_path}"'
                )
                assignment.parm(f"shop_materialpath{index}").set(
                    materials[material_path].path()
                )
            _label_asset_node(assignment, metadata)
            assignment.geometry()
            if assignment.errors():
                raise RuntimeError("\n".join(assignment.errors()))
            assignment.moveToGoodPosition()
            assignments[sop] = assignment
        changed = True
        parm.deleteAllKeyframes()
        parm.set("", follow_parm_reference=False)
        assignments[display].setDisplayFlag(True)
        assignments[render or display].setRenderFlag(True)
        return materials, unsupported
    except Exception:
        try:
            if changed:
                parm.deleteAllKeyframes()
                if previous_keys:
                    parm.setKeyframes(previous_keys)
                else:
                    parm.set(previous_value, follow_parm_reference=False)
        finally:
            for node in reversed(created):
                node.destroy()
            display.setDisplayFlag(True)
            if render is not None:
                render.setRenderFlag(True)
            for node in materials.values():
                node.destroy()
        raise


def report_unsupported_materials(target, materials, unsupported):
    """Keep partial-restoration diagnostics on the asset and in the log."""
    previous_summary = target.userData("blendkit.obj_material_summary")
    comment = target.comment()
    if previous_summary:
        comment = "\n".join(
            line for line in comment.splitlines() if line != previous_summary
        )
    if not unsupported:
        if previous_summary:
            target.setComment(comment)
            target.destroyUserData("blendkit.obj_material_summary")
            target.destroyUserData("blendkit.obj_material_report")
        return
    summary = (
        f"OBJ materials: {len(materials)} restored, {len(unsupported)} unsupported "
        "(details in log)."
    )
    message = (
        f"{target.path()}: {summary}\n"
        "These materials were not restored; their parts kept their "
        "existing assignments:\n\n"
        + "\n\n".join(f"{path}: {reason}" for path, reason in unsupported.items())
    )
    target.setComment(comment + ("\n" if comment else "") + summary)
    target.setUserData("blendkit.obj_material_summary", summary)
    target.setUserData("blendkit.obj_material_report", message)
    log.warning("%s", message)


def restore_selected_original_materials():
    """Blendkit menu/shelf action for one selected imported Geometry OBJ."""
    try:
        selected = hou.selectedNodes()
        if len(selected) != 1:
            raise ValueError("Select one imported Blendkit Geometry OBJ.")
        target = selected[0]
        _original_source(target)
        path, session_id = target.path(), target.sessionId()
        unpack = requires_unpack(target)
        if (
            unpack
            and hou.ui.displayMessage(
                "Restore the original per-part materials using basic OBJ shaders?\n"
                "Packed USD must be unpacked, which uses more memory. Source nodes "
                "and the downloaded USD are preserved.\n"
                "Unsupported materials keep their current assignments and are reported.\n"
                + SOLARIS_HELP,
                buttons=("Unpack and Restore", "Cancel"),
                default_choice=1,
                close_choice=1,
                title="Restore Original Materials (OBJ Basic)",
            )
            != 0
        ):
            return
        target = hou.node(path)
        with hou.undos.group("Restore Blendkit original OBJ materials"):
            materials, unsupported = restore_original_materials(
                target, expected_session_id=session_id, allow_unpack=unpack
            )
        report_unsupported_materials(target, materials, unsupported)
    except (ValueError, OSError, RuntimeError, hou.Error, Tf.ErrorException) as exc:
        hou.ui.displayMessage(
            str(exc),
            severity=hou.severityType.Error,
            title="Blendkit Original Materials",
        )
