// Demonstration circuit for the cycle dimension of the SEU fault space.
//
// `out` is forced to zero while `rst` is high, while the internal counter keeps
// its state.  A transient fault injected during the reset/init window is
// therefore invisible at the output; the same fault injected after reset
// release reaches `out` and must be kept.
//
// Expected result with 3 reset cycles and --inject-cycles 0-5:
//   cycles 0,1,2  -> PRUNED (masked by rst)
//   cycles 3,4,5  -> KEEP   (observable after reset release)
module masked_counter(
    input wire clk,
    input wire rst,
    input wire en,
    output wire [3:0] out
);
    reg [3:0] count;

    always @(posedge clk) begin
        if (rst) begin
            count <= 4'b0000;
        end else if (en) begin
            count <= count + 1'b1;
        end
    end

    // Observation mask: during reset the output is held at zero, so a
    // single-cycle fault on `count` cannot be seen in this window.
    assign out = rst ? 4'b0000 : count;
endmodule
