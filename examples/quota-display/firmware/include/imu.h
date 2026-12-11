#pragma once

// QMI8658 accelerometer on the board's I2C bus (SDA 15, SCL 7).
bool imuBegin();
// Latest acceleration in g, panel axes as the chip reports them. False if no sensor.
bool imuRead(float &x, float &y, float &z);
