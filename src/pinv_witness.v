/*
 * PinV witness: a flight recorder the program can neither read, write nor stop.
 * Copyright (c) 2026 Edouard Guillermain
 * SPDX-License-Identifier: Apache-2.0
 *
 * When an automated agent (an LLM, for example) writes the programs, "it
 * worked" is a claim by the agent. The witness gives whoever checks the work
 * a second, independent account, written by the hardware:
 *
 *   - which bytes were loaded, in which order, how many times;
 *   - what really happened: deadlines missed, waits that gave up, pins that
 *     moved, pins the program looked at, cycles run, PinV instructions done.
 *
 * All of it goes into one running Ascon-p[12] sponge, started with a secret
 * challenge the evaluator loads first. A receipt is 24 bytes of facts and an
 * 8-byte tag squeezed from the sponge. Without the challenge nobody can make
 * a valid receipt; changing a fact, a program or the order, or hiding a load
 * or an earlier receipt, makes every later tag wrong. tools/pinv_receipt.py
 * checks them. See docs/witness.md for what this does and does not prove.
 *
 * Protocol (LOAD, SCK, MOSI are the loader pins):
 *   challenge  raise LOAD with SCK high, once, before the first program: the
 *              bytes go to the sponge only, never to memory
 *   program    an ordinary load; its bytes also go to the sponge
 *   receipt    every rise of LOAD sends one on TX (uo_out[7], 8N1, clk/16),
 *              even when the program is locked; it does not disturb the program
 *
 * Sponge: 320-bit state, rate = x0 (8 bytes, little-endian). An operation is
 * absorbed byte by byte, closed by 0x01 padding and a domain in x4. The
 * permutation is the one of NIST SP 800-232; this mode is our own.
 */

`default_nettype none

module pinv_witness (
    input  wire        clk,
    input  wire        rst_n,

    input  wire        load_pin,    // LOAD as seen on the pin, even when locked
    input  wire        load,        // LOAD as obeyed by the chip
    input  wire        sck,
    input  wire        ld_we,       // the loader received a byte
    input  wire [7:0]  ld_data,
    input  wire        loaded,      // a program has been loaded since reset
    input  wire        locked,
    input  wire        running,     // the core is out of reset

    input  wire        ev_op,       // a PinV instruction completed
    input  wire        ev_miss,     // ...after its deadline
    input  wire        ev_timeout,  // ...a WAIT.PIN gave up
    input  wire [15:0] ev_read,     // ...pins it looked at
    input  wire [15:0] pins_in,
    input  wire [15:0] pins_level,  // levels driven by the chip (released = 1)

    output reg         key_mode,    // this load is a challenge: keep it out of memory
    output wire        tx
`ifdef PINV_TOP_FORMAL
    , output wire [65:0] f_told     // what the top level says, for its proof only
