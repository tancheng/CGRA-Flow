// Command zeonica_runner executes an argument-patched Neura instruction YAML
// on the Zeonica cycle-accurate simulator and writes the resulting memory
// image, return value, cycle count, and optional UI-ready trace JSON.
//
// Build from the zeonica submodule directory (reuses zeonica/go.mod offline):
//   cd zeonica && go build -o ../build/zeonica-runner ../tools/zeonica_runner/main.go
package main

import (
	"bufio"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"regexp"
	"strconv"
	"time"

	"github.com/sarchlab/akita/v4/sim"
	"github.com/sarchlab/zeonica/core"
	"github.com/sarchlab/zeonica/runtimecfg"
)

type memoryLayout struct {
	Kernel        string  `json:"kernel"`
	MemoryWords   int     `json:"memory_words"`
	ReturnsValue  bool    `json:"returns_value"`
	InitialMemory []int64 `json:"initial_memory"`
}

type simResult struct {
	Simulator   string  `json:"simulator"`
	Kernel      string  `json:"kernel"`
	Return      int32   `json:"return"`
	Memory      []int32 `json:"memory"`
	Cycles      uint64  `json:"cycles"`
	WallSeconds float64 `json:"wall_seconds"`
	Rows        int     `json:"rows"`
	Columns     int     `json:"columns"`
}

type traceEvent struct {
	Cycle    int    `json:"cycle"`
	Type     string `json:"type"` // "inst" | "dataflow"
	X        int    `json:"x,omitempty"`
	Y        int    `json:"y,omitempty"`
	OpCode   string `json:"opcode,omitempty"`
	Pred     bool   `json:"pred"`
	Behavior string `json:"behavior,omitempty"`
	SrcX     int    `json:"srcX,omitempty"`
	SrcY     int    `json:"srcY,omitempty"`
	DstX     int    `json:"dstX,omitempty"`
	DstY     int    `json:"dstY,omitempty"`
	Data     int64  `json:"data,omitempty"`
	Color    int    `json:"color,omitempty"`
}

type traceBundle struct {
	Kernel      string       `json:"kernel"`
	Rows        int          `json:"rows"`
	Columns     int          `json:"columns"`
	TotalCycles uint64       `json:"totalCycles"`
	Truncated   bool         `json:"truncated"`
	Events      []traceEvent `json:"events"`
}

var tileCoordRe = regexp.MustCompile(`Tile\[(\d+)\]\[(\d+)\]`)

func parseTileCoord(endpoint string) (int, int, bool) {
	m := tileCoordRe.FindStringSubmatch(endpoint)
	if len(m) != 3 {
		return 0, 0, false
	}
	// Note: Zeonica names ports Device.Tile[row][col] or Tile[y][x]; keep raw indices.
	a, err1 := strconv.Atoi(m[1])
	b, err2 := strconv.Atoi(m[2])
	if err1 != nil || err2 != nil {
		return 0, 0, false
	}
	return b, a, true
}

func must(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "zeonica-runner:", err)
		os.Exit(2)
	}
}

func be32(v uint32) []byte {
	return []byte{byte(v >> 24), byte(v >> 16), byte(v >> 8), byte(v)}
}

func silenceStdout(enable bool) func() {
	if !enable {
		return func() {}
	}
	saved := os.Stdout
	devnull, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	if err != nil {
		return func() {}
	}
	os.Stdout = devnull
	return func() {
		os.Stdout = saved
		_ = devnull.Close()
	}
}

func exportCompactTrace(rawLogPath, outPath, kernel string, rows, cols int, totalCycles uint64, maxEvents int) error {
	f, err := os.Open(rawLogPath)
	if err != nil {
		return err
	}
	defer f.Close()

	bundle := traceBundle{
		Kernel:      kernel,
		Rows:        rows,
		Columns:     cols,
		TotalCycles: totalCycles,
		Events:      make([]traceEvent, 0, 256),
	}

	scanner := bufio.NewScanner(f)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := scanner.Bytes()
		if len(line) == 0 {
			continue
		}
		var rec map[string]any
		if err := json.Unmarshal(line, &rec); err != nil {
			continue
		}
		msg, _ := rec["msg"].(string)
		if msg != "Inst" && msg != "DataFlow" {
			continue
		}
		if len(bundle.Events) >= maxEvents {
			bundle.Truncated = true
			break
		}
		cycle := int(asFloat(rec["Time"]))
		pred, _ := rec["Pred"].(bool)
		if msg == "Inst" {
			opcode, _ := rec["OpCode"].(string)
			bundle.Events = append(bundle.Events, traceEvent{
				Cycle:  cycle,
				Type:   "inst",
				X:      int(asFloat(rec["X"])),
				Y:      int(asFloat(rec["Y"])),
				OpCode: opcode,
				Pred:   pred,
			})
		} else if msg == "DataFlow" {
			behavior, _ := rec["Behavior"].(string)
			if behavior != "Send" {
				continue
			}
			srcStr, _ := rec["Src"].(string)
			dstStr, _ := rec["Dst"].(string)
			sx, sy, ok1 := parseTileCoord(srcStr)
			dx, dy, ok2 := parseTileCoord(dstStr)
			if !ok1 || !ok2 {
				continue
			}
			bundle.Events = append(bundle.Events, traceEvent{
				Cycle:    cycle,
				Type:     "dataflow",
				Behavior: behavior,
				SrcX:     sx,
				SrcY:     sy,
				DstX:     dx,
				DstY:     dy,
				Data:     int64(asFloat(rec["Data"])),
				Pred:     pred,
				Color:    int(asFloat(rec["Color"])),
			})
		}
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	data, err := json.Marshal(bundle)
	if err != nil {
		return err
	}
	return os.WriteFile(outPath, data, 0o644)
}

