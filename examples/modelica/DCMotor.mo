model DCMotor "Permanent-magnet DC motor from Modelica Standard Library components"
  parameter Modelica.SIunits.Resistance R = 1 "Armature resistance";
  parameter Modelica.SIunits.Inductance L = 0.5 "Armature inductance";
  parameter Modelica.SIunits.ElectricalTorqueConstant k = 0.1 "Torque and back-EMF constant";
  parameter Modelica.SIunits.Inertia J = 0.01 "Rotor and load inertia";
  parameter Modelica.SIunits.RotationalDampingConstant b = 0.1 "Viscous friction";
  Modelica.Blocks.Interfaces.RealInput v "Armature voltage in V";
  Modelica.Blocks.Interfaces.RealOutput w = rotor.w "Shaft speed in rad/s";
  Modelica.Blocks.Interfaces.RealOutput i = inductor.i "Armature current in A";
protected
  Modelica.Electrical.Analog.Sources.SignalVoltage source;
  Modelica.Electrical.Analog.Basic.Resistor resistor(R = R);
  Modelica.Electrical.Analog.Basic.Inductor inductor(L = L, i(start = 0, fixed = true));
  Modelica.Electrical.Analog.Basic.EMF emf(k = k);
  Modelica.Electrical.Analog.Basic.Ground ground;
  Modelica.Mechanics.Rotational.Components.Inertia rotor(J = J, phi(start = 0, fixed = true), w(start = 0, fixed = true));
  Modelica.Mechanics.Rotational.Components.Damper friction(d = b);
  Modelica.Mechanics.Rotational.Components.Fixed housing;
equation
  connect(v, source.v);
  connect(source.p, resistor.p);
  connect(resistor.n, inductor.p);
  connect(inductor.n, emf.p);
  connect(emf.n, ground.p);
  connect(source.n, ground.p);
  connect(emf.flange, rotor.flange_a);
  connect(rotor.flange_b, friction.flange_a);
  connect(friction.flange_b, housing.flange);
end DCMotor;
