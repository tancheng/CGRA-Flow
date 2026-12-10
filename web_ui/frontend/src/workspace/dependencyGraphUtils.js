/**
 * Utility functions for building compute dependency graphs from instruction data
 * The dependency graph shows data dependencies between operations with 1-to-1 PE linking.
 */

import { directionToDelta, isRegisterOperand, isDirectionOperand, resolveIndexPerII } from './instructionUtils';

/**
 * Build graph nodes from instruction data
 * Each node represents an operation at a specific index_per_ii (animation slide) and PE location
 * @param {object} instructionData - The instruction data from mapping
 * @returns {Array<{id: string, opcode: string, timestep: number, indexPerII: number, pe: {col: number, row: number, coreId: string}, srcOperands: string[], dstOperands: string[]}>}
 */
export function buildDependencyNodes(instructionData) {
  const nodes = [];

  instructionData?.array_config?.cores?.forEach((core) => {
    core.entries?.forEach((entry) => {
      entry.instructions?.forEach((inst) => {
        inst.operations?.forEach((op, opIndex) => {
          const suffix = opIndex > 0 ? `[${opIndex}]` : '';
          const indexPerII = resolveIndexPerII(inst, instructionData);
          nodes.push({
            id: `${op.opcode}@ii${indexPerII}@PE(${core.column},${core.row})${suffix}`,
            opcode: op.opcode || '',
            timestep: inst.timestep,
            indexPerII,
            pe: {
              col: core.column,
              row: core.row,
              coreId: core.core_id
            },
            srcOperands: op.src_operands?.map((o) => o.operand) || [],
            dstOperands: op.dst_operands?.map((o) => o.operand) || [],
            srcColors: op.src_operands?.map((o) => o.color) || [],
            dstColors: op.dst_operands?.map((o) => o.color) || []
          });
        });
      });
    });
  });

  return nodes;
}

/**
 * Get the opposite direction for matching directional dependencies
 * @param {string} direction - Direction (NORTH, SOUTH, EAST, WEST)
 * @returns {string} The opposite direction
 */
function getOppositeDirection(direction) {
  const opposites = {
    NORTH: 'SOUTH',
    SOUTH: 'NORTH',
    EAST: 'WEST',
    WEST: 'EAST'
  };
  return opposites[direction] || direction;
}

/**
 * Build edges by tracing dependencies between operations
 * @param {Array} nodes - Array of graph nodes from buildDependencyNodes
 * @param {object} instructionData - The instruction data from mapping
 * @returns {Array<{source: string, target: string, type: string, operand: string}>}
 */
