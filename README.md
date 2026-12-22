<div align="center">
  <img src="/houdini/scripts/python/bk_houdini/data/icons/blendkit_logo.png" alt="Logo" width="100" height="100"/>
  <h3 align="center">Blendkit for Houdini</h3>

  Asset search, download and drag&drop directly inside Houdini 22 (Solaris and Objects).

  ![GitHub Downloads (all assets, all releases)](https://img.shields.io/github/downloads/blenderkit/bk_houdini/total?color=blue)
  ![GitHub Downloads (all assets, latest release)](https://img.shields.io/github/downloads/blenderkit/bk_houdini/latest/total?color=blue)
  [![GitHub Release](https://img.shields.io/github/v/release/blenderkit/bk_houdini?color=green)](https://github.com/BlenderKit/bk_houdini/releases/latest)
  [![Project license](https://img.shields.io/github/license/blenderkit/bk_houdini.svg?color=orange)](LICENSE)
  </br>
  ![GitHub commit activity](https://img.shields.io/github/commit-activity/y/blenderkit/bk_houdini?color=blue)
  ![GitHub branch check runs](https://img.shields.io/github/check-runs/blenderkit/bk_houdini/main?color=green)

</div>

> **Status:** 1.0.

This is the Houdini 22+ integration. **Solaris USD/MaterialX is the default
and recommended workflow.** Objects is a basic alternative for packed-USD
geometry and native viewport/Mantra materials.
The Blendkit menu opens a dockable browser with model, material, scene and HDRI
search, categories, thumbnails, price, lock and bookmark badges, and settings.
Search and thumbnails use the shared Blendkit Client. Double-click an asset
to open its Blendkit page. More results load as the browser fills and scrolls.
The **Collections** tab lists asset collections (all, or bookmarked with the
Bookmarked filter); click one to browse and place its models, materials, scenes
and HDRIs, and use **◀ Collections** to go back.
Right-click a browser thumbnail to open a non-modal asset detail view, as in Maya:
thumbnail, author, description, tags, price, license, downloads and average rating.
Author search and the asset website are available directly; **Actions...** retains
the Solaris/OBJ placement, copy-ID and cancel controls. Locked assets can still
be inspected, but their placement actions remain disabled.

The browser's **Order** menu matches Blender/Maya: default relevance/recent
uploads, newest/oldest, bookmarks, score, complexity and quality in either
direction. **Free first** prioritizes free assets without hiding paid ones.
Expand **Filters** for minimum quality, license, texture resolution and file
size, plus style for models/materials and model-only animation, polygon count,
condition, design year and Geometry Nodes filters. License values follow the
Blender addon (Royalty Free and Creative Commons Zero). Controls not applicable
to the selected asset type are hidden and excluded from its search request.
Filters/order are saved locally; changes restart pagination, and subsequent
pages preserve the server's ordering. **Reset filters** clears the filters
without changing the selected order.
**Bookmarked only** and the account menu's **My assets** appear after login.
**True HDR only** applies to HDRIs. The arrows left of the search field go back
and forward through earlier searches, and the category menu narrows results to
a Blendkit category of the selected asset type, as in Blender.
Copying an asset's ID on blendkit.com (text starting with `asset_base_id:`)
searches for it in an open browser; disable this under **Settings > Search**.

## Account

Use **Log in** in the browser, **Blendkit > Log In / Account...** or
**Settings > Account**. Login opens blendkit.com in the web browser, using the
same OAuth2 flow as the Blender add-on. The shared Blendkit Client sends the
tokens to every connected application, so logging in or out in Blender or
Houdini applies to both while they share a Client. On first use Houdini also
imports a login already stored by the Blender add-on. Tokens are refreshed
before they expire and stored in `blendkit_session.json` in the Houdini user
preferences directory.

Logged in, the asset detail view rates quality and complexity, bookmarks
assets, reports **I didn't use this** with a reason, and shows and posts
comments. Bookmarks and ratings are also in the thumbnail context menu, and
the bookmark badge on each thumbnail (filled when bookmarked, an outline on
hover) toggles the bookmark with one click, as in the Maya and Unreal bars.
Downloads use your plan, so assets included in it are no longer locked;
purchases are still made on blendkit.com.

## HDRIs

HDRIs need no Blender conversion. Drag one into a Solaris viewer or choose
**Add as Dome Light in Solaris (Recommended)** to create a Dome Light LOP in the
shared `blendkit_assets` merge; **Add as Environment Light in OBJ** creates an
Environment Light. As in Blender, where a new HDRI replaces the world texture,
another HDRI replaces the image of the existing Blendkit light in that network.

## Assets already in the scene

Imported nodes store the asset's search data and texture resolution. Placing
an asset version that is already in the scene at the same resolution reuses
its converted file without downloading or converting again. Select an imported
node and choose **Blendkit > Change Resolution of Selected Asset...** to
download another resolution and repoint every node of that import (Solaris
references, OBJ USD imports and HDRI lights; basic OBJ materials must be
assigned again).

When the hip file is saved, the Blendkit assets it contains are reported to
Blendkit, in the Blender add-on's format, so creators are credited for use.
Unchanged files are reported at most hourly. The Client's shared usage-data
opt-out disables these reports.

## OBJ placement

Switch an open scene viewer to Objects (`/obj`, or an OBJ subnet). Drag a
model/scene thumbnail into the viewer, or use **Place in OBJ (Basic)**
and click to place. The existing wheel rotation, surface-normal alignment,
cancellation, green bbox/Proxor guides, forward arrow and download-progress
effects are shared with Solaris. Surface picking uses the visible object's
native SOP geometry in world space, unpacking packed geometry in memory for
ray casting and caching it until the geometry, frame or object transform changes.
An empty viewport or a missed geometry ray uses the Y=0 ground plane. OBJ
placement does not call the LOP-only world-position/normal query.

Each asset creates an independent, asset-named Geometry OBJ containing
**USD Import -> axis/units Transform** source SOPs referencing the downloaded USD.
By default, new OBJ imports also add **Unpack** and restore the original per-part
materials using native basic shaders. **Settings > General > OBJ imports >
Unpack and assign original materials in OBJ** is enabled by default, including
for existing preferences. Disable it to keep new imports packed and restore
materials manually later. This affects both OBJ placement and the OBJ menu/shelf
import, not existing objects or Solaris; unpacking uses more memory.
The OBJ transform controls placement. Source USD axes and
metersPerUnit are converted to Y-up and the Houdini hip-file Unit Length,
including placement inside transformed OBJ subnets. Names, comments and
`blendkit.*` identity metadata are retained, including after saving/reloading.
The default menu/shelf import targets Solaris regardless of the active viewer.
Use the separate **Import USD in OBJ (Basic)** action for OBJ geometry.

### Basic OBJ materials

Drag a material onto a visible Geometry OBJ, or choose **Assign Basic Material
in OBJ** and click the object. Empty ground is not a material target. Assignment
uses the same shared Client download/export as Maya, translating its universal
USD Preview Surface fallback into a native Houdini **Principled Shader** in
`/mat` and **Material SOPs**. The preview mesh is not imported. Separate display
and render SOP branches remain separate.
Like Maya, the export request supplies the material's type, name and ID so the
shared exporter first binds it to a preview mesh. Old cached USD exports with no
materials are removed and regenerated automatically; the original `.blend` and
valid cached material exports are preserved.

Packed objects require confirmation via **Unpack and Assign** before downloading.
This adds native recursive **Unpack** SOPs before assignment; original source
nodes, downloaded USD, object transforms and model identity are preserved.
Unpacked geometry uses more memory. Cancelling does not start a download.
Drag polling is suspended during confirmation so dialog clicks cannot trigger
another drop or close the placement session. Closing the viewer/session while
confirming aborts the download safely.
The object is checked again after conversion, including its session identity,
so deleted/replaced or non-editable targets are not assigned accidentally.

Basic support includes color, emission, metallic, roughness, IOR, clearcoat,
standard image textures, tangent normal maps and RGB-channel height maps for
native Mantra displacement. Height-map scale/bias and source/hip units are
converted to the Principled Shader's displacement controls; geometry remains
undisplaced in the SOP network. Texture channels/color spaces
are retained; opacity maps must use the base-color texture's alpha. Textured
objects need a native `uv` attribute (the standard USD `st` UV set), and image
textures must share one UV transform. Standalone assignments reject unsupported
networks, missing textures or UVs without changing the previous assignment or
leaving partial nodes. The native viewport is approximate; emission textures work in Mantra but
are not displayed by the tested Houdini viewport. **Use Solaris for full
MaterialX, procedural materials and complex displacement networks.**

Original materials are restored automatically for new OBJ imports by default,
without a per-import unpack confirmation. For previously imported objects, or
after assigning a replacement material, select one imported Geometry OBJ and use
**Blendkit > Restore Original Materials in OBJ (Basic)** (also on the shelf).
Confirm **Unpack and Restore** if it is still packed. The action translates each
supported original material once and restores its per-part/face-subset bindings,
including after assigning a different material to the whole object. It preserves
source nodes, geometry edits, transforms, model identity and separate display/render
branches. Keep the native `usdmaterialpath` primitive attribute when editing geometry;
missing provenance or source files abort restoration without changing assignments.
Materials without a supported USD Preview fallback keep their current assignments
and are reported without blocking dialogs: a short note on the Geometry OBJ,
the full report in its `blendkit.obj_material_report` user data and the log.
Repeated restoration replaces the old note, and a fully successful restoration
clears stale warnings. No substitute materials are invented.
Automatic imports still unpack geometry if it has no materials or all materials
are unsupported. The manual restore action fails without changes if none can be
restored. Full original MaterialX fidelity remains a Solaris workflow.
When placement finishes, the previous viewer state is restored even if import
changes the current node/tool, so viewport interaction does not require Esc.

Lights and cameras are not created as native OBJ nodes.
SOP-level placement inside a Geometry object is not supported yet.

## Solaris placement

Models/scenes are independent **Reference -> Transform** branches feeding one
native **Merge LOP** named `blendkit_assets`. Subsequent imports reuse it rather
than extending a single asset chain. Existing scene nodes remain untouched as
the base input; previously created/custom chains are not automatically rewired.
Material assignment remains downstream of the composed scene, and later model
imports preserve those bindings. The shared merge is recognized after save/reload.

Switch an open scene viewer to Solaris (`/stage`) before placing an asset.
Drag a thumbnail into that viewer and release, or choose **Place in Solaris (Recommended)**
from its context menu and click in the viewport. The wheel rotates in 15-degree
steps; Escape or right-click cancels. The asset context menu also cancels an
active placement/download. Only one placement can run at a time.

Models and scenes use native GPU drawables: a bounding box appears first,
replaced by the shared Proxor preview when available. Following Blender, the
box is green wireframe and Proxor is a green hologram with a vertical brightness/
opacity gradient. Both show a green arrow pointing forward in the asset's local
frame. While downloading, the box fills upward with translucent green sides;
Proxor reveals its green mesh from the bottom up, retaining a green silhouette
and muting unrevealed wire details. Optional Proxor wire details use Maya's
yellow highlight before download. The fully revealed preview stays during
conversion; conversion progress does not restart the download fill.
Placement ray casting uses
USD Mesh/Cube geometry and its world transform, with native viewport picking
for other schemas and a Y=0 ground-plane fallback. Subdivision, displacement
and point-instancer picking are not fully supported. Placement currently
requires a Y-up stage.

The Client runs its existing Blender-to-USD recipe, as in Maya, with MaterialX
export enabled. Set a Blender 5+ executable and texture resolution under
**Blendkit Settings > Files**. An empty executable uses `BLENDER_PATH` or the
Client's stored executable. Models/scenes create Reference and Transform LOPs;
materials (the primary **Assign Material in Solaris (Recommended)** action)
create a material reference and Assign Material LOP for the picked
primitive. USD and MaterialX networks remain in the stage. The existing shelf
tool can also reference an already-converted USD file. A rigged mesh with
several materials keeps each one on its own faces (one USD `GeomSubset` per
material). Cached conversions made by an older exporter (no or an older
`<stem>.export.json` stamp) are converted again instead of reused.

The Houdini 22 viewport does not draw a mesh with more than 65,536 points when it
has a MaterialX material. Such meshes get an extra `<material>_viewport` material
bound for the `preview` purpose, with only the UsdPreviewSurface; Karma still uses
the MaterialX one. Procedural materials look plain grey there. To change the
material of such a mesh by hand, assign it for the `preview` purpose too.

Imported nodes and their `/Blendkit` USD roots use the asset's name (sanitized
for Houdini/USD, with unique suffixes on repeated imports). Placement and
material-assignment nodes carry the same asset name plus their role. Each
node displays the original asset name as a comment and stores its name, base
ID, version ID, type and source USD path in persistent `blendkit.*` node user
data. Manual USD imports fall back to the file name. Existing nodes are not
renamed automatically.

Blender availability and its minimum version are checked before entering
placement or requesting a download. Missing, invalid or older executables
produce an actionable message with an **Open Settings** button. Version checks
are cached until the executable changes; an explicit path is also validated
when saving Settings. The validated path is passed to the conversion recipe,
rather than waiting for conversion to discover a missing Blender.

Uploading assets remains a Blender add-on feature.
The Proxor submodule remains inside the Houdini Python package.

## Network and support

**Settings > Network** sets the proxy (system, environment, none or a custom
address), a trusted CA certificate bundle and SSL verification, plus the
download directory, used when Houdini starts the Blendkit Client. A Client
already started by Blender keeps its settings until it restarts.
Download errors name the asset, the reason and the last download or conversion
step. **Settings > Support** opens the Client log and download directory,
copies environment information for bug reports, opens the issue tracker and
checks GitHub for a newer release.

## Run from source

Install [PDM](https://pdm-project.org/), Python 3.13 or newer and the Go
toolchain required by the `bk_client` submodule, then run
**Run Project Setup** in VS Code. Alternatively, run
`.vscode\pdm_setup_project.bat` on Windows or
`bash .vscode/pdm_setup_project.sh` on macOS/Linux. Setup initializes the
submodules, installs the locked dependencies into `.venv`, vendors QtPy and its
dependency, and builds the local Blendkit Client. Houdini supplies PySide6;
setup does not modify Houdini's bundled Python.

In VS Code, run **Run Houdini 22 (live source)**. On Windows, the executable
is preset in `.vscode/launch.json`; update its path for a different installation.
On macOS and Linux, select the executable when prompted.
The launch configuration adds this checkout to `HOUDINI_PATH`, so changes are
read from source on the next import or Houdini restart. It does not install
anything into the user's Houdini preferences. Choose **Blendkit > Open Asset
Browser** or add **Blendkit** from the pane-tab menu. The browser can be docked.

Alternatively, run **Register Dev Package (hardlink)** in VS Code. It asks
Houdini for its user preferences directory and registers under its `packages`
subdirectory. Run **Unregister Dev Package (remove hardlink)** to remove it.
The equivalent commands are:

```
python dev.py register
python dev.py unregister
```

The commands use `HFS` or `hython` on `PATH`, or discover the newest Houdini
22+ in the standard installation location. To select a different installation,
pass `--hython <path>`; `--packages <path>` overrides the package directory.
Registration creates a hardlink to a generated package file in `out/dev` and
never overwrites another package. Both locations must be on the same filesystem.
The package refers to the source directory, not hardlinked Python files, so
editors that save by replacing files still work. Restart Houdini after registering.

## Build and test

`python dev.py build` creates `out/blendkit-houdini-poc.zip`. Extract both
`blendkit.json` and the `blendkit` directory into the Houdini user preferences
`packages` directory and restart Houdini. The archive includes
the locally built Client for the build host only, not Blender conversion tools.

### Releases

As in Maya, every merge/push to `main` publishes a versioned **alpha prerelease**.
Manually running the **Release** workflow from `main` publishes a **stable release**.
Each stable release raises the minor version of the last stable tag, and alphas carry
the number of the upcoming release with `-alpha`. The patch is a UTC `YYMMDDHHmm`
timestamp. To start a new major version, set it in `pyproject.toml`. The archive embeds its version, channel, build time
and Git commit; `bk_houdini.__version__` reports the installed version.
Queued builds wait for an unused UTC minute if that version's tag already exists,
so rapid merges do not overwrite an earlier release.

Release archives bundle QtPy, Proxor and all platform Client binaries/tools from
the newest published signed `BlenderKit/bk_client` release of the series pinned by
`CLIENT_VERSION` in `bk_houdini/client.py`. They never ship locally built Client
binaries or local Client settings. Each release includes `SHA256SUMS.txt` and
installation instructions.
Houdini 22+ and Blender 5+ must be installed separately.

To build locally after project setup:

```
pdm run python dev.py release --channel alpha
pdm run python dev.py release --channel stable --client-build <signed-bk_client.zip>
```

`--client-build` (or `BLENDKIT_CLIENT_BINARIES`) accepts a previously downloaded
published Client bundle; otherwise the builder downloads it from GitHub.
The release workflow checks out both submodules recursively, installs locked
dependencies and tests release tooling without requiring a licensed Houdini
installation.

### Tests and CI

Run **Test Houdini integration (hython)** in VS Code to exercise the browser,
settings, download lifecycle, ray casting and USD composition with the installed
Houdini Python. Use a disposable scene for
testing; importing changes the current Solaris network.
Run `pdm run python -m unittest discover -s tests -p test_dev.py` for the
package tooling tests, and `pdm run ruff check .` and
`pdm run ruff format --check .` for linting.

GitHub runners have no Houdini, so the **CI** workflow (every push to `main` and
every pull request) runs ruff, builds the Client from the `bk_client`
submodule, runs the package tooling tests, and runs `tests/test_houdini.py`
without Houdini: `tests/fake_hou.py` stands in for `hou`, real USD comes from
`usd-core` 26.5 and Qt from PySide6 6.8.3 (the versions in Houdini 22), on an
offscreen display. Tests that build Houdini nodes are marked `@needs_houdini`
and run only under hython. To run the same synthetic suite locally (Python 3.13,
after `pdm run python dev.py vendor`):

```powershell
python -m pip install "PySide6==6.8.3" "usd-core==26.5" "numpy==2.5.2"
$env:PYTHONPATH = "houdini/scripts/python"; $env:QT_QPA_PLATFORM = "offscreen"
python -m unittest discover -s tests -p test_houdini.py
```

Mark a new test `@needs_houdini` only when it needs real Houdini nodes or
geometry; everything else should pass in CI.