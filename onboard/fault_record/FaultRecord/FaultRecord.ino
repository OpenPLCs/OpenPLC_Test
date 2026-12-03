// T3-26: a fault stops the board (decision 208) and its record survives RESET.
// At start every output is switched on: DO1..DO8 and RY1..RY6. 'F' on USB
// Serial writes to an unmapped address, raising a BusFault. The core must then
// log [sys][FAULT], switch every output off, blink LED3 and stay stopped --
// no reset. run_fault_record.py checks that over SWD, presses RESET over the
// ST-Link and reads the record back.
OPENPLC_APP_VERSION(1, 0, 0);

const int outputs[] = {DOUT_1, DOUT_2, DOUT_3, DOUT_4, DOUT_5, DOUT_6, DOUT_7, DOUT_8,
                       REL_1, REL_2, REL_3, REL_4, REL_5, REL_6};

void setup() {
  Serial.begin(115200);
  for (int pin : outputs) {
    pinMode(pin, OUTPUT);
    digitalWrite(pin, HIGH);
  }
}

void loop() {
  if (Serial.available() > 0 && Serial.read() == 'F') {
    *(volatile uint32_t *)0xA0000000UL = 1U;   // reserved in the H743 memory map
  }
  delay(10);
}
