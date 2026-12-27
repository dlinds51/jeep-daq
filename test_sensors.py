import time
import board
from adafruit_ina260 import INA260


i2c = board.I2C()
addresses = [0x40, 0x41, 0x44, 0x45]
sensors = [INA260(i2c, address=addr) for addr in addresses]

print("Four-channel DAQ initialized")

try:
    while True:
        voltages = [sensor.voltage for sensor in sensors]
        print(" | ".join(
            f"CH{i+1}: {v:7.4f} V"
            for i, v in enumerate(voltages)
        ))
        time.sleep(0.25)
except KeyboardInterrupt:
    print("\nDAQ stopped")
