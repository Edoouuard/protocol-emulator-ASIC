// Runs the programs of fuzz_guard.py on the RTL of the chip, with random inputs and
// restarts by the LOAD pin, and prints the registers at every instruction.
// SPDX-License-Identifier: Apache-2.0
`timescale 1ns / 1ps
module trace_tb;
    reg clk = 0, rst_n = 0;
    always #5 clk = ~clk;
    reg [15:0] in = 0;
    tt_um_edoouuard_protoemu dut (.ui_in(in[7:0]), .uo_out(), .uio_in(in[15:8]), .uio_out(), .uio_oe(),
                                  .ena(1'b1), .clk(clk), .rst_n(rst_n));
    integer count, n, i, t, seed;
    reg [1023:0] dir, name;
    reg [31:0] pc;
    reg launch, was;
    reg [23:0] pins;
    initial begin
        if (!$value$plusargs("dir=%s", dir) || !$value$plusargs("count=%d", count)
            || !$value$plusargs("seed=%d", seed)) $finish;
        force dut.loaded = 1'b1;
        for (n = 0; n < count; n = n + 1) begin
            rst_n = 0;
            in = 0;
            repeat (4) @(negedge clk);
            $sformat(name, "%0s/p%0d.hex", dir, n);
            $readmemh(name, dut.mem);
            for (i = 1; i < 16; i = i + 1) dut.core.cpuregs[i] = $random(seed);
            rst_n = 1;
            if ($test$plusargs("idle")) begin       // as an earlier program can leave it (SET_IDLE)
                dut.io.idle_out = $random(seed);
                dut.io.idle_oe = $random(seed);
            end
            pins = {dut.io.idle_oe, dut.io.idle_out};
            was = 0;
            $display("N %0d", n);
            $display("P %h %h", pins[15:0], pins[23:16]);
            for (t = 0; t < 1500; t = t + 1) begin
                @(negedge clk);
                if ($random(seed) % 16 == 0) in = $random(seed) & 16'hFF1F;
                if (t == 700 || t == 1100) in[7] = 1;       // restart, without loading anything
                if (t == 710 || t == 1110) in[7] = 0;
                // like current_pc and the write-back of picorv32 in its fetch state
                launch = dut.core.launch_next_insn && dut.core.resetn;
                @(posedge clk); #1;
                if (was && !dut.core.resetn) $display("S");             // stopped by LOAD
                was = dut.core.resetn;
                if ({dut.oe, dut.pins_out} !== pins) begin
                    pins = {dut.oe, dut.pins_out};
                    $display("P %h %h", dut.pins_out, dut.oe);
                end
                if (dut.ev_miss) $display("M %h", dut.core.reg_pc);   // a deadline was missed
                if (launch && dut.core.resetn) begin
                    $write("I %h %h", dut.core.reg_pc, dut.io.wait_max);
                    for (i = 1; i < 16; i = i + 1) $write(" %h", dut.core.cpuregs[i]);
                    $write("\n");
                end
            end
        end
        $finish;
    end
endmodule
