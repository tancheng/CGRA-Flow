package zeonicae2e

import (
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"testing"

	"github.com/sarchlab/akita/v4/sim"
	"github.com/sarchlab/zeonica/core"
	"github.com/sarchlab/zeonica/runtimecfg"
	"gopkg.in/yaml.v3"
)

const (
	firInputBase = 0
	firCoeffBase = 256
)

func patchGEPArgs(root *core.YAMLRoot, repl map[string]string) bool {
	changed := false
	for ci := range root.ArrayConfig.Cores {
		for ei := range root.ArrayConfig.Cores[ci].Entries {
			for gi := range root.ArrayConfig.Cores[ci].Entries[ei].InstructionGroups {
				group := &root.ArrayConfig.Cores[ci].Entries[ei].InstructionGroups[gi]
				for oi := range group.Operations {
					op := &group.Operations[oi]
					if op.OpCode != "GEP" {
						continue
					}
					for si := range op.SrcOperands {
						if replacement, ok := repl[op.SrcOperands[si].Operand]; ok {
							op.SrcOperands[si].Operand = replacement
							changed = true
						}
					}
				}
			}
		}
	}
	return changed
}

func findReturnValueTile(root *core.YAMLRoot) (int, int, bool) {
	for _, coreCfg := range root.ArrayConfig.Cores {
		for _, entry := range coreCfg.Entries {
			for _, group := range entry.InstructionGroups {
				for _, op := range group.Operations {
					if op.OpCode == "RETURN_VALUE" {
						return coreCfg.Column, coreCfg.Row, true
					}
				}
			}
		}
	}
	return 0, 0, false
}

func uint32BytesBE(v uint32) []byte {
	return []byte{byte(v >> 24), byte(v >> 16), byte(v >> 8), byte(v)}
}

// TestFirFromNeuraCompiler runs Zeonica functional simulation on the
// `tmp-generated-instructions.yaml` produced live by CGRA-Flow's NeuraCompiler
// and verifies the exact integer dot-product result (-40).
func TestFirFromNeuraCompiler(t *testing.T) {
	programPath := os.Getenv("ZEONICA_PROGRAM_YAML")
	if programPath == "" {
		t.Skip("ZEONICA_PROGRAM_YAML not set; invoked from test/test_e2e_flow.py")
	}

	raw, err := os.ReadFile(programPath)
	if err != nil {
		t.Fatalf("read program YAML %q: %v", programPath, err)
	}
	var root core.YAMLRoot
	if err := yaml.Unmarshal(raw, &root); err != nil {
		t.Fatalf("unmarshal program YAML %q: %v", programPath, err)
	}

	retX, retY, foundRet := findReturnValueTile(&root)
	if !foundRet {
		t.Fatalf("compiled program %q has no RETURN_VALUE operation", programPath)
	}

	// Before coredac/neura#394, Neura wrote these arguments as arg0 and arg2.
	patchGEPArgs(&root, map[string]string{
		"ptr0": fmt.Sprintf("#%d", firInputBase),
		"ptr2": fmt.Sprintf("#%d", firCoeffBase),
		"arg0": fmt.Sprintf("#%d", firInputBase),
		"arg2": fmt.Sprintf("#%d", firCoeffBase),
	})

	patchedBytes, err := yaml.Marshal(&root)
	if err != nil {
		t.Fatalf("marshal patched YAML: %v", err)
	}
	patchedPath := filepath.Join(t.TempDir(), "fir_patched.yaml")
	if err := os.WriteFile(patchedPath, patchedBytes, 0o600); err != nil {
		t.Fatalf("write patched YAML: %v", err)
	}

	logPath := filepath.Join(t.TempDir(), "fir_e2e.json.log")
	logFile, err := os.Create(logPath)
	if err != nil {
		t.Fatalf("create trace log: %v", err)
	}
	defer logFile.Close()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logFile, &slog.HandlerOptions{
		Level: core.LevelTrace,
	})))

	archSpecPath := filepath.Join("..", "..", "zeonica", "test", "testbench", "fft", "arch_spec.yaml")
	rt, err := runtimecfg.LoadRuntime(archSpecPath, "fir_e2e")
	if err != nil {
		t.Fatalf("load Zeonica shared-memory runtime: %v", err)
	}

	program := core.LoadProgramFileFromYAML(patchedPath)
	if len(program) == 0 {
		t.Fatalf("failed to load compiled program from %q", patchedPath)
	}

	for x := 0; x < rt.Config.Columns; x++ {
		for y := 0; y < rt.Config.Rows; y++ {
			coord := fmt.Sprintf("(%d,%d)", x, y)
			if prog, exists := program[coord]; exists {
				rt.Driver.MapProgram(prog, [2]int{x, y})
			}
		}
	}

	const ntaps = 32
	coeff := []int32{
		0, 1, 3, -2, 0, 0, -3, 1,
		0, 1, 3, -2, 0, 0, -3, 1,
		0, 1, 3, -2, 0, 0, -3, 1,
		0, 1, 3, -2, 0, 0, -3, 1,
	}
	var expected int32
	for i := 0; i < ntaps; i++ {
		inVal := int32(i + 1)
		expected += inVal * coeff[i]
		rt.Driver.PreloadSharedMemory(0, 0, uint32BytesBE(uint32(inVal)), uint32(firInputBase+i))
		rt.Driver.PreloadSharedMemory(0, 0, uint32BytesBE(uint32(coeff[i])), uint32(firCoeffBase+i))
	}

	for x := 0; x < rt.Config.Columns; x++ {
		for y := 0; y < rt.Config.Rows; y++ {
			tile := rt.Device.GetTile(x, y)
			rt.Engine.Schedule(sim.MakeTickEvent(tile.GetTickingComponent(), 0))
		}
	}

	rt.Driver.Run()

	retBits := rt.Device.GetTile(retX, retY).GetRetVal()
	got := int32(retBits)
	t.Logf("Zeonica FIR E2E at tile (%d,%d): got=%d expected=%d", retX, retY, got, expected)
	if got != expected {
		t.Fatalf("FIR numerical mismatch at tile (%d,%d): got=%d expected=%d", retX, retY, got, expected)
	}
}