`endif
);

    localparam [2:0]  VERSION = 3'd1;
    localparam [63:0] IV = 64'h3174_6977_566e_6950;    // "PinVwit1", little-endian
    localparam [1:0]  DOM_KEY = 2'd1, DOM_IMAGE = 2'd2, DOM_RECEIPT = 2'd3;

    // ---- Facts ---------------------------------------------------------
    // They only grow (and saturate); only a chip reset clears them.
    reg        key_set, overflow;
    reg [7:0]  seq, loads, timeouts;
    reg [15:0] misses, in_read, out_moved, in_moved, in_events;
    reg [31:0] run_cycles;
    reg [23:0] ops, out_events;

    reg [15:0] in_q, level_q;
    wire [15:0] in_diff    = pins_in ^ in_q;
    wire [15:0] level_diff = pins_level ^ level_q;

    always @(posedge clk) begin
        in_q    <= pins_in;
        level_q <= pins_level;
        if (!rst_n) begin
            timeouts <= 8'd0;  misses <= 16'd0;    in_read <= 16'd0;
            out_moved <= 16'd0; in_moved <= 16'd0; in_events <= 16'd0;
            run_cycles <= 32'd0; ops <= 24'd0;     out_events <= 24'd0;
        end else begin
            // Not gated by `running`: these events arrive one cycle after what they
            // report, so the last cycle before LOAD stops the program would be lost.
            // Outputs also move by themselves, to the idle state, when it stops.
            if (ev_op      && ~&ops)      ops      <= ops + 24'd1;
            if (ev_miss    && ~&misses)   misses   <= misses + 16'd1;
            if (ev_timeout && ~&timeouts) timeouts <= timeouts + 8'd1;
            if (|level_diff && ~&out_events) out_events <= out_events + 24'd1;
            in_read   <= in_read   | ev_read;
            out_moved <= out_moved | level_diff;
            if (running) begin
                if (~&run_cycles) run_cycles <= run_cycles + 32'd1;
                if (|in_diff    && ~&in_events)  in_events  <= in_events + 16'd1;
                in_moved <= in_moved | in_diff;
            end
        end
    end

    wire [191:0] facts = {in_events, out_events, ops, run_cycles, in_moved, out_moved,
                          in_read, misses, timeouts, loads, seq,
                          VERSION, overflow, loaded, running, locked, key_set};

    // ---- Requests from the loader pins ----------------------------------
    reg  load_q, load_q2, pin_q;
    reg  open;                      // the current load has absorbed at least a byte
    reg  byte_wait, end_wait, receipt_wait;
    reg  [7:0] byte_q;
    reg  [1:0] end_dom;
    reg  sending, absorbing;        // a receipt is on TX / goes through the sponge
    wire load_rise = load && !load_q;
    wire load_end  = !load_q && load_q2;    // one cycle late: after the last byte
    wire is_key    = load_rise && sck && !key_set && !loaded && !open;  // open: another load ends right now

    // ---- Sponge ----------------------------------------------------------
    reg [63:0]  x0, x1, x2, x3, x4;
    reg [3:0]   round;              // 12 = idle
    reg [2:0]   pos;                // next byte of the rate
    reg [1:0]   block;              // block of the receipt, 3 = squeeze
    reg [255:0] sr;                 // receipt being absorbed, then sent
    wire        idle = round == 4'd12;

    wire [319:0] p;
    ascon_round u_round (.round(round), .in({x0, x1, x2, x3, x4}), .out(p));

    wire take_byte    = idle && !absorbing && byte_wait;
    wire take_end     = idle && !absorbing && !byte_wait && end_wait;
    wire take_receipt = idle && !absorbing && !byte_wait && !end_wait && receipt_wait;
    wire take_block   = idle && absorbing && block != 2'd3;
    wire squeeze      = idle && absorbing && block == 2'd3;
    // The end of a load, or the receipt that follows it, still waits for the sponge:
    // a byte or an end that arrives now belongs to the next load and must not
    // overtake it. It is dropped, and the overflow flag says so.
    wire too_early    = (end_wait && !take_end) || (receipt_wait && !take_receipt);

    always @(posedge clk) begin
        if (!rst_n) begin
            x0 <= IV; x1 <= 64'd0; x2 <= 64'd0; x3 <= 64'd0; x4 <= 64'd0;
            round <= 4'd12;
            pos   <= 3'd0;
        end else if (!idle) begin
            {x0, x1, x2, x3, x4} <= p;
            round <= round + 4'd1;
        end else if (take_byte) begin
            x0  <= x0 ^ ({56'd0, byte_q} << {pos, 3'd0});
            pos <= pos + 3'd1;
            if (pos == 3'd7) round <= 4'd0;
        end else if (take_end) begin
            x0  <= x0 ^ (64'd1 << {pos, 3'd0});
            x4  <= x4 ^ {62'd0, end_dom};
            pos <= 3'd0;
            round <= 4'd0;
        end else if (take_block) begin
            x0 <= x0 ^ (block == 2'd0 ? sr[63:0] : block == 2'd1 ? sr[127:64] : sr[191:128]);
            if (block == 2'd2) x4 <= x4 ^ {62'd0, DOM_RECEIPT};
            round <= 4'd0;
        end
    end

    always @(posedge clk) begin
        if (!rst_n) begin
            load_q <= 1'b0; load_q2 <= 1'b0; pin_q <= 1'b0;
            key_mode <= 1'b0; key_set <= 1'b0; overflow <= 1'b0;
            open <= 1'b0; byte_wait <= 1'b0; end_wait <= 1'b0; receipt_wait <= 1'b0;
            byte_q <= 8'd0; end_dom <= 2'd0;
            absorbing <= 1'b0; block <= 2'd0;
            seq <= 8'd0; loads <= 8'd0;
        end else begin
            load_q  <= load;
            load_q2 <= load_q;
            pin_q   <= load_pin;

            if (load_rise) key_mode <= is_key;

            if (take_byte) byte_wait <= 1'b0;
            if (ld_we) begin
                if (!too_early) begin
                    byte_q    <= ld_data;
                    byte_wait <= 1'b1;
                end
                open      <= 1'b1;
                if (too_early || (byte_wait && !take_byte)) overflow <= 1'b1;
                if (!open && !key_mode && ~&loads) loads <= loads + 8'd1;
            end

            if (take_end) end_wait <= 1'b0;
            if (load_end && open) begin
                open     <= 1'b0;
                if (!too_early) begin
                    end_wait <= 1'b1;
                    end_dom  <= key_mode ? DOM_KEY : DOM_IMAGE;
                end
                if (key_mode) key_set <= 1'b1;
                if (too_early) overflow <= 1'b1;
            end

            // A receipt at every rise of the pin, unless one is still being sent.
            if (load_pin && !pin_q && !is_key && !sending && !absorbing) receipt_wait <= 1'b1;
            if (take_receipt) begin
                receipt_wait <= 1'b0;
                absorbing    <= 1'b1;
                block        <= 2'd0;
                if (~&seq) seq <= seq + 8'd1;
            end
            if (take_block) block     <= block + 2'd1;
            if (squeeze)    absorbing <= 1'b0;
        end
    end

    // ---- Transmitter: 32 bytes, 8N1, 16 cycles per bit ---------------------
    reg [3:0] div;
    reg [3:0] bit_no;               // 0 = start, 1..8 = data, 9 = stop
    reg [4:0] byte_no;
    reg       tx_q;
    assign tx = tx_q;

    always @(posedge clk) begin
        if (!rst_n) begin
            sending <= 1'b0; tx_q <= 1'b1;
            div <= 4'd0; bit_no <= 4'd0; byte_no <= 5'd0;
        end else if (squeeze) begin
            sending <= 1'b1;
            div <= 4'd0; bit_no <= 4'd0; byte_no <= 5'd0;
        end else if (sending) begin
            tx_q <= bit_no == 4'd0 ? 1'b0 : bit_no == 4'd9 ? 1'b1 : sr[0];
            div  <= div + 4'd1;
            if (&div) begin
                if (bit_no == 4'd9) begin
                    bit_no  <= 4'd0;
                    byte_no <= byte_no + 5'd1;
                    if (&byte_no) sending <= 1'b0;
                end else
                    bit_no <= bit_no + 4'd1;
            end
        end
        if (take_receipt)  sr <= {64'd0, facts};
        else if (squeeze)  sr[255:192] <= x0;
        else if (sending && &div && bit_no != 4'd0 && bit_no != 4'd9) sr <= {1'b0, sr[255:1]};
    end

`ifdef PINV_TOP_FORMAL
    assign f_told = {load_pin, load, sck, ld_we, ld_data, loaded, locked, running,
                     ev_op, ev_miss, ev_timeout, ev_read, pins_in, pins_level};
