/*
 * PinV memory: WORDS x 32 bits, byte-writable, built from latches.
 * SPDX-License-Identifier: Apache-2.0
 *
 * A latch is about 55 % of the area of a flip-flop with its reset tie cell.
 * This memory behaves like the flip-flop memory it replaces, cycle for cycle:
 *
 *   cycle N    a write is requested (we, waddr, wdata, from registers)
 *              a clock gate per byte samples its enable while clk is low
 *   edge       wdata is registered (wd_r)
 *   cycle N+1  high phase: the selected byte latches are transparent and
 *              take wd_r; they close at the falling edge, half a cycle
 *              before wd_r can change again (no hold race)
 *   reads      combinational: from cycle N+1 on, a read of the word sees the
 *              new bytes through the open latch, as with flip-flops
 *
 * formal/pinv_ram_eq.sv proves this equivalence, with the latches and clock
 * gates modelled as latches over both phases of the clock.
 *
 * Under LibreLane (__librelane__) the IHP cells are instantiated directly:
 * sg13cmos5l_lgcp_1, the integrated clock gate (characterised as such:
 * clock_gating_integrated_cell latch_posedge, with its setup and hold checks;
 * marked dont_use only so that tools do not insert it on their own), and
 * sg13cmos5l_dlhq_1 latches, transparent when GATE is high. Elsewhere the
 * same structure is described with latches.
 */
`default_nettype none

module pinv_ram #(
    parameter WORDS = 128,
    parameter AW    = $clog2(WORDS)
) (
    input  wire          clk,
    input  wire [3:0]    we,        // byte write enables
    input  wire [AW-1:0] waddr,
    input  wire [31:0]   wdata,
    input  wire [AW-1:0] raddr,
    output wire [31:0]   rdata
`ifdef PINV_RAM_FORMAL
    ,
    output wire [32*WORDS-1:0] f_q,      // every latch, for the equivalence proof
    output wire [31:0]   f_wd,
    output wire [4*WORDS-1:0]  f_gate
`endif
);
    // Write data, registered: stable from this edge to the next one.
    reg [31:0] wd_r;
    always @(posedge clk) wd_r <= wdata;

    wire [31:0] q [0:WORDS-1];
    genvar w, b, i;
    generate
        for (w = 0; w < WORDS; w = w + 1) begin : word
            for (b = 0; b < 4; b = b + 1) begin : byte_
                wire en = we[b] && waddr == w;
                wire gclk;
`ifdef __librelane__
                sg13cmos5l_lgcp_1 icg (.GCLK(gclk), .CLK(clk), .GATE(en));
                for (i = 0; i < 8; i = i + 1) begin : bit_
                    sg13cmos5l_dlhq_1 l (.Q(q[w][8*b+i]), .D(wd_r[8*b+i]), .GATE(gclk));
                end
`else
                // Same structure, as latches: the gate holds its enable while
                // clk is high; the byte is transparent while gclk is high.
                reg en_l;
                reg [7:0] m;
                always @* if (!clk) en_l = en;
                assign gclk = clk & en_l;
                always @* if (gclk) m = wd_r[8*b +: 8];
                assign q[w][8*b +: 8] = m;
`ifdef PINV_RAM_FORMAL
                assign f_gate[4*w + b] = en_l;
`endif
`endif
            end
        end
    endgenerate

`ifdef PINV_RAM_FORMAL
    for (w = 0; w < WORDS; w = w + 1) begin : fq
        assign f_q[32*w +: 32] = q[w];
    end
    assign f_wd = wd_r;
`endif

    assign rdata = q[raddr];
endmodule
