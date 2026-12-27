# LibreSolvE (EES) models in OctaLink

The **LibreSolvE Model** block (Library Browser, User-Defined) embeds any EES / [LibreSolvE](https://github.com/Foadsf/LibreSolvE) nonlinear equation system, thermodynamic cycle (70+ pure-managed fluids including IAPWS-IF97 Water/Steam, refrigerants, JANAF combustion gases, and `AirH2O` psychrometrics), heat transfer correlation, or steady PDE model directly inside an OctaLink block diagram.

Both the **Local Python engine** and the **GNU Octave backend** evaluate the block identically through the unmodified `lse` CLI using its persistent `lse serve` JSON-lines stdio protocol (falling back automatically to one-shot `lse --json` for older binaries).

## Setup

LibreSolvE is optional: only diagrams containing a `LibreSolvE Model` block require the `lse` executable. Download a zero-install monolithic portable binary from [LibreSolvE Releases](https://github.com/Foadsf/LibreSolvE/releases), or run `libresolve install` inside OctaLab.

OctaLink resolves `lse` in strict order (explicit overrides never fall back silently):

1. Explicit selection under **Modeling > LibreSolvE Settings** (`OCTALINK_LIBRESOLVE`).
2. `LIBRESOLVE_HOME` (executable path or directory containing `lse`).
3. `lse` on `PATH`.
4. OctaLab's isolated tools directory (`%LOCALAPPDATA%\OctaLab\tools\libresolve` on Windows, `~/Library/Application Support/OctaLab/tools/libresolve` on macOS, `~/.local/share/octalab/tools/libresolve` on Linux).

## Usage

Open `examples/libresolve_steam_turbine.json` and click **Run**, or add a **LibreSolvE Model** block to any diagram:

- **Model file**: optional `.lse` / `.ees` file (stored relative to the diagram on save). Leave empty to use inline equations in the **Equations (.lse)** tab.
- **Inputs**: comma-separated EES variable names driven by upstream OctaLink wires (e.g. `P_in, T_in`). Existing top-level assignments in the `.lse` file are cleanly overridden while keeping inline `[unit]` annotations intact.
- **Outputs**: comma-separated EES variable names exposed as scalar output ports (e.g. `W_dot, h_out`). Multi-output blocks cache their solve per input vector so each step invokes `lse` only once.
- **Auto units**: set `true` to enable LibreSolvE's coherent-SI Auto-Units conversion (`{$UNITS auto}`).

## Limits

- C export, standalone `.m` export, and s-plane linear analysis refuse diagrams containing a `LibreSolvE Model` block with a clear message, because evaluation delegates to the external `lse` CLI.
- Scalar real ports only, up to 64 inputs and 64 outputs per block.
