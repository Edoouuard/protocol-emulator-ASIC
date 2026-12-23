// Formal properties of the PinV witness, included inside pinv_witness only when
// PINV_WITNESS_FORMAL is defined. SPDX-License-Identifier: Apache-2.0
//
// Every input is free: the properties hold for any program and any use of the pins.

    reg f_past = 1'b0;
    always @(posedge clk) f_past <= 1'b1;
    always @(*) if (!f_past) assume (!rst_n);

    // Ghost state. Rounds the sponge still owes: 12 after each full block, each end
    // of load and each word of a receipt.
    reg [3:0] f_todo;
    always @(posedge clk)
        if (!rst_n)                                                         f_todo <= 4'd0;
        else if ((take_byte && pos == 3'd7) || take_end || take_block)      f_todo <= 4'd12;
        else if (f_todo != 4'd0)                                            f_todo <= f_todo - 4'd1;
    // Did the byte that waits come after an end of load, a receipt, that also wait?
    wire f_queue = (end_wait && !take_end) || (receipt_wait && !take_receipt);
    reg  f_after_end, f_after_receipt;
    always @(posedge clk)
        if (!rst_n) {f_after_end, f_after_receipt} <= 2'b00;
        else if (ld_we && !(byte_wait && !take_byte)) begin
            f_after_end     <= end_wait && !take_end;
            f_after_receipt <= receipt_wait && !take_receipt;
        end

    // Did the end that waits come after a receipt that also waits?
    reg f_end_after_receipt;
    always @(posedge clk)
        if (!rst_n) f_end_after_receipt <= 1'b0;
        else if (load_end && open && !(end_wait && !take_end))
            f_end_after_receipt <= receipt_wait && !take_receipt;

    // W10. Twelve rounds, numbered 0 to 11, and nothing enters or leaves before the last.
    always @(*) if (f_past) begin
        assert (round == 4'd12 - f_todo);
        if (take_byte || take_end || take_block || take_receipt || squeeze) assert (f_todo == 4'd0);
    end

    // Invariants of the state machine (needed by the induction).
    always @(*) if (f_past) begin
        assert (round <= 4'd12);
        assert (bit_no <= 4'd9);
        assert (!(sending && absorbing));
        assert (!(sending && receipt_wait));
        assert (!(absorbing && receipt_wait));
        if (byte_wait) assert (!f_after_end && !f_after_receipt);
        if (end_wait)  assert (!f_end_after_receipt);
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
        // ...nor while the challenge itself is not closed yet.
        if ($past(load_rise && open)) assert (!key_mode);

        // W4. A byte received by the loader is absorbed, or the overflow flag tells.
        // It is refused, with the flag, only if the end of the load before it or a
        // receipt still waits (R1); a byte that was already there is then kept.
        if ($past(byte_wait && !take_byte)) assert (byte_wait);
        if ($past(ld_we && byte_wait && !take_byte)) assert (overflow);
        if ($past(ld_we && !f_queue)) assert (byte_wait && byte_q == $past(ld_data));
        if ($past(ld_we && f_queue))  assert (overflow && byte_q == $past(byte_q));
        if (!$past(ld_we))            assert (byte_q == $past(byte_q));
        if ($past(end_wait && !take_end)) assert (end_wait);

        // W5. A receipt that starts reports the facts of that very moment, and they
        // do not change on their way to the sponge.
        if ($past(take_receipt)) assert (sr[191:0] == $past(facts));
        if (absorbing && $past(absorbing)) assert (sr[191:0] == $past(sr[191:0]));
        // W6. The tag is the rate of the sponge, and nothing else follows it.
        if ($past(squeeze)) assert (sr[255:192] == $past(x0));

        // R1. The sponge sees things in the order in which they happened: a byte never
        // overtakes the end of an earlier load or a receipt requested before it came,
        // and these two never overtake a byte that came before them.
        if ($past(take_byte))    assert (!$past(f_after_end && end_wait) && !$past(f_after_receipt && receipt_wait));
        if ($past(take_end))     assert (!$past(byte_wait) && !$past(f_end_after_receipt && receipt_wait));
        if ($past(take_receipt)) assert (!$past(byte_wait) && !$past(end_wait));

        // W9. What the sponge does in one cycle, and nothing else.
        // A byte is XORed into the rate, at its place.
        if ($past(take_byte))
            assert ({x0, x1, x2, x3, x4} == $past({x0 ^ ({56'd0, byte_q} << (8 * pos)), x1, x2, x3, x4})
                    && pos == $past(pos) + 3'd1);
        // The end of a load is padding 01 and a domain: 1 for a challenge, 2 for a program.
        else if ($past(take_end))
            assert ({x0, x1, x2, x3, x4} == $past({x0 ^ (64'd1 << (8 * pos)), x1, x2, x3, x4 ^ {62'd0, end_dom}})
                    && pos == 3'd0);
        // A receipt is three words, the last one with domain 3.
        else if ($past(take_block))
            assert ({x0, x1, x2, x3, x4} == $past({x0 ^ sr[64 * block +: 64], x1, x2, x3,
                                                   x4 ^ (block == 2'd2 ? 64'd3 : 64'd0)})
                    && block == $past(block) + 2'd1 && pos == $past(pos));
        else if ($past(f_todo != 4'd0))
            assert ({x0, x1, x2, x3, x4} == $past(p) && pos == $past(pos));
        else
            assert ({x0, x1, x2, x3, x4} == $past({x0, x1, x2, x3, x4}) && pos == $past(pos));
        // Every load is closed, with its own domain; an end that comes too early is
        // refused with the flag, and the one that waits is kept as it is.
        if ($past(load_end && open && !f_queue))
            assert (end_wait && end_dom == ($past(key_mode) ? 2'd1 : 2'd2));
        if ($past(load_end && open && f_queue)) assert (overflow);
        if (!$past(load_end && open && !f_queue)) assert (end_dom == $past(end_dom));
        if ($past(take_receipt))     assert (absorbing && block == 2'd0);
        if ($past(absorbing) && !absorbing) assert ($past(squeeze && block == 2'd3));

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
        cover (ld_we && f_queue);                       // a byte that comes too early
        cover (sending && !tx);
        cover (misses == 16'd2 && locked && absorbing);
    end
