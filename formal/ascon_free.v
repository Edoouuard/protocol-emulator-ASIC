// Unconstrained stand-in for one Ascon round, used only by the formal proofs.
// SPDX-License-Identifier: Apache-2.0
module ascon_round (
    input  wire [3:0]   round,
    input  wire [319:0] in,
    output wire [319:0] out
);
    (* anyseq *) reg [319:0] f_out;
    assign out = f_out;
endmodule
