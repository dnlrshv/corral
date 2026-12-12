#pragma once
#include <stdint.h>

constexpr int PANEL_WIDTH = 320;
constexpr int PANEL_HEIGHT = 820;

// Reset and configure the ST7701, then start the RGB scan-out.
bool panelBegin();
// Copy a full PANEL_WIDTH x PANEL_HEIGHT RGB565 frame to the panel.
void panelPush(const uint16_t *pixels);
// 0 = off, 255 = full brightness.
void panelBacklight(uint8_t level);
