// One instruction at a time on the RTL of the chip, for fuzz_step.py.
// Each record: 128 words of memory, 16 registers, 1 word of input pins.
// SPDX-License-Identifier: Apache-2.0
`timescale 1ns / 1ps
module step_tb;
    reg clk = 0, rst_n = 0;
    always #5 clk = ~clk;
    reg [15:0] in = 0;
    tt_um_edoouuard_protoemu dut (.ui_in(in[7:0]), .uo_out(), .uio_in(in[15:8]), .uio_out(), .uio_oe(),
                                  .ena(1'b1), .clk(clk), .rst_n(rst_n));
    integer fd, n, i, t, seen, got;
    reg [1023:0] name;
    reg [31:0] rec [0:144];
    reg launch;
    initial begin
        if (!$value$plusargs("in=%s", name)) $finish;
        fd = $fopen(name, "rb");
        force dut.loaded = 1'b1;
        n = 0;
        got = $fread(rec, fd);
        while (got == 580) begin
            rst_n = 0;
            in = rec[144][15:0];
            repeat (4) @(negedge clk);
            for (i = 0; i < 128; i = i + 1) dut.mem[i] = rec[i];
            rst_n = 1;
            seen = 0;
            t = 0;
            while (seen < 3 && t < 90) begin
                @(negedge clk);
                if (seen == 0 && dut.core.resetn && t == 3)       // the first instruction is a jump: registers free
                    for (i = 1; i < 16; i = i + 1) dut.core.cpuregs[i] = rec[128 + i];
                launch = dut.core.launch_next_insn;
                @(posedge clk); #1;
                if (launch) seen = seen + 1;
                t = t + 1;
            end
            if (seen == 3) begin
                $write("R %0d %h %h %h %h", n, dut.core.reg_pc, dut.pins_out, dut.oe, dut.lock_req | dut.locked);
                for (i = 1; i < 16; i = i + 1) $write(" %h", dut.core.cpuregs[i]);
                for (i = 0; i < 128; i = i + 1) if (dut.mem[i] !== rec[i]) $write(" M%0d:%h", i, dut.mem[i]);
                $write("\n");
            end else $display("H %0d", n);
            n = n + 1;
            got = $fread(rec, fd);
        end
        $finish;
    end
endmodule
