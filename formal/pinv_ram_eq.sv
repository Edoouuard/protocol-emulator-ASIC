// Formal proof: the latch memory (pinv_ram.v) behaves exactly like a
// flip-flop memory written on the rising edge, at every instant of both
// clock phases. The latches and the clock gate are modelled as latches
// (multiclock mode: the clock is a signal that toggles at every step).
// SPDX-License-Identifier: Apache-2.0
module pinv_ram_eq (
    input wire        clk,
    input wire [3:0]  we,
    input wire [1:0]  waddr,
    input wire [31:0] wdata,
    input wire [1:0]  raddr
);
    localparam WORDS = 4;
    (* gclk *) reg gstep;

    wire [31:0] rdata;
    wire [32*WORDS-1:0] q;
    wire [3:0] wr; wire [1:0] wa; wire [31:0] wd; wire [4*WORDS-1:0] en_l;
    pinv_ram #(.WORDS(WORDS)) dut (
        .clk(clk), .we(we), .waddr(waddr), .wdata(wdata), .raddr(raddr), .rdata(rdata),
        .f_q(q), .f_wr(wr), .f_wa(wa), .f_wd(wd), .f_en_l(en_l)
    );

    // Reference: a flip-flop memory written on the rising edge.
    reg [31:0] ref_mem [0:WORDS-1];
    integer k;
    always @(posedge clk)
        for (k = 0; k < 4; k = k + 1)
            if (we[k]) ref_mem[waddr][8*k +: 8] <= wdata[8*k +: 8];

    reg f_init = 1'b1;
    always @(posedge gstep) f_init <= 1'b0;

    // Environment: the clock toggles at every step; the write request comes
    // from registers, so it changes only together with a rising edge.
    always @(posedge gstep) if (!f_init) begin
        assume (clk != $past(clk));
        if (!(clk && !$past(clk)))
            assume (we == $past(we) && waddr == $past(waddr) && wdata == $past(wdata));
    end

    // Start: both memories hold the same arbitrary content, nothing in flight.
    genvar w;
    generate for (w = 0; w < WORDS; w = w + 1) begin : init
        always @(*) if (f_init) assume (q[32*w +: 32] == ref_mem[w]);
    end endgenerate
    always @(*) if (f_init) assume (wr == 4'd0 && clk == 1'b1);

    // The property: a read gives the same word, at every instant.
    always @(*) if (!f_init) assert (rdata == ref_mem[raddr]);

    // Reachability: a write followed by a read of the same word, in the same
    // cycle as the latch opens, and a later read.
    reg f_wrote;
    always @(posedge gstep) if (f_init) f_wrote <= 1'b0; else if (|wr && !clk) f_wrote <= 1'b1;
    always @(*) if (!f_init) begin
        cover (|wr && wa == raddr && clk && rdata != q[32*raddr +: 32]);   // bypass in use
        cover (f_wrote && wr == 4'd0 && !clk);
    end

    // Invariants (help induction): a byte not being written equals the
    // reference; a byte being written has its new value registered, and holds
    // it once its latch has opened (clk low).
    generate for (w = 0; w < WORDS; w = w + 1) begin : inv
        genvar b;
        for (b = 0; b < 4; b = b + 1) begin : by
            wire fly = wr[b] && wa == w;
            always @(*) if (!f_init) begin
                if (fly) begin
                    assert (ref_mem[w][8*b +: 8] == wd[8*b +: 8]);
                    if (!clk) assert (q[32*w + 8*b +: 8] == wd[8*b +: 8]);
                    if (!clk) assert (en_l[4*w + b]);
                end else begin
                    assert (q[32*w + 8*b +: 8] == ref_mem[w][8*b +: 8]);
                    if (!clk) assert (!en_l[4*w + b]);
                end
            end
        end
    end endgenerate
endmodule
