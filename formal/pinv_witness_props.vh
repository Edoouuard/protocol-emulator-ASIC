// Formal properties of the PinV witness, included inside pinv_witness only when
// PINV_WITNESS_FORMAL is defined. SPDX-License-Identifier: Apache-2.0
//
// Every input is free: the properties hold for any program and any use of the pins.

    reg f_past = 1'b0;
    always @(posedge clk) f_past <= 1'b1;
    always @(*) if (!f_past) assume (!rst_n);

    // Invariants of the state machine (needed by the induction).
    always @(*) if (f_past) begin
        assert (round <= 4'd12);
        assert (bit_no <= 4'd9);
        assert (!(sending && absorbing));
        assert (!(sending && receipt_wait));
        assert (!(absorbing && receipt_wait));
        if (sending && bit_no == 4'd9 && div != 4'd0) assert (tx);
    end

    always @(posedge clk) if (f_past && $past(rst_n)) begin
        // W1. Facts are never erased or lowered, whatever the program and the pins do.
        assert (run_cycles >= $past(run_cycles));
        assert (ops >= $past(ops));
        assert (misses >= $past(misses));
        assert (timeouts >= $past(timeouts));
        assert (loads >= $past(loads));
        assert (seq >= $past(seq));
        assert (out_events >= $past(out_events));
        assert (in_events >= $past(in_events));
        assert ((in_read & $past(in_read)) == $past(in_read));
        assert ((out_moved & $past(out_moved)) == $past(out_moved));
        assert ((in_moved & $past(in_moved)) == $past(in_moved));
        assert (!$past(key_set) || key_set);
        assert (!$past(overflow) || overflow);

        // W2. Nothing is missed: a late deadline, a timeout, a pin that is looked
        // at or an output that moves is always recorded, also in the very cycle in
        // which LOAD stops the program, and when the outputs go to the idle state.
        if ($past(ev_miss) && !(&$past(misses)))     assert (misses == $past(misses) + 16'd1);
        if ($past(ev_timeout) && !(&$past(timeouts))) assert (timeouts == $past(timeouts) + 8'd1);
        if ($past(ev_op) && !(&$past(ops)))          assert (ops == $past(ops) + 24'd1);
        assert ((in_read & $past(ev_read)) == $past(ev_read));
        assert ((out_moved & $past(level_diff)) == $past(level_diff));
        if ($past(|level_diff) && !(&$past(out_events))) assert (out_events == $past(out_events) + 24'd1);

        // W3. The challenge comes once, and only before any program.
        if (key_mode && !$past(key_mode)) assert (!$past(key_set) && !$past(loaded));
        if (key_mode) assert ($past(key_mode) || $past(is_key));

        // W4. A byte received by the loader is absorbed, or the overflow flag tells.
        if ($past(byte_wait && !take_byte)) assert (byte_wait);
        if ($past(ld_we && byte_wait && !take_byte)) assert (overflow);
        if ($past(ld_we)) assert (byte_wait && byte_q == $past(ld_data));
        if ($past(end_wait && !take_end)) assert (end_wait);

        // W5. A receipt that starts reports the facts of that very moment, and they
        // do not change on their way to the sponge.
        if ($past(take_receipt)) assert (sr[191:0] == $past(facts));
        if (absorbing && $past(absorbing)) assert (sr[191:0] == $past(sr[191:0]));
        // W6. The tag is the rate of the sponge, and nothing else follows it.
        if ($past(squeeze)) assert (sr[255:192] == $past(x0));

        // W7. The pin rests high: it only moves to send a receipt.
        if (!sending) assert (tx);
        // W8. A rise of LOAD is always answered, unless a receipt is on its way or
        // the load is the challenge.
        if ($past(load_pin && !pin_q && !is_key && !sending && !absorbing))
            assert (receipt_wait || $past(take_receipt));       // or one starts right now
        if ($past(receipt_wait && !take_receipt)) assert (receipt_wait);
    end
    always @(posedge clk) if (f_past && !$past(rst_n))
        assert (!key_set && !sending && tx && loads == 8'd0 && seq == 8'd0 && run_cycles == 32'd0);

    // Reachability, so the proofs are not vacuous.
    always @(posedge clk) if (f_past && rst_n) begin
        cover (key_set);
        cover (key_set && loads == 8'd1 && absorbing);
        cover (overflow);
        cover (sending && !tx);
        cover (misses == 16'd2 && locked && absorbing);
    end
