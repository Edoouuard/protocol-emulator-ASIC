# SPDX-FileCopyrightText: © 2026 Edouard Guillermain
# SPDX-License-Identifier: Apache-2.0
#
# Runs after every other test module (see Makefile).

import cocotb


@cocotb.test()
async def test_outputs_always_known(dut):
    """In all the tests before this one, no output was ever X or Z after the first
    reset (tb.v counts the cycles). The recorders of the tests skip unknown values."""
    checked, unknown = int(dut.checked_cycles.value), int(dut.unknown_cycles.value)
    dut._log.info(f"{checked} cycles checked, {unknown} with an unknown output")
    assert checked, "nothing was checked: this test needs the others before it"
    assert unknown == 0, f"an output was unknown in {unknown} cycles"
