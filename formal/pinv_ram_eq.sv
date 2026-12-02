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
    wire [31:0] wd; wire [4*WORDS-1:0] gate;
    pinv_ram #(.WORDS(WORDS)) dut (
        .clk(clk), .we(we), .waddr(waddr), .wdata(wdata), .raddr(raddr), .rdata(rdata),
        .f_q(q), .f_wd(wd), .f_gate(gate)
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

    // Start: both memories hold the same arbitrary content, no gate open.
    genvar w;
    generate for (w = 0; w < WORDS; w = w + 1) begin : init
        always @(*) if (f_init) assume (q[32*w +: 32] == ref_mem[w]);
    end endgenerate
    always @(*) if (f_init) assume (gate == 0 && clk == 1'b1);

    // The property: a read gives the same word, at every instant.
    always @(*) if (!f_init) assert (rdata == ref_mem[raddr]);

    // Reachability: a write, then a read of the written word while its
    // latches are open, and a later read.
    reg f_wrote;
    always @(posedge gstep) if (f_init) f_wrote <= 1'b0; else if (|gate && clk) f_wrote <= 1'b1;
    always @(*) if (!f_init) begin
        cover (|gate && clk && gate[4*raddr] && ref_mem[raddr][7:0] != 8'h00);
        cover (f_wrote && gate == 0 && !clk);
    end

    // Invariants (help induction). Every latch equals the reference at every
    // instant. While clk is high, a gate that is open belongs to the last
    // write, whose data is registered; while clk is low, each gate follows
    // the request being made.
    reg [3:0] l_we; reg [1:0] l_wa;
    always @(posedge clk) begin l_we <= we; l_wa <= waddr; end
    generate for (w = 0; w < WORDS; w = w + 1) begin : inv
        genvar b;
        for (b = 0; b < 4; b = b + 1) begin : by
            always @(*) if (!f_init) begin
                assert (q[32*w + 8*b +: 8] == ref_mem[w][8*b +: 8]);
                if (clk) begin
                    if (gate[4*w + b]) assert (l_we[b] && l_wa == w && wd[8*b +: 8] == ref_mem[w][8*b +: 8]);
                end else
                    assert (gate[4*w + b] == (we[b] && waddr == w));
            end
        end
    end endgenerate
endmodule
