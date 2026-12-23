"""Keep large meshes visible in the Houdini viewport.

With a MaterialX material, the Houdini VK viewport (seen in 22.0.466) does not
draw a mesh that has more than 65,536 points, and does not texture one with more
face corners than that when its UVs are stored per corner. UsdPreviewSurface
materials and Karma are fine. Such meshes get a second material binding for the
``preview`` purpose, which the viewport uses: a copy of their material without
the MaterialX outputs and displacement, which the viewport exaggerates there.
Karma keeps using the ``full`` material.
"""

import logging
from pathlib import Path

from pxr import Sdf, Tf, Usd, UsdGeom, UsdShade

LOG = logging.getLogger(__name__)

LAYER_SUFFIX = ".viewport_materials.usda"
MAX_VALUES = 65_535
PREVIEW = UsdShade.Tokens.preview


def is_too_large(prim):
    """Whether the viewport fails to show *prim* with a MaterialX material."""
    if not prim or not prim.IsA(UsdGeom.Mesh):
        return False
    mesh = UsdGeom.Mesh(prim)
    time = Usd.TimeCode.EarliestTime()
    if len(mesh.GetPointsAttr().Get(time) or ()) > MAX_VALUES:
        return True
    if len(mesh.GetFaceVertexIndicesAttr().Get(time) or ()) <= MAX_VALUES:
        return False
    per_corner = UsdGeom.Tokens.faceVarying
    return (
        mesh.GetNormalsAttr().HasAuthoredValue()
        and mesh.GetNormalsInterpolation() == per_corner
    ) or any(
        primvar.GetInterpolation() == per_corner
        for primvar in UsdGeom.PrimvarsAPI(prim).GetPrimvars()
    )


def _copy_path(stage, material):
    """Path of the viewport copy of *material*, whether it exists yet or not."""
    path = material.GetPath()
    copy_path = path.ReplaceName(path.name + "_viewport")
    while prim := stage.GetPrimAtPath(copy_path):
        if path in prim.GetInherits().GetAllDirectInherits():
            break
        copy_path = copy_path.ReplaceName(copy_path.name + "_")
    return copy_path


def _viewport_copy(stage, material):
    """A copy of *material* with only its UsdPreviewSurface, or None without one."""
    surface = material.GetSurfaceOutput()
    if not surface or not surface.HasConnectedSource():
        return None
    materialx = [
        output.GetAttr().GetName()
        for output in material.GetOutputs()
        if output.GetBaseName().startswith("mtlx:")
    ]
    if not materialx:
        return None
    copy = UsdShade.Material.Define(stage, _copy_path(stage, material))
    copy.GetPrim().GetInherits().AddInherit(material.GetPath())
    for name in materialx:
        copy.GetPrim().GetAttribute(name).SetConnections([])
    source, _, _ = copy.ComputeSurfaceSource()
    displacement = source.GetInput("displacement") if source else None
    if displacement:
        displacement.GetAttr().SetConnections([])
        displacement.Set(0.0)
    return copy


def _bind_viewport_materials(stage):
    """Bind viewport copies to the large meshes; how many bindings were added."""
    bindings = []
    for prim in filter(is_too_large, stage.Traverse()):
        subsets = UsdShade.MaterialBindingAPI(prim).GetMaterialBindSubsets()
        for target in [prim, *(subset.GetPrim() for subset in subsets)]:
            binding = UsdShade.MaterialBindingAPI(target)
            material, _ = binding.ComputeBoundMaterial(UsdShade.Tokens.full)
            shown, _ = binding.ComputeBoundMaterial(PREVIEW)
            # Others are unbound, or the asset has its own preview material.
            if material and shown.GetPath() == material.GetPath():
                bindings.append((target, material))
    added = 0
    for target, material in bindings:
        copy = _viewport_copy(stage, material)
        if copy is not None:
            UsdShade.MaterialBindingAPI.Apply(target).Bind(
                copy, materialPurpose=PREVIEW
            )
            added += 1
    return added


def _add_layer(usd_path, author):
    """Let ``author(stage)`` fill a layer under the ``.usda`` wrapper, once.

    Failures are logged, not raised: the import goes on without the layer.
    """
    wrapper_path = Path(usd_path)
    if wrapper_path.suffix.lower() != ".usda" or not wrapper_path.is_file():
        return None
    path = wrapper_path.with_name(wrapper_path.stem + LAYER_SUFFIX)
    try:
        wrapper = Sdf.Layer.FindOrOpen(str(wrapper_path))
        if wrapper is None or f"./{path.name}" in wrapper.subLayerPaths:
            return None
        layer = Sdf.Layer.CreateAnonymous(".usda")
        stage = Usd.Stage.Open(wrapper, layer)
        stage.SetEditTarget(layer)
        if not author(stage):
            return None
        layer.Export(str(path))
        wrapper.subLayerPaths.insert(0, f"./{path.name}")
        wrapper.Save()
    except (Tf.ErrorException, OSError) as exc:
        LOG.warning("Could not add viewport materials to %s: %s", usd_path, exc)
        return None
    return path


def add_viewport_materials(usd_path):
    """Make the large meshes of an export visible; the path of the new layer or None."""
    return _add_layer(usd_path, _bind_viewport_materials)


def viewport_material(usd_path, material_path):
    """Path of a copy of a material for large meshes, or "" if it needs none."""
    _add_layer(
        usd_path,
        lambda stage: _viewport_copy(
            stage, UsdShade.Material(stage.GetPrimAtPath(material_path))
        ),
    )
    stage = Usd.Stage.Open(str(usd_path))
    copy_path = _copy_path(stage, UsdShade.Material(stage.GetPrimAtPath(material_path)))
    return str(copy_path) if stage.GetPrimAtPath(copy_path) else ""
