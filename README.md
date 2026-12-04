# Blendkit for Houdini (proof of concept)

This is an early Houdini 22+ integration targeting Solaris USD/MaterialX.
The Blendkit menu opens a dockable browser with anonymous model, material and
scene search, thumbnails, price and lock badges, and basic browser settings.
Search and thumbnails use the shared Blendkit Client. Double-click an asset
to open its Blendkit page. More results load as the browser fills and scrolls.
Right-click an asset to place it, assign its material, open its gallery page,
search for more by its author or copy its ID.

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
without changing the selected order. Account-only filters (my assets/bookmarks)
are not available until login is implemented.

## Solaris placement

Switch an open scene viewer to Solaris (`/stage`) before placing an asset.
Drag a thumbnail into that viewer and release, or choose **Place in Solaris**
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
materials create a material reference and Assign Material LOP for the picked
primitive. USD and MaterialX networks remain in the stage. The existing shelf
tool can also reference an already-converted USD file.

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

This slice supports anonymous downloads of unlocked assets. Login, purchases,
full feature parity and automated releases are not implemented.
The Proxor submodule remains inside the Houdini Python package.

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
`packages` directory and restart Houdini. The proof-of-concept archive includes
the locally built Client for the build host only, not Blender conversion tools.

Run **Test Houdini integration (hython)** in VS Code to exercise the browser,
settings, download lifecycle, ray casting and USD composition with the installed
Houdini Python. Use a disposable scene for
testing; importing changes the current Solaris network.
Run `pdm run python -m unittest discover -s tests -p test_dev.py` for the
package tooling tests, and `pdm run ruff check .` for linting.
