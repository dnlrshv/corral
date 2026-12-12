// Minimal QMI8658 accelerometer driver: enough to tell which way is up.
#include "imu.h"

#include <Arduino.h>
#include <Wire.h>

namespace {
constexpr int PIN_SDA = 15, PIN_SCL = 7;
constexpr uint8_t REG_WHO_AM_I = 0x00, REG_CTRL1 = 0x02, REG_CTRL2 = 0x03, REG_CTRL7 = 0x08, REG_AX_L = 0x35,
                  REG_RESET = 0x60;
constexpr uint8_t CHIP_ID = 0x05;
constexpr float LSB_PER_G = 8192.0f;  // +-4 g range
uint8_t g_addr = 0;

bool writeReg(uint8_t reg, uint8_t value) {
  Wire.beginTransmission(g_addr);
  Wire.write(reg);
  Wire.write(value);
  return Wire.endTransmission() == 0;
}

bool readRegs(uint8_t reg, uint8_t *out, size_t n) {
  Wire.beginTransmission(g_addr);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(g_addr, (uint8_t)n) != n) return false;
  for (size_t i = 0; i < n; ++i) out[i] = Wire.read();
  return true;
}
}  // namespace

bool imuBegin() {
  Wire.begin(PIN_SDA, PIN_SCL, 400000);
  for (uint8_t addr : {0x6B, 0x6A}) {
    g_addr = addr;
    uint8_t id = 0;
    if (readRegs(REG_WHO_AM_I, &id, 1) && id == CHIP_ID) {
      writeReg(REG_RESET, 0xB0);
      delay(20);
      writeReg(REG_CTRL1, 0x40);  // register auto-increment, little endian
      writeReg(REG_CTRL2, 0x16);  // +-4 g, ~125 Hz
      writeReg(REG_CTRL7, 0x01);  // accelerometer on
      delay(20);
      return true;
    }
  }
  g_addr = 0;
  return false;
}

bool imuRead(float &x, float &y, float &z) {
  uint8_t b[6];
  if (!g_addr || !readRegs(REG_AX_L, b, 6)) return false;
  x = (int16_t)(b[0] | b[1] << 8) / LSB_PER_G;
  y = (int16_t)(b[2] | b[3] << 8) / LSB_PER_G;
  z = (int16_t)(b[4] | b[5] << 8) / LSB_PER_G;
  return true;
}
