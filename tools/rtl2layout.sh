#!/usr/bin/env bash
set -euo pipefail

# Standalone headless RTL-to-GDSII physical layout runner (OpenROAD).
# The PyMTL3 SystemVerilog is read directly by Yosys' slang frontend
# (SYNTH_HDL_FRONTEND = slang in docker/config.mk).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK_REPO="${WORK_REPO:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
VECTOR_CGRA_BUILD="${VECTOR_CGRA_BUILD:-$WORK_REPO/VectorCGRA/build}"
OPENROAD_FLOW_DIR="${OPENROAD_FLOW_DIR:-/OpenROAD-flow-scripts/flow}"
PLATFORM="${PLATFORM:-nangate45}"

# Design specifics
DESIGN_NAME="${DESIGN_NAME:-CgraTemplateRTL}"
SRC_V_FILE="${SRC_V_FILE:-CgraTemplateRTL__provided__pickled.v}"
OUT_V_FILE="${OUT_V_FILE:-${DESIGN_NAME}.v}"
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
# PyMTL3 emits the opening '(' on the following line (`module CgraTemplateRTL__...\n(`),
# so only rename the module identifier without duplicating '('.
echo "Using SystemVerilog ($SRC_V_FILE) directly (Yosys slang frontend)..."
sed -E "s/^([[:space:]]*)module[[:space:]]+${DESIGN_NAME}(__[^[:space:](]*)?([[:space:]]*(\(|$))/\1module ${DESIGN_NAME}\3/" "$SRC_V_FILE" > "$OUT_V_FILE"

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
# Detailed routing is the memory peak. For a slim 16-bit 2x2 CGRA on nangate45,
# expect ~6 GB peak RAM; full-featured 32-bit 2x2 or asap7 requires more RAM.
# Lower NUM_CORES to reduce peak memory at the cost of runtime.
make DESIGN_CONFIG="./designs/$PLATFORM/$DESIGN_NAME/config.mk" NUM_CORES="$NUM_CORES"
