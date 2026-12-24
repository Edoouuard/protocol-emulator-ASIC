// Runs the programs of fuzz_isa.py on the RTL of the chip. The image is placed in
// the memory directly (loading it through the pins is what test.py checks).
// SPDX-License-Identifier: Apache-2.0
`timescale 1ns / 1ps
module isa_tb;
    reg clk = 0, rst_n = 0;
    always #5 clk = ~clk;
    tt_um_edoouuard_protoemu dut (.ui_in(8'd0), .uo_out(), .uio_in(8'd0), .uio_out(), .uio_oe(),
                                  .ena(1'b1), .clk(clk), .rst_n(rst_n));
    integer count, n, t;
    reg [1023:0] dir, name;
    initial begin
        if (!$value$plusargs("dir=%s", dir) || !$value$plusargs("count=%d", count)) $finish;
        for (n = 0; n < count; n = n + 1) begin
            rst_n = 0;
            repeat (4) @(negedge clk);
            $sformat(name, "%0s/p%0d.hex", dir, n);
            $readmemh(name, dut.mem);
            rst_n = 1;
            force dut.loaded = 1'b1;
            t = 0;
            while (dut.mem[124] === 32'd0 && t < 5000) begin @(negedge clk); t = t + 1; end
            $display("RESULT %0d %h", n, dut.mem[124]);
            release dut.loaded;
        end
        $finish;
    end
endmodule