func asFloat(v any) float64 {
	if f, ok := v.(float64); ok {
		return f
	}
	return 0
}

func main() {
	programPath := flag.String("program", "", "argument-patched Neura instruction YAML")
	layoutPath := flag.String("memory", "", "memory layout JSON")
	archPath := flag.String("arch", "", "Zeonica arch spec YAML")
	outPath := flag.String("out", "", "output result JSON")
	traceOutPath := flag.String("trace-out", "", "optional compact UI trace JSON output path")
	maxTraceEvents := flag.Int("max-trace-events", 6000, "maximum number of trace events to export")
	quiet := flag.Bool("quiet", true, "suppress per-word preload stdout")
	flag.Parse()

	if *programPath == "" || *layoutPath == "" || *archPath == "" || *outPath == "" {
		flag.Usage()
		os.Exit(2)
	}

	raw, err := os.ReadFile(*layoutPath)
	must(err)
	var layout memoryLayout
	must(json.Unmarshal(raw, &layout))

	rt, err := runtimecfg.LoadRuntime(*archPath, layout.Kernel)
	must(err)

	wantTrace := *traceOutPath != ""
	rawTracePath := *outPath + ".raw.trace.log"
	rt.Config.LogPath = rawTracePath
	if wantTrace {
		rt.Config.LoggingEnabled = true
		rt.Config.EnableTrace = true
	}
	logFile, err := rt.InitTraceLogger(core.LevelTrace)
	must(err)

	program := core.LoadProgramFileFromYAML(*programPath)
	if len(program) == 0 {
		must(fmt.Errorf("no PE programs found in %s", *programPath))
	}

	width, height := rt.Config.Columns, rt.Config.Rows
	mapped := 0
	for x := 0; x < width; x++ {
		for y := 0; y < height; y++ {
			if prog, ok := program[fmt.Sprintf("(%d,%d)", x, y)]; ok {
				rt.Driver.MapProgram(prog, [2]int{x, y})
				mapped++
			}
		}
	}
	if mapped != len(program) {
		must(fmt.Errorf("program uses PEs outside %dx%d array (%d of %d mapped)",
			width, height, mapped, len(program)))
	}

	restore := silenceStdout(*quiet)
	for addr, v := range layout.InitialMemory {
		rt.Driver.PreloadSharedMemory(0, 0, be32(uint32(int32(v))), uint32(addr))
	}
	restore()

	for x := 0; x < width; x++ {
		for y := 0; y < height; y++ {
			tile := rt.Device.GetTile(x, y)
			rt.Engine.Schedule(sim.MakeTickEvent(tile.GetTickingComponent(), 0))
		}
	}

	start := time.Now()
	rt.Driver.Run()
	wall := time.Since(start).Seconds()

	cycles := uint64(float64(rt.Engine.CurrentTime())*1e9 + 0.5)
	res := simResult{
		Simulator:   "zeonica",
		Kernel:      layout.Kernel,
		Memory:      make([]int32, layout.MemoryWords),
		Cycles:      cycles,
		WallSeconds: wall,
		Rows:        height,
		Columns:     width,
	}
	for addr := 0; addr < layout.MemoryWords; addr++ {
		res.Memory[addr] = int32(rt.Driver.ReadSharedMemory(0, 0, uint32(addr)))
	}
	res.Return = int32(rt.Device.GetTile(0, 0).GetRetVal())

	must(runtimecfg.CloseTraceLog(logFile))
	if wantTrace {
		must(exportCompactTrace(rawTracePath, *traceOutPath, layout.Kernel, height, width, cycles, *maxTraceEvents))
	}
	_ = os.Remove(rawTracePath)

	out, err := json.Marshal(res)
	must(err)
	must(os.WriteFile(*outPath, out, 0o644))
	fmt.Printf("zeonica: kernel=%s cycles=%d wall=%.4fs ret=%d\n", layout.Kernel, res.Cycles, wall, res.Return)
}
