// A logical AND of two GPIO lines, loaded with "include @gpio_and_gate.cs" the
// same way fixture.py loads udp_frame_bridge.cs (case T4-10). Renode's built-in
// GPIOConnector joins one source pin to one destination pin; the fixture needs
// the board under test's DO n to reach the reference board's DI n only through
// relay RY n's contact (PORTTOOL-FLOW.md C.3.6 "DO、继电器一条链", C.3.7): the
// reference DI may read high only while the DO is high AND the relay is
// energised. This external joins two sources (DO and RY, both outputs on the
// board under test) to one destination (a reference DI input) through an AND,
// which no stock Renode object does. Cross-machine forwarding is the same call
// GPIOConnector makes, so it carries across the two machines the same way.
using System.Collections.Generic;
using Antmicro.Renode.Core;
using Antmicro.Renode.Peripherals;

namespace Antmicro.Renode.Peripherals.Miscellaneous
{
    public static class GpioAndGateExtensions
    {
        public static void CreateGpioAndGate(this Emulation emulation, string name)
        {
            emulation.ExternalsManager.AddExternal(new GpioAndGate(), name);
        }
    }

    // Two inputs (0 and 1) and one destination pin; the destination follows
    // input 0 AND input 1. AddSource wires a source GPIO output pin to one of
    // the inputs; SelectDestinationPin names the receiver and pin to drive.
    public class GpioAndGate : IExternal, IGPIOReceiver
    {
        public void AddSource(INumberedGPIOOutput peripheral, int pin, int input)
        {
            peripheral.Connections[pin].Connect(this, input);
        }

        public void SelectDestinationPin(IGPIOReceiver peripheral, int pin)
        {
            destination = peripheral;
            destinationPin = pin;
            Propagate();
        }

        public void OnGPIO(int number, bool value)
        {
            state[number] = value;
            Propagate();
        }

        public void Reset()
        {
            state[0] = false;
            state[1] = false;
            Propagate();
        }

        private void Propagate()
        {
            if(destination != null)
            {
                destination.OnGPIO(destinationPin, state[0] && state[1]);
            }
        }

        private IGPIOReceiver destination;
        private int destinationPin;
        private readonly Dictionary<int, bool> state = new Dictionary<int, bool> { { 0, false }, { 1, false } };
    }
}