`endif

`ifdef PINV_WITNESS_FORMAL
`include "pinv_witness_props.vh"
`endif

endmodule

`ifndef ASCON_FREE      // the formal proofs put an unknown function here
// One round of the Ascon permutation (NIST SP 800-232), combinational.
module ascon_round (
    input  wire [3:0]   round,
    input  wire [319:0] in,
    output wire [319:0] out
);
    wire [63:0] a0, a1, a2, a3, a4;
    assign {a0, a1, a2, a3, a4} = in;
    // constant addition and first half of the S-box
    wire [63:0] c2 = a2 ^ {56'd0, ~round, round};
    wire [63:0] b0 = a0 ^ a4, b4 = a4 ^ a3, b2 = c2 ^ a1;
    // chi
    wire [63:0] t0 = b0 ^ (~a1 & b2);
    wire [63:0] t1 = a1 ^ (~b2 & a3);
    wire [63:0] t2 = b2 ^ (~a3 & b4);
    wire [63:0] t3 = a3 ^ (~b4 & b0);
    wire [63:0] t4 = b4 ^ (~b0 & a1);
    // second half
    wire [63:0] s0 = t0 ^ t4, s1 = t1 ^ t0, s2 = ~t2, s3 = t3 ^ t2, s4 = t4;
    // linear diffusion: right rotations
    assign out = {
        s0 ^ {s0[18:0], s0[63:19]} ^ {s0[27:0], s0[63:28]},
        s1 ^ {s1[60:0], s1[63:61]} ^ {s1[38:0], s1[63:39]},
        s2 ^ {s2[0],    s2[63:1]}  ^ {s2[5:0],  s2[63:6]},
        s3 ^ {s3[9:0],  s3[63:10]} ^ {s3[16:0], s3[63:17]},
        s4 ^ {s4[6:0],  s4[63:7]}  ^ {s4[40:0], s4[63:41]}};
endmodule
`endif