export function buildDependencyEdges(nodes, instructionData) {
  const edges = [];
  const compiledII = Number(instructionData?.array_config?.compiled_ii) || 0;

  // Sort nodes by timestep for temporal ordering
  const sortedNodes = [...nodes].sort((a, b) => a.timestep - b.timestep);

  // Pre-collect final register writers per (PE, reg) for loop-carried wrap-around reads
  const finalRegisterWriteMap = new Map();
  sortedNodes.forEach((node) => {
    const peKey = `${node.pe.col},${node.pe.row}`;
    node.dstOperands.forEach((operand) => {
      if (isRegisterOperand(operand)) {
        finalRegisterWriteMap.set(`${peKey},${operand}`, node);
      }
    });
  });

  // First pass: track register writes and build forward + loop-carried register dependencies
  const registerWriteMap = new Map(); // PE+register -> latest writer node so far
  sortedNodes.forEach((node) => {
    const peKey = `${node.pe.col},${node.pe.row}`;

    // Check source operands for register reads
    node.srcOperands.forEach((operand) => {
      if (isRegisterOperand(operand)) {
        const regKey = `${peKey},${operand}`;
        const writer = registerWriteMap.get(regKey);
        if (writer && writer.id !== node.id) {
          edges.push({
            source: writer.id,
            target: node.id,
            type: 'register',
            operand,
            isLoopCarried: false
          });
        } else {
          // No earlier writer in this iteration -> loop-carried backward edge from end of previous iteration
          const wrapWriter = finalRegisterWriteMap.get(regKey);
          if (wrapWriter && wrapWriter.id !== node.id) {
            edges.push({
              source: wrapWriter.id,
              target: node.id,
              type: 'register',
              operand,
              isLoopCarried: true
            });
          }
        }
      }
    });

    // Track register writes for future reads
    node.dstOperands.forEach((operand) => {
      if (isRegisterOperand(operand)) {
        const regKey = `${peKey},${operand}`;
        registerWriteMap.set(regKey, node);
      }
    });
  });

  // Second pass: build directional dependencies (same-iteration and modulo-II loop-carried)
  const directionalWriteMap = new Map(); // "col,row,direction,timestep" -> node
  const directionalSlotWriteMap = new Map(); // "col,row,direction,indexPerII" -> node[]

  sortedNodes.forEach((node) => {
    node.dstOperands.forEach((operand) => {
      if (isDirectionOperand(operand)) {
        const key = `${node.pe.col},${node.pe.row},${operand},${node.timestep}`;
        directionalWriteMap.set(key, node);

        const slotKey = `${node.pe.col},${node.pe.row},${operand},${node.indexPerII}`;
        if (!directionalSlotWriteMap.has(slotKey)) {
          directionalSlotWriteMap.set(slotKey, []);
        }
        directionalSlotWriteMap.get(slotKey).push(node);
      }
    });
  });

  // Find matching directional reads
  sortedNodes.forEach((node) => {
    node.srcOperands.forEach((operand) => {
      if (isDirectionOperand(operand)) {
        const delta = directionToDelta(operand);
        if (delta) {
          const neighborCol = node.pe.col + delta.dx;
          const neighborRow = node.pe.row + delta.dy;
          const oppositeDir = getOppositeDirection(operand);
          let matched = false;

          // Look for a same-iteration write at the same timestep or one timestep earlier
          for (let tOffset = 0; tOffset <= 1; tOffset++) {
            const searchTimestep = node.timestep - tOffset;
            if (searchTimestep < 0) continue;

            const key = `${neighborCol},${neighborRow},${oppositeDir},${searchTimestep}`;
            const writer = directionalWriteMap.get(key);
            if (writer && writer.id !== node.id) {
              edges.push({
                source: writer.id,
                target: node.id,
                type: 'directional',
                operand: `${oppositeDir}->${operand}`,
                isLoopCarried: false
              });
              matched = true;
              break;
            }
          }

          // Fallback: modulo-II wrap-around for loop-carried directional edges
          if (!matched && compiledII > 0) {
            const prevSlot = (node.indexPerII - 1 + compiledII) % compiledII;
            const candidateSlots = prevSlot === node.indexPerII
              ? [prevSlot]
              : [prevSlot, node.indexPerII];

            for (const slot of candidateSlots) {
              const slotKey = `${neighborCol},${neighborRow},${oppositeDir},${slot}`;
              const writers = directionalSlotWriteMap.get(slotKey) || [];
              // Pick the latest writer from a later (or equal) timestep in the schedule
              const wrapWriter = [...writers]
                .reverse()
                .find((w) => w.id !== node.id && w.timestep >= node.timestep);
              if (wrapWriter) {
                edges.push({
                  source: wrapWriter.id,
                  target: node.id,
                  type: 'directional',
                  operand: `${oppositeDir}->${operand}`,
                  isLoopCarried: true
                });
                break;
              }
            }
          }
        }
      }
    });
  });

  return edges;
}

/**
 * Build complete dependency graph from instruction data
 * @param {object} instructionData - The instruction data from mapping
 * @returns {{nodes: Array, edges: Array}}
 */
export function buildDependencyGraph(instructionData) {
  const nodes = buildDependencyNodes(instructionData);
  const edges = buildDependencyEdges(nodes, instructionData);
  return { nodes, edges };
}

/**
 * Get node ID for a specific PE location and index_per_ii
 * Used for linking PE tiles to graph nodes
 * @param {Array} nodes - Array of graph nodes
 * @param {number} col - PE column
 * @param {number} row - PE row
 * @param {number} indexPerII - index_per_ii (animation slide)
 * @param {number} operationIndex - Operation index (default 0)
 * @returns {string | null} Node ID or null if not found
 */
export function getNodeIdForPE(nodes, col, row, indexPerII, operationIndex = 0) {
  const matching = nodes.filter(
    (n) => n.pe.col === col && n.pe.row === row && n.indexPerII === indexPerII
  );

  if (matching.length > operationIndex) {
    return matching[operationIndex].id;
  }

  return matching.length > 0 ? matching[0].id : null;
}

/**
 * Find the node ID that matches a given instruction
 * @param {Array} nodes - Array of graph nodes
 * @param {object} instruction - Instruction object with column, row, index_per_ii, operations
 * @returns {string | null} Node ID or null if not found
 */
export function findNodeIdForInstruction(nodes, instruction) {
  if (!instruction) return null;

  const opcode = instruction.operations?.[0]?.opcode;
  if (!opcode) return null;

  // Look for exact match first
  const exactMatch = nodes.find(
    (n) =>
      n.pe.col === instruction.column &&
      n.pe.row === instruction.row &&
      n.indexPerII === instruction.index_per_ii &&
      n.opcode === opcode
  );

  if (exactMatch) return exactMatch.id;

  // Fall back to PE + index_per_ii match
  const peMatch = nodes.find(
    (n) =>
      n.pe.col === instruction.column &&
      n.pe.row === instruction.row &&
      n.indexPerII === instruction.index_per_ii
  );

  return peMatch?.id || null;
}
