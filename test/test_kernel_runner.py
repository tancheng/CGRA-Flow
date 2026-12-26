"""Unit tests for common.kernel_runner."""

from pathlib import Path
import shutil
import pytest
import yaml

from common.kernel_runner import (
    GUARD_WORD,
    compare_against_golden,
    wrap_signed,
    infer_kernel_spec,
    patch_neura_yaml,
    run_c_golden,
)


# Before coredac/neura#394, Neura wrote every argument as argN.
@pytest.mark.parametrize("out_name, alpha_name", [("ptr2", "val3"), ("arg2", "arg3")])
def test_infer_kernel_spec_and_patch_yaml(tmp_path: Path, out_name: str, alpha_name: str) -> None:
    src = tmp_path / "my_axpy.cpp"
    src.write_text(
        "int my_axpy(const int* a, const int* b, int* out, int alpha) {\n"
        "  int acc = 0;\n"
        "  for (int i = 0; i < 4; ++i) { out[i] = a[i] * alpha + b[i]; acc += out[i]; }\n"
        "  return acc;\n"
        "}\n",
        encoding="utf-8",
    )
    ll = tmp_path / "kernel-only.ll"
    ll.write_text(
        "define dso_local noundef i32 @_Z7my_axpyPKiS0_Pii(ptr noundef %arg0, ptr noundef %arg1, ptr noundef %arg2, i32 noundef %arg3) {\n"
        "entry:\n  ret i32 0\n}\n",
        encoding="utf-8",
    )

    spec = infer_kernel_spec(
        src,
        ll,
        "_Z7my_axpyPKiS0_Pii",
        user_inputs={
            "args": [
                {"name": "a", "values": [1, 2, 3, 4]},
                {"name": "b", "values": [10, 20, 30, 40]},
                {"name": "out", "values": [0, 0, 0, 0]},
                {"name": "alpha", "value": 3},
            ]
        },
    )
    assert spec.cpp_function == "my_axpy"
    assert spec.returns_value is True
    assert len(spec.args) == 4
    assert [a.kind for a in spec.args] == ["array", "array", "array", "scalar"]
    assert spec.args[0].base == 0
    assert spec.args[1].base == 6  # 4 elems + 2 guard words
    assert spec.args[2].base == 12
    assert spec.args[3].value == 3
    assert spec.initial_memory[4] == GUARD_WORD

    raw_yaml = {
        "array_config": {
            "columns": 2,
            "rows": 2,
            "compiled_ii": 4,
            "cores": [
                {
                    "column": 0,
                    "row": 0,
                    "entries": [
                        {
                            "instructions": [
                                {
                                    "operations": [
                                        {
                                            "opcode": "GEP",
                                            "src_operands": [{"operand": out_name}, {"operand": "$0"}],
                                        },
                                        {
                                            "opcode": "MUL",
                                            "src_operands": [{"operand": "$0"}, {"operand": alpha_name}],
                                        },
                                    ]
                                }
                            ]
                        }
                    ],
                }
            ],
        }
    }
    in_yaml = tmp_path / "in.yaml"
    out_yaml = tmp_path / "out.yaml"
    in_yaml.write_text(yaml.safe_dump(raw_yaml, sort_keys=False), encoding="utf-8")

    meta = patch_neura_yaml(spec, in_yaml, out_yaml)
    assert meta["compiled_ii"] == 4
    patched = yaml.safe_load(out_yaml.read_text(encoding="utf-8"))
    ops = patched["array_config"]["cores"][0]["entries"][0]["instructions"][0]["operations"]
    assert ops[0]["src_operands"][0]["operand"] == "#12"
    assert ops[1]["src_operands"][1]["operand"] == "#3"

    if shutil.which("clang++") or shutil.which("g++"):
        golden = run_c_golden(src, spec, tmp_path / "golden")
        assert golden["return"] == 130
        assert golden["memory"][12:16] == [13, 26, 39, 52]

        ok_cmp = compare_against_golden(spec, golden, {"return": 130, "memory": list(golden["memory"]), "cycles": 42})
        assert ok_cmp["passed"] is True
        assert ok_cmp["mismatched_words"] == 0
        assert ok_cmp["stray_writes"] == []

        bad_mem = list(golden["memory"])
        bad_mem[4] = 999  # corrupt a guard word
        bad_cmp = compare_against_golden(spec, golden, {"return": 130, "memory": bad_mem, "cycles": 42})
        assert bad_cmp["passed"] is False
        assert len(bad_cmp["stray_writes"]) == 1

        # A 16-bit datapath stores the guard word and results wrapped to 16 bits.
        mem16 = [wrap_signed(v, 16) for v in golden["memory"]]
        ok16 = compare_against_golden(spec, golden, {"return": 130, "memory": mem16, "cycles": 42},
                                      data_bitwidth=16)
        assert ok16["passed"] is True
        # The full 32-bit image does not match what 16-bit hardware holds.
        full = compare_against_golden(spec, golden, {"return": 130, "memory": list(golden["memory"]),
                                                     "cycles": 42}, data_bitwidth=16)
        assert full["passed"] is False


def test_wrap_signed():
    assert wrap_signed(0x13572468, 16) == 0x2468
    assert wrap_signed(65536, 16) == 0
    assert wrap_signed(0xFFFF, 16) == -1
    assert wrap_signed(-1, 16) == -1
    assert wrap_signed(127, 8) == 127 and wrap_signed(128, 8) == -128
