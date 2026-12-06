cmake_minimum_required(VERSION 3.13.4)

# Standalone C++ build wrapper for the `dataflow` (Neura) submodule when using
# a pre-built LLVM/MLIR installation that was compiled without
# -DMLIR_ENABLE_BINDINGS_PYTHON=ON. Builds all C++ libraries and CLI tools
# (`mlir-neura-opt`, `neura-compiler`, `neura-interpreter`) without modifying
# the upstream `dataflow` submodule.

if(NOT DEFINED CMAKE_TOOLCHAIN_FILE)
  if(NOT DEFINED CMAKE_C_COMPILER AND NOT DEFINED ENV{CC})
    set(CMAKE_C_COMPILER clang CACHE FILEPATH "Default C compiler")
  endif()
  if(NOT DEFINED CMAKE_CXX_COMPILER AND NOT DEFINED ENV{CXX})
    set(CMAKE_CXX_COMPILER clang++ CACHE FILEPATH "Default C++ compiler")
  endif()
endif()

project(NeuraMLIRCppOnly VERSION 0.1.0)

if(CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  add_compile_options(-Wno-dangling-assignment-gsl)
endif()

cmake_policy(SET CMP0116 NEW)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED YES)
add_compile_options(-g)

set(DATAFLOW_SOURCE_DIR "${CMAKE_CURRENT_LIST_DIR}/../../../dataflow" CACHE PATH "Path to dataflow submodule")
get_filename_component(DATAFLOW_SOURCE_DIR "${DATAFLOW_SOURCE_DIR}" REALPATH)

find_package(MLIR REQUIRED CONFIG)
find_package(LLVM REQUIRED CONFIG)
find_package(Python3 COMPONENTS Interpreter)

list(APPEND CMAKE_MODULE_PATH "${MLIR_CMAKE_DIR}")
list(APPEND CMAKE_MODULE_PATH "${LLVM_CMAKE_DIR}")

include_directories(${LLVM_INCLUDE_DIRS} ${MLIR_INCLUDE_DIRS})

include(TableGen)
include(AddLLVM)
include(AddMLIR)
include(HandleLLVMOptions)

# Mirror PROJECT_SOURCE_DIR / PROJECT_BINARY_DIR include paths expected by dataflow.
set(PROJECT_SOURCE_DIR "${DATAFLOW_SOURCE_DIR}")
set(PROJECT_BINARY_DIR "${CMAKE_BINARY_DIR}")

include_directories(BEFORE ${DATAFLOW_SOURCE_DIR}/include)
include_directories(BEFORE ${CMAKE_BINARY_DIR}/include)

add_subdirectory(${DATAFLOW_SOURCE_DIR}/include ${CMAKE_BINARY_DIR}/include)
add_subdirectory(${DATAFLOW_SOURCE_DIR}/lib ${CMAKE_BINARY_DIR}/lib)
add_subdirectory(${DATAFLOW_SOURCE_DIR}/tools ${CMAKE_BINARY_DIR}/tools)

set(NEURA_PYTHON_PACKAGE_ROOT "${CMAKE_BINARY_DIR}/python_packages/neura_core")
set(MLIR_NEURA_OPT ${CMAKE_BINARY_DIR}/tools/mlir-neura-opt/mlir-neura-opt)
set(NEURA_INTERPRETER ${CMAKE_BINARY_DIR}/tools/neura-interpreter/neura-interpreter)
set(NEURA_COMPILER ${CMAKE_BINARY_DIR}/tools/neura-compiler/neura-compiler)
set(FILECHECK ${LLVM_TOOLS_BINARY_DIR}/FileCheck)
set(MLIR_OPT ${LLVM_TOOLS_BINARY_DIR}/mlir-opt)
set(MLIR_TRANSLATE ${LLVM_TOOLS_BINARY_DIR}/mlir-translate)
set(LLC ${LLVM_TOOLS_BINARY_DIR}/llc)
set(CLANG ${LLVM_TOOLS_BINARY_DIR}/clang)

configure_file(
  ${DATAFLOW_SOURCE_DIR}/test/lit.cfg.in
  ${DATAFLOW_SOURCE_DIR}/test/lit.cfg
  @ONLY
)
