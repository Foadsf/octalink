model BouncingBall "A ball under gravity with inelastic impacts"
  parameter Real g(unit = "m/s2") = 9.81 "Gravitational acceleration";
  parameter Real e(min = 0, max = 1) = 0.7 "Coefficient of restitution";
  parameter Real h0(unit = "m") = 1 "Initial height";
  input Real push(unit = "m/s2") "External acceleration";
  output Real h(start = h0, fixed = true, unit = "m") "Height";
  output Integer impacts(start = 0, fixed = true) "Number of impacts so far";
protected
  Real v(start = 0, fixed = true, unit = "m/s") "Velocity";
equation
  der(h) = v;
  der(v) = push - g;
  when h <= 0 then
    reinit(v, -e*pre(v));
    impacts = pre(impacts) + 1;
  end when;
end BouncingBall;
