// The Ascon round of the witness, compared with the text of the standard
// (NIST SP 800-232): the 5-bit S-box as its table, the rotations as rotations.
// SPDX-License-Identifier: Apache-2.0
module ascon_round_eq (input wire [3:0] round, input wire [319:0] in);
    wire [319:0] out;
    ascon_round dut (.round(round), .in(in), .out(out));

    function [4:0] sbox(input [4:0] x);
        case (x)
            5'h00: sbox = 5'h04; 5'h01: sbox = 5'h0b; 5'h02: sbox = 5'h1f; 5'h03: sbox = 5'h14;
            5'h04: sbox = 5'h1a; 5'h05: sbox = 5'h15; 5'h06: sbox = 5'h09; 5'h07: sbox = 5'h02;
            5'h08: sbox = 5'h1b; 5'h09: sbox = 5'h05; 5'h0a: sbox = 5'h08; 5'h0b: sbox = 5'h12;
            5'h0c: sbox = 5'h1d; 5'h0d: sbox = 5'h03; 5'h0e: sbox = 5'h06; 5'h0f: sbox = 5'h1c;
            5'h10: sbox = 5'h1e; 5'h11: sbox = 5'h13; 5'h12: sbox = 5'h07; 5'h13: sbox = 5'h0e;
            5'h14: sbox = 5'h00; 5'h15: sbox = 5'h0d; 5'h16: sbox = 5'h11; 5'h17: sbox = 5'h18;
            5'h18: sbox = 5'h10; 5'h19: sbox = 5'h0c; 5'h1a: sbox = 5'h01; 5'h1b: sbox = 5'h19;
            5'h1c: sbox = 5'h16; 5'h1d: sbox = 5'h0a; 5'h1e: sbox = 5'h0f; 5'h1f: sbox = 5'h17;
        endcase
    endfunction
    function [63:0] ror(input [63:0] x, input integer n);
        ror = (x >> n) | (x << (64 - n));
    endfunction

    // constant of round i of 12: f0, e1, d2 ... 4b
    wire [7:0]  c  = 8'hf0 - 8'd15 * round;
    wire [63:0] x2 = in[191:128] ^ {56'd0, c};
    wire [63:0] s0, s1, s2, s3, s4;
    genvar i;
    generate for (i = 0; i < 64; i = i + 1) begin : g
        assign {s0[i], s1[i], s2[i], s3[i], s4[i]} = sbox({in[256 + i], in[192 + i], x2[i], in[64 + i], in[i]});
    end endgenerate

    always @(*) if (round < 4'd12) begin
        assert (out[319:256] == (s0 ^ ror(s0, 19) ^ ror(s0, 28)));
        assert (out[255:192] == (s1 ^ ror(s1, 61) ^ ror(s1, 39)));
        assert (out[191:128] == (s2 ^ ror(s2, 1)  ^ ror(s2, 6)));
        assert (out[127:64]  == (s3 ^ ror(s3, 10) ^ ror(s3, 17)));
        assert (out[63:0]    == (s4 ^ ror(s4, 7)  ^ ror(s4, 41)));
    end
endmodule
