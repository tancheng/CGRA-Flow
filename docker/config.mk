export PLATFORM  = nangate45
# ^ Must stay the first line: it is rewritten with the PDK the job asks for
# (common/tool_runners.py). nangate45 is the default everywhere because it is the PDK
# that finishes on a laptop.
export DESIGN_NAME  = CgraTemplateRTL
export VERILOG_FILES = $(sort $(wildcard ./designs/src/$(DESIGN_NAME)/*.v))
export SDC_FILE  = ./designs/$(PLATFORM)/$(DESIGN_NAME)/constraint.sdc

# Read the PyMTL3-generated SystemVerilog directly with Yosys' slang frontend
# instead of converting it with sv2v first. sv2v lowers array-indexed muxes
# into `in_[(N - sel) * W +: W]` dynamic part-selects that Yosys maps to large
# shifters (a 6:1 x 229-bit mux became ~33k cells instead of ~2k), which
# roughly quadrupled the instance count of a single 2x2 CGRA (1.49M -> 0.38M).
export SYNTH_HDL_FRONTEND = slang
# Flatten so that constants / unused ports can be optimized across module
# boundaries.
export SYNTH_HIERARCHICAL = 0
# Skip Yosys' SAT-based resource sharing: on a 4x4 all-FU CGRA it found nothing to
# share (identical 854,771 nangate45 cells) but took about an hour.
export SYNTH_ARGS = -noshare
# The per-tile config memory (configMemoryEntries x ~128-bit instructions) becomes
# flip-flops. ORFS rejects memories above 4096 bits by default, so 32+ entries failed
# synthesis with "exceeds SYNTH_MEMORY_MAX_BITS".
export SYNTH_MEMORY_MAX_BITS = 131072
export ENABLE_DPO = True

# 10% utilization made the die ~10x larger than needed, which inflates
# placement/routing grids (and memory) without fixing local congestion.
export CORE_UTILIZATION  = 30
export CORE_ASPECT_RATIO  = 1
export CORE_MARGIN  = 5
export PLACE_DENSITY = 0.45
export GPL_ROUTABILITY_DRIVEN = 1
export GPL_TIMING_DRIVEN = 0

export TNS_END_PERCENT = 100
export RECOVER_POWER = 50

# asap7 still needs a large server: detailed route of a 16-bit 2x2 CGRA (175k cells,
# no global-route overflow) grew past 30 GB within the first iteration, with M7 or M9.
ifeq ($(PLATFORM),asap7)
# CTS_BUF_CELL is deprecated in ORFS; use CTS_BUF_LIST on ASAP7.
export CTS_BUF_LIST = BUFx8_ASAP7_75t_R
# M1 is mostly consumed by standard-cell pins/rails in ASAP7, and capping at
# M7 removes the upper layers that wide crossbar buses need.
export MIN_ROUTING_LAYER = M2
export MAX_ROUTING_LAYER = M9
endif

# >100 iterations rarely leads to a clean detailed route, so no point going higher.
export GLOBAL_ROUTE_ARGS = -congestion_iterations 100 -verbose
export DETAILED_ROUTE_ARGS  = -verbose 1 -droute_end_iter 45

export REMOVE_CELLS_FOR_EQY = TAPCELL*
