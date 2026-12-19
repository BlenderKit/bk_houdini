"""Give exported meshes per-vertex normals for the Houdini viewport.

Blender exports custom split normals as ``faceVarying``. Houdini's viewport
shades MaterialX materials as if such normals were missing, so the surface
looks flat (Karma is fine). Per-vertex normals display correctly, so each
mesh gets an override in a layer next to the export: points whose corners
disagree (sharp edges) are split, and the normals become ``vertex``.
"""

import logging
from pathlib import Path

import numpy as np
from pxr import Sdf, Tf, Usd, UsdGeom, Vt

LOG = logging.getLogger(__name__)

LAYER_SUFFIX = ".vertex_normals.usdc"
_TOPOLOGY_BOUND = (
    "creaseIndices",
    "creaseLengths",
    "creaseSharpnesses",
    "cornerIndices",
    "cornerSharpnesses",
)


def _face_varying_normals(mesh):
    """The faceVarying normals attribute or primvar of *mesh*, or None."""
    primvar = UsdGeom.PrimvarsAPI(mesh.GetPrim()).GetPrimvar("normals")
    if primvar and primvar.HasAuthoredValue():
        if primvar.GetInterpolation() != UsdGeom.Tokens.faceVarying:
            return None
        return primvar.GetAttr(), np.asarray(
            primvar.ComputeFlattened(), dtype=np.float64
        )
    attr = mesh.GetNormalsAttr()
    if (
        not attr.HasAuthoredValue()
        or mesh.GetNormalsInterpolation() != UsdGeom.Tokens.faceVarying
    ):
        return None
    return attr, np.asarray(attr.Get(), dtype=np.float64)


def _is_static(prim, names):
    return all(
        prim.GetAttribute(name).GetNumTimeSamples() == 0
        for name in names
        if prim.HasAttribute(name)
    )


def _skip(mesh):
    prim = mesh.GetPrim()
    if mesh.GetSubdivisionSchemeAttr().Get() not in (None, UsdGeom.Tokens.none):
        return True  # normals are ignored on subdivision surfaces
    if prim.HasAPI("SkelBindingAPI") or prim.HasAttribute("skel:blendShapes"):
        return True  # skinning and blend shapes index the original points
    return not _is_static(
        prim, ("points", "normals", "primvars:normals", "faceVertexIndices")
    )


def _vertex_normals(mesh, source):
    """``(corner_to_new_point, new_point_source, new_point_normals)``."""
    _attr, normals = source
    indices = np.asarray(mesh.GetFaceVertexIndicesAttr().Get(), dtype=np.int64)
    if len(normals) != len(indices):
        return None
    quantized = np.round(normals * 1e4).astype(np.int64)
    keys = np.column_stack([indices, quantized])
    unique, first, corner_to_new = np.unique(
        keys, axis=0, return_index=True, return_inverse=True
    )
    return corner_to_new.reshape(-1), unique[:, 0], normals[first]


def _override_mesh(layer_stage, mesh, source):
    result = _vertex_normals(mesh, source)
    if result is None:
        return False
    corner_to_new, new_to_old, new_normals = result
    prim = mesh.GetPrim()
    target = layer_stage.OverridePrim(prim.GetPath())
    points = np.asarray(mesh.GetPointsAttr().Get())
    split = len(new_to_old) != len(points) or np.any(
        new_to_old != np.arange(len(points))
    )
    if split:
        target.CreateAttribute("points", mesh.GetPointsAttr().GetTypeName()).Set(
            Vt.Vec3fArray.FromNumpy(
                np.ascontiguousarray(points[new_to_old], dtype=np.float32)
            )
        )
        target.CreateAttribute("faceVertexIndices", Sdf.ValueTypeNames.IntArray).Set(
            Vt.IntArray.FromNumpy(np.ascontiguousarray(corner_to_new, dtype=np.int32))
        )
        for name in _TOPOLOGY_BOUND:
            if prim.HasAttribute(name):
                target.CreateAttribute(
                    name, prim.GetAttribute(name).GetTypeName()
                ).Block()
        for primvar in UsdGeom.PrimvarsAPI(prim).GetPrimvars():
            if primvar.GetPrimvarName() == "normals":
                continue
            if primvar.GetInterpolation() not in (
                UsdGeom.Tokens.vertex,
                UsdGeom.Tokens.varying,
            ):
                continue
            size = max(primvar.GetElementSize(), 1)
            values = primvar.Get()
            if values is None:
                continue
            attr = primvar.GetAttr()
            if primvar.IsIndexed():
                old = np.asarray(primvar.GetIndices(), dtype=np.int64).reshape(-1, size)
                target.CreateAttribute(
                    attr.GetName() + ":indices", Sdf.ValueTypeNames.IntArray
                ).Set(
                    Vt.IntArray.FromNumpy(
                        np.ascontiguousarray(
                            old[new_to_old].reshape(-1), dtype=np.int32
                        )
                    )
                )
            else:
                order = (new_to_old[:, None] * size + np.arange(size)).reshape(-1)
                target.CreateAttribute(attr.GetName(), attr.GetTypeName()).Set(
                    type(values)([values[int(i)] for i in order])
                )
    normals_attr = source[0]
    vec = Vt.Vec3fArray.FromNumpy(np.ascontiguousarray(new_normals, dtype=np.float32))
    if normals_attr.GetName() == "normals":
        target.CreateAttribute("normals", normals_attr.GetTypeName()).Set(vec)
        UsdGeom.Mesh(target).SetNormalsInterpolation(UsdGeom.Tokens.vertex)
    else:
        primvar = UsdGeom.PrimvarsAPI(target).CreatePrimvar(
            "normals", normals_attr.GetTypeName(), UsdGeom.Tokens.vertex
        )
        primvar.Set(vec)
        if UsdGeom.PrimvarsAPI(prim).GetPrimvar("normals").IsIndexed():
            primvar.BlockIndices()
    return True


def add_vertex_normals(usd_path):
    """Add a per-vertex normals layer under the ``.usda`` wrapper; the layer path or None.

    Failures are logged, not raised: the import goes on without the layer.
    """
    try:
        return _add_vertex_normals(usd_path)
    except (Tf.ErrorException, OSError, ValueError) as exc:
        LOG.warning("Could not add vertex normals for %s: %s", usd_path, exc)
        return None


def _add_vertex_normals(usd_path):
    wrapper_path = Path(usd_path)
    if wrapper_path.suffix.lower() != ".usda" or not wrapper_path.is_file():
        return None
    wrapper = Sdf.Layer.FindOrOpen(str(wrapper_path))
    if wrapper is None:
        return None
    name = wrapper_path.name[: -len(".usda")] + LAYER_SUFFIX
    if f"./{name}" in wrapper.subLayerPaths:
        return None
    stage = Usd.Stage.Open(wrapper)
    fix = Sdf.Layer.CreateAnonymous(".usdc")
    fix_stage = Usd.Stage.Open(fix)
    changed = 0
    for prim in stage.Traverse():
        if not prim.IsA(UsdGeom.Mesh):
            continue
        mesh = UsdGeom.Mesh(prim)
        source = _face_varying_normals(mesh)
        if source is None or _skip(mesh):
            continue
        changed += _override_mesh(fix_stage, mesh, source)
    if not changed:
        return None
    path = wrapper_path.with_name(name)
    fix.Export(str(path))
    wrapper.subLayerPaths.insert(0, f"./{name}")
    wrapper.Save()
    LOG.info("Converted faceVarying normals of %d meshes in %s", changed, wrapper_path)
    return path
