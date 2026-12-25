// Formal properties of the PinV top level: program loading and core reset.
// Included inside tt_um_edoouuard_protoemu only when PINV_TOP_FORMAL is defined.
// SPDX-License-Identifier: Apache-2.0
//
// All pins are unconstrained: any sequence a board, a bug or an attacker
// could put on LOAD, SCK and MOSI is covered.

    reg f_past = 1'b0;
    always @(posedge clk) f_past <= 1'b1;
    // The chip is reset for at least 3 cycles at power-up (the Tiny Tapeout
    // board holds rst_n low far longer): enough for every register that feeds
    // the reset logic to settle.
    reg [1:0] f_age = 2'd0;
    always @(posedge clk) if (f_age != 2'd3) f_age <= f_age + 2'd1;
    always @(*) if (f_age != 2'd3) assume (!rst_n);

    reg [15:0] f_pins1, f_pins2;    // the pins one and two cycles ago
    always @(posedge clk) begin f_pins1 <= {uio_in, ui_in}; f_pins2 <= f_pins1; end

    always @(posedge clk) if (f_past) begin
        // T1. The loader never writes memory while the program runs:
        // every loader write happens while the core is held in reset.
        if (ld_we) assert (!core_resetn);

        // T2. While LOAD is high (after synchronisation), the core is held in reset.
        if ($past(load)) assert (!core_resetn);

        // T3. When LOAD is low, a program has been loaded and the chip is out of
        // reset, the core runs.
        if ($past(!load && rst_n && loaded)) assert (core_resetn);
        // T4. The core never runs before a program has been loaded (after power-up
        // the memory holds random values, which must never execute).
        if (core_resetn) assert ($past(loaded));
        if (!$past(rst_n)) assert (!loaded);

        // S1. A challenge never reaches the memory, so no program can read it, and
        // nothing runs because of it.
        if (key_mode && ld_we) assert (!mem_we);
        if ($past(key_mode && !loaded)) assert (!loaded);
        // S2. The witness pin belongs to the witness.
        assert (uo_out[7] == witness_tx);

        // S3. The program's pins are the pins of the chip.
        assert (uo_out[6:0] == pins_out[6:0] && uio_out == pins_out[15:8] && uio_oe == oe);
        // S4. The witness is told what really happens: every byte the loader receives,
        // the state of the chip, the events of the pin unit...
        assert (f_told[65:48] == {in_s2[7], in_s2[7] && !locked, in_s2[6], ld_we, ld_data,
                                  loaded, locked, core_resetn, ev_op, ev_miss, ev_timeout});
        assert (f_told[47:32] == ev_read);
        // ...the input pins, two cycles later (synchronisers), and the levels the chip
        // drives: an output that is not enabled is released, so it reads 1.
        if (f_age >= 2'd2) assert (f_told[31:16] == f_pins2);
        assert (f_told[15:0] == {uio_out[7] | !uio_oe[7], uio_out[6] | !uio_oe[6],
                                 uio_out[5] | !uio_oe[5], uio_out[4] | !uio_oe[4],
                                 uio_out[3] | !uio_oe[3], uio_out[2] | !uio_oe[2],
                                 uio_out[1] | !uio_oe[1], uio_out[0] | !uio_oe[0],
                                 1'b0, uo_out[6:0]});

        // K1. Once locked, the chip stays locked until it is reset.
        if ($past(locked) && $past(rst_n)) assert (locked);
        if (!$past(rst_n)) assert (!locked);
        // K2. Once locked, the LOAD pin has no effect: whatever it does, the loader
        // never writes and the core is never stopped. The program can neither be
        // replaced nor halted from outside until the next reset.
        if ($past(locked)) assert (!ld_we);
        if ($past(locked) && $past(rst_n)) assert (core_resetn);
        // Locking is only possible once a program runs.
        if (locked) assert (loaded);
    end

    // Covers (reachability, so the proof is not vacuous). Loader writes themselves
    // are covered by formal/pinv_loader.sby.
    always @(posedge clk) if (f_past && rst_n) begin
        cover ($past(load) && !core_resetn);            // held in reset by LOAD
        cover ($past(!core_resetn) && core_resetn);     // core released after loading
        cover (key_mode && ld_we);                      // a challenge byte arrives
        cover (locked && $past(in_s2[7]) && core_resetn); // LOAD high but ignored
    end
