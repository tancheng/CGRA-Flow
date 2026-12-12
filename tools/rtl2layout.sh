#!/usr/bin/env bash
set -euo pipefail

# Standalone headless RTL-to-GDSII physical layout runner (OpenROAD).
# The PyMTL3 SystemVerilog is read directly by Yosys' slang frontend
# (SYNTH_HDL_FRONTEND = slang in docker/config.mk). Set USE_SV2V=1 to fall
# back to the legacy sv2v conversion, which inflates the netlist ~4x.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK_REPO="${WORK_REPO:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
VECTOR_CGRA_BUILD="${VECTOR_CGRA_BUILD:-$WORK_REPO/VectorCGRA/build}"
OPENROAD_FLOW_DIR="${OPENROAD_FLOW_DIR:-/OpenROAD-flow-scripts/flow}"
PLATFORM="${PLATFORM:-asap7}"

# Design specifics
DESIGN_NAME="${DESIGN_NAME:-CgraTemplateRTL}"
SRC_V_FILE="${SRC_V_FILE:-CgraTemplateRTL__provided__pickled.v}"
OUT_V_FILE="${OUT_V_FILE:-${DESIGN_NAME}.v}"
USE_SV2V="${USE_SV2V:-0}"
NUM_CORES="${NUM_CORES:-4}"

echo "➡️ Working repo: $WORK_REPO"

if [ ! -d "$VECTOR_CGRA_BUILD" ]; then
    echo "❌ Error: Build directory $VECTOR_CGRA_BUILD not found." >&2
    exit 1
fi

VECTOR_CGRA_BUILD="$(cd "$VECTOR_CGRA_BUILD" && pwd)"
cd "$VECTOR_CGRA_BUILD"

if [ ! -f "$SRC_V_FILE" ]; then
    echo "❌ Error: Source file $SRC_V_FILE not found in $(pwd)" >&2
    exit 1
fi

# Normalize the (possibly hashed) top module name to $DESIGN_NAME.
RENAME_TOP="s/^([[:space:]]*)module[[:space:]]+${DESIGN_NAME}(__[^[:space:](]*)?[[:space:]]*\(/\1module ${DESIGN_NAME} (/"

if [ "$USE_SV2V" = "1" ]; then
    SV2V_BIN="$(command -v sv2v || true)"
    if [ -z "$SV2V_BIN" ] && [ -x "$WORK_REPO/tools/sv2v/bin/sv2v" ]; then
        SV2V_BIN="$WORK_REPO/tools/sv2v/bin/sv2v"
    fi
    if [ -z "$SV2V_BIN" ]; then
        echo "❌ Error: sv2v binary not found on PATH or at $WORK_REPO/tools/sv2v/bin/sv2v" >&2
        exit 1
    fi
    echo "Converting SystemVerilog ($SRC_V_FILE) to Verilog ($OUT_V_FILE) with sv2v..."
    "$SV2V_BIN" "$SRC_V_FILE" | sed -E "$RENAME_TOP" > "$OUT_V_FILE"
    # The slang frontend in config.mk does not apply to sv2v output.
    SYNTH_FRONTEND_OVERRIDE="SYNTH_HDL_FRONTEND="
else
    echo "Using SystemVerilog ($SRC_V_FILE) directly (Yosys slang frontend)..."
    sed -E "$RENAME_TOP" "$SRC_V_FILE" > "$OUT_V_FILE"
    SYNTH_FRONTEND_OVERRIDE=""
fi

echo "Setting up OpenROAD flow directories..."
mkdir -p "$OPENROAD_FLOW_DIR/designs/src/$DESIGN_NAME/"
cp "$VECTOR_CGRA_BUILD/$OUT_V_FILE" "$OPENROAD_FLOW_DIR/designs/src/$DESIGN_NAME/$OUT_V_FILE"

PLATFORM_DIR="$OPENROAD_FLOW_DIR/designs/$PLATFORM/$DESIGN_NAME"
mkdir -p "$PLATFORM_DIR"

if [ -f "$WORK_REPO/docker/config.mk" ] && [ -f "$WORK_REPO/docker/constraint.sdc" ]; then
    sed -e "s|^export PLATFORM .*|export PLATFORM  = ${PLATFORM}|" -e "s|^export DESIGN_NAME .*|export DESIGN_NAME  = ${DESIGN_NAME}|" "$WORK_REPO/docker/config.mk" > "$PLATFORM_DIR/config.mk"
    cp "$WORK_REPO/docker/constraint.sdc" "$PLATFORM_DIR/constraint.sdc"
else
    echo "❌ Error: Docker config.mk or constraint.sdc missing in $WORK_REPO/docker/" >&2
    exit 1
fi

echo "🚀 Starting OpenROAD Flow..."
cd "$OPENROAD_FLOW_DIR"
export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-offscreen}"
# Detailed routing is the memory peak. For a full-featured 2x2 CGRA
# (all FU types, ~0.38M instances) expect >16 GB; lower NUM_CORES to
# reduce the peak at the cost of runtime.
make DESIGN_CONFIG="./designs/$PLATFORM/$DESIGN_NAME/config.mk" NUM_CORES="$NUM_CORES" ${SYNTH_FRONTEND_OVERRIDE:+"$SYNTH_FRONTEND_OVERRIDE"}
