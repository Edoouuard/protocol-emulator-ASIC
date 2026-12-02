/*
 * PinV memory: WORDS x 32 bits, byte-writable, built from latches.
 * SPDX-License-Identifier: Apache-2.0
 *
 * A latch is about 55 % of the area of a flip-flop with its reset tie cell. It behaves like the flip-flop memory it
 * replaces, cycle for cycle:
 *
 *   cycle N    a write is requested (we, waddr, wdata)
 *   edge       the request is registered (wr_r, wa_r, wd_r)
 *   cycle N+1  first half: a clock gate per byte samples its enable;
 *              second half (clk low): the selected byte latches are
 *              transparent and take wd_r; they close at the next rising edge
 *   reads      combinational. During cycle N+1 a read of the word being
 *              written gets the new bytes from wd_r (bypass), so from cycle
 *              N+1 on every read sees the write, as with flip-flops.
 *
 * formal/pinv_ram_eq.sv proves this equivalence, with the latches modelled
 * at the level of the cells (both phases of the clock).
 *
 * Under LibreLane (__librelane__) the IHP cells are instantiated directly:
 * per byte, a clock gate made of a latch and an AND gate (the structure of an
 * integrated clock gate), and eight sg13cmos5l_dlhq_1 latches (transparent
 * when GATE is high). Elsewhere the same structure is described as latches.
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
    output wire [3:0]    f_wr, output wire [AW-1:0] f_wa, output wire [31:0] f_wd,
    output wire [4*WORDS-1:0]  f_en_l
`endif
);
    // Write request, registered: stable for the whole next cycle.
    reg [3:0]    wr_r;
    reg [AW-1:0] wa_r;
    reg [31:0]   wd_r;
    always @(posedge clk) begin
        wr_r <= we;
        wa_r <= waddr;
        wd_r <= wdata;
    end

    wire clk_n = ~clk;              // the latches open while clk is low

    wire [31:0] q [0:WORDS-1];
    genvar w, b, i;
    generate
        for (w = 0; w < WORDS; w = w + 1) begin : word
            for (b = 0; b < 4; b = b + 1) begin : byte_
                wire en = wr_r[b] && wa_r == w;
                wire gclk;
`ifdef __librelane__
                // Clock gate built from ordinary cells (the integrated one,
                // lgcp_1, is marked dont_use in the IHP library): the enable is
                // held by a latch while clk is low, so gclk cannot glitch.
                wire en_l;
                sg13cmos5l_dlhq_1 en_latch (.Q(en_l), .D(en), .GATE(clk));
                sg13cmos5l_and2_1 en_and (.X(gclk), .A(clk_n), .B(en_l));
                for (i = 0; i < 8; i = i + 1) begin : bit_
                    sg13cmos5l_dlhq_1 l (.Q(q[w][8*b+i]), .D(wd_r[8*b+i]), .GATE(gclk));
                end
`else
                // Same structure, as latches: the gate's enable is held while
                // clk_n is high, and the byte is transparent while gclk is high.
                reg en_l;
                reg [7:0] m;
                always @* if (!clk_n) en_l = en;
                assign gclk = clk_n & en_l;
                always @* if (gclk) m = wd_r[8*b +: 8];
                assign q[w][8*b +: 8] = m;
`ifdef PINV_RAM_FORMAL
                assign f_en_l[4*w + b] = en_l;
`endif
`endif
            end
        end
    endgenerate

`ifdef PINV_RAM_FORMAL
    for (w = 0; w < WORDS; w = w + 1) begin : fq
        assign f_q[32*w +: 32] = q[w];
    end
    assign f_wr = wr_r;
    assign f_wa = wa_r;
    assign f_wd = wd_r;
`endif

    // Read, with the write in flight forwarded byte by byte.
    wire [31:0] raw = q[raddr];
    wire        hit = wa_r == raddr;
    assign rdata = {hit && wr_r[3] ? wd_r[31:24] : raw[31:24],
                    hit && wr_r[2] ? wd_r[23:16] : raw[23:16],
                    hit && wr_r[1] ? wd_r[15:8]  : raw[15:8],
                    hit && wr_r[0] ? wd_r[7:0]   : raw[7:0]};
endmodule
