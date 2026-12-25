`default_nettype none
`timescale 1ns / 1ps

/* This testbench just instantiates the module and makes some convenient wires
   that can be driven / tested by the cocotb test.py.
*/
module tb ();

  // Dump the signals to a FST file. You can view it with gtkwave or surfer.
  initial begin
    $dumpfile("tb.fst");
    $dumpvars(0, tb);
    #1;
  end

  // Wire up the inputs and outputs:
  reg clk;
  reg rst_n;
  reg ena;
  reg [7:0] ui_in;
  reg [7:0] uio_in;
  wire [7:0] uo_out;
  wire [7:0] uio_out;
  wire [7:0] uio_oe;

  // I2C bus on uio[0] (SDA) and uio[1] (SCL): open drain with pull-ups.
  // A line is low if the chip drives it low (output enabled, value 0) or
  // the simulated device (sda_dev_low / scl_dev_low) pulls it low.
  reg sda_dev_low = 1'b0;
  reg scl_dev_low = 1'b0;
  wire sda_low = ((uio_oe[0] & ~uio_out[0]) | sda_dev_low) === 1'b1;
  wire scl_low = ((uio_oe[1] & ~uio_out[1]) | scl_dev_low) === 1'b1;
  // Slow edges: a released line is only seen high after i2c_rise cycles, as
  // when the pull-up has to charge the bus. 0 = ideal bus.
  reg [7:0] i2c_rise = 8'd0;
  reg [7:0] sda_up = 8'hFF, scl_up = 8'hFF;   // cycles since the line was released
  always @(posedge clk) begin
    sda_up <= sda_low ? 8'd0 : sda_up + {7'd0, ~&sda_up};
    scl_up <= scl_low ? 8'd0 : scl_up + {7'd0, ~&scl_up};
  end
  wire sda_bus = ~sda_low & (sda_up >= i2c_rise);
  wire scl_bus = ~scl_low & (scl_up >= i2c_rise);
  wire [7:0] uio_in_bus = {uio_in[7:2], scl_bus, sda_bus};

  // Replace tt_um_edoouuard_protoemu with your module name:
  tt_um_edoouuard_protoemu user_project (
      .ui_in  (ui_in),    // Dedicated inputs
      .uo_out (uo_out),   // Dedicated outputs
      .uio_in (uio_in_bus),   // IOs: Input path
      .uio_out(uio_out),  // IOs: Output path
      .uio_oe (uio_oe),   // IOs: Enable path (active high: 0=input, 1=output)
      .ena    (ena),      // enable - goes high when design is selected
      .clk    (clk),      // clock
      .rst_n  (rst_n)     // not reset
  );

  // An output that is X or Z after the reset would be skipped by the recorders
  // of test.py: count those cycles here (checked by test_outputs_always_known).
  reg [3:0]  reset_age = 4'd0;
  reg [31:0] checked_cycles = 32'd0, unknown_cycles = 32'd0;
  always @(posedge clk) begin
    if (rst_n !== 1'b0) begin
      if (&reset_age) begin
        checked_cycles <= checked_cycles + 32'd1;
        if (^{uo_out, uio_out, uio_oe} === 1'bx) unknown_cycles <= unknown_cycles + 32'd1;
      end
    end else if (!(&reset_age)) reset_age <= reset_age + 4'd1;
  end

endmodule
