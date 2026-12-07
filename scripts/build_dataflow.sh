#!/usr/bin/env bash
set -euo pipefail

# Build the `dataflow` (Neura) compiler submodule.
#
# Usage:
#   LLVM_DIR_ROOT=/path/to/llvm-project ./scripts/build_dataflow.sh
#
# If LLVM was built with -DMLIR_ENABLE_BINDINGS_PYTHON=ON, this invokes
# `dataflow/CMakeLists.txt` directly (including Python bindings). Otherwise,
# it automatically falls back to `tools/cmake/dataflow_cpp_only` so the C++
# tools (`mlir-neura-opt`, `neura-compiler`, `neura-interpreter`) build cleanly
# against CGRA-Flow's pre-built LLVM 20 release.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
DATAFLOW_DIR="${REPO_ROOT}/dataflow"
BUILD_DIR="${DATAFLOW_DIR}/build"

LLVM_ROOT="${LLVM_DIR_ROOT:-${LLVM_BUILD_DIR:-}}"
if [[ -z "${LLVM_ROOT}" ]]; then
  for candidate in \
    "${REPO_ROOT}/../llvm-project" \
    "/WORK_REPO/llvm-project" \
    "${HOME}/llvm-project"; do
    if [[ -d "${candidate}/lib/cmake/mlir" ]]; then
      LLVM_ROOT="${candidate}"
      break
    elif [[ -d "${candidate}/build/lib/cmake/mlir" ]]; then
      LLVM_ROOT="${candidate}/build"
      break
    fi
  done
fi

if [[ -z "${LLVM_ROOT}" || ! -d "${LLVM_ROOT}/lib/cmake/mlir" ]]; then
  echo "Error: could not locate LLVM/MLIR CMake directory. Set LLVM_DIR_ROOT or LLVM_BUILD_DIR." >&2
  exit 1
fi

echo "[build_dataflow] Using LLVM/MLIR prefix: ${LLVM_ROOT}"
mkdir -p "${BUILD_DIR}"

HAS_MLIR_PYTHON=0
if grep -rq "MLIRPythonSources.Core" "${LLVM_ROOT}/lib/cmake/mlir/" 2>/dev/null; then
  HAS_MLIR_PYTHON=1
fi

PYTHON_BIN="${PYTHON_EXECUTABLE:-$(command -v python3 || true)}"
CMAKE_EXTRA_ARGS=()
if [[ -n "${PYTHON_BIN}" ]]; then
  CMAKE_EXTRA_ARGS+=("-DPython3_EXECUTABLE=${PYTHON_BIN}" "-DPython_EXECUTABLE=${PYTHON_BIN}")
fi
if command -v ld.lld >/dev/null 2>&1; then
  CMAKE_EXTRA_ARGS+=("-DCMAKE_EXE_LINKER_FLAGS=-fuse-ld=lld")
fi

if [[ "${HAS_MLIR_PYTHON}" -eq 1 && "${DATAFLOW_CPP_ONLY:-0}" != "1" ]]; then
  echo "[build_dataflow] MLIR Python bindings detected; configuring full dataflow build."
  export LLVM_BUILD_DIR="${LLVM_ROOT}"
  cmake -G Ninja -S "${DATAFLOW_DIR}" -B "${BUILD_DIR}" \
    -DCMAKE_PREFIX_PATH="${LLVM_ROOT}" \
    -DCMAKE_CXX_FLAGS="-std=c++17" \
    "${CMAKE_EXTRA_ARGS[@]}"
  cmake --build "${BUILD_DIR}"
  cmake --build "${BUILD_DIR}" --target NeuraPythonModules
else
  echo "[build_dataflow] Pre-built LLVM without MLIR Python bindings; configuring C++ tools build."
  cmake -G Ninja -S "${REPO_ROOT}/tools/cmake/dataflow_cpp_only" -B "${BUILD_DIR}" \
    -DCMAKE_PREFIX_PATH="${LLVM_ROOT}" \
    -DLLVM_DIR="${LLVM_ROOT}/lib/cmake/llvm" \
    -DMLIR_DIR="${LLVM_ROOT}/lib/cmake/mlir" \
    -DDATAFLOW_SOURCE_DIR="${DATAFLOW_DIR}" \
    -DCMAKE_CXX_FLAGS="-std=c++17" \
    "${CMAKE_EXTRA_ARGS[@]}"
  cmake --build "${BUILD_DIR}"
fi

echo "[build_dataflow] Built tools:"
ls -lh \
  "${BUILD_DIR}/tools/mlir-neura-opt/mlir-neura-opt" \
  "${BUILD_DIR}/tools/neura-compiler/neura-compiler" \
  "${BUILD_DIR}/tools/neura-interpreter/neura-interpreter"
