// ST7701 RGB panel bring-up for the Waveshare ESP32-S3-LCD-3.16.
//
// The ST7701 is configured once over a bit-banged 3-wire SPI (9-bit words:
// D/C bit then 8 data bits, MSB first, mode 0), then pixels stream over the
// 16-bit RGB565 parallel bus driven by the ESP32-S3 LCD peripheral.
// Pin map, timings and the vendor init sequence follow Waveshare's demo.
#include "panel.h"

#include <Arduino.h>
#include <esp_lcd_panel_ops.h>
#include <esp_lcd_panel_rgb.h>

namespace {

constexpr int PIN_SPI_CS = 0;
constexpr int PIN_SPI_SCK = 2;
constexpr int PIN_SPI_SDA = 1;
constexpr int PIN_RESET = 16;
constexpr int PIN_BACKLIGHT = 6;

constexpr int PIN_DE = 40, PIN_PCLK = 41, PIN_VSYNC = 39, PIN_HSYNC = 38;
// Data bus order D0..D15 = B0..B4, G0..G5, R0..R4.
constexpr int DATA_PINS[16] = {21, 5, 45, 48, 47, 14, 13, 12, 11, 10, 9, 17, 46, 3, 8, 18};

struct InitCmd {
  uint8_t cmd;
  uint8_t len;
  uint8_t data[16];
  uint16_t delay_ms;
};

// Waveshare's vendor sequence for this panel.
const InitCmd INIT[] = {
    {0xFF, 5, {0x77, 0x01, 0x00, 0x00, 0x13}, 0},
    {0xEF, 1, {0x08}, 0},
    {0xFF, 5, {0x77, 0x01, 0x00, 0x00, 0x10}, 0},
    {0xC0, 2, {0xE5, 0x02}, 0},
    {0xC1, 2, {0x15, 0x0A}, 0},
    {0xC2, 2, {0x07, 0x02}, 0},
    {0xCC, 1, {0x10}, 0},
    {0xB0, 16, {0x00, 0x08, 0x51, 0x0D, 0xCE, 0x06, 0x00, 0x08, 0x08, 0x24, 0x05, 0xD0, 0x0F, 0x6F, 0x36, 0x1F}, 0},
    {0xB1, 16, {0x00, 0x10, 0x4F, 0x0C, 0x11, 0x05, 0x00, 0x07, 0x07, 0x18, 0x02, 0xD3, 0x11, 0x6E, 0x34, 0x1F}, 0},
    {0xFF, 5, {0x77, 0x01, 0x00, 0x00, 0x11}, 0},
    {0xB0, 1, {0x4D}, 0},
    {0xB1, 1, {0x37}, 0},
    {0xB2, 1, {0x87}, 0},
    {0xB3, 1, {0x80}, 0},
    {0xB5, 1, {0x4A}, 0},
    {0xB7, 1, {0x85}, 0},
    {0xB8, 1, {0x21}, 0},
    {0xB9, 2, {0x00, 0x13}, 0},
    {0xC0, 1, {0x09}, 0},
    {0xC1, 1, {0x78}, 0},
    {0xC2, 1, {0x78}, 0},
    {0xD0, 1, {0x88}, 0},
    {0xE0, 3, {0x80, 0x00, 0x02}, 100},
    {0xE1, 11, {0x0F, 0xA0, 0x00, 0x00, 0x10, 0xA0, 0x00, 0x00, 0x00, 0x60, 0x60}, 0},
    {0xE2, 13, {0x30, 0x30, 0x60, 0x60, 0x45, 0xA0, 0x00, 0x00, 0x46, 0xA0, 0x00, 0x00, 0x00}, 0},
    {0xE3, 4, {0x00, 0x00, 0x33, 0x33}, 0},
    {0xE4, 2, {0x44, 0x44}, 0},
    {0xE5, 16, {0x0F, 0x4A, 0xA0, 0xA0, 0x11, 0x4A, 0xA0, 0xA0, 0x13, 0x4A, 0xA0, 0xA0, 0x15, 0x4A, 0xA0, 0xA0}, 0},
    {0xE6, 4, {0x00, 0x00, 0x33, 0x33}, 0},
    {0xE7, 2, {0x44, 0x44}, 0},
    {0xE8, 16, {0x10, 0x4A, 0xA0, 0xA0, 0x12, 0x4A, 0xA0, 0xA0, 0x14, 0x4A, 0xA0, 0xA0, 0x16, 0x4A, 0xA0, 0xA0}, 0},
    {0xEB, 7, {0x02, 0x00, 0x4E, 0x4E, 0xEE, 0x44, 0x00}, 0},
    {0xED, 16, {0xFF, 0xFF, 0x04, 0x56, 0x72, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x27, 0x65, 0x40, 0xFF, 0xFF}, 0},
    {0xEF, 6, {0x08, 0x08, 0x08, 0x40, 0x3F, 0x64}, 0},
    {0xFF, 5, {0x77, 0x01, 0x00, 0x00, 0x13}, 0},
    {0xE8, 2, {0x00, 0x0E}, 0},
    {0xFF, 5, {0x77, 0x01, 0x00, 0x00, 0x00}, 0},
    {0x11, 0, {}, 120},  // sleep out
    {0xFF, 5, {0x77, 0x01, 0x00, 0x00, 0x13}, 0},
    {0xE8, 2, {0x00, 0x0C}, 10},
    {0xE8, 2, {0x00, 0x00}, 0},
    {0xFF, 5, {0x77, 0x01, 0x00, 0x00, 0x00}, 0},
    {0x3A, 1, {0x55}, 0},  // RGB565
    {0x36, 1, {0x00}, 0},  // MADCTL
    {0x35, 1, {0x00}, 0},  // tearing effect line on
    {0x29, 0, {}, 20},     // display on
    {0xC3, 1, {0x80}, 0},
};

esp_lcd_panel_handle_t g_panel = nullptr;

inline void spiBit(bool bit) {
  digitalWrite(PIN_SPI_SDA, bit);
  delayMicroseconds(1);
  digitalWrite(PIN_SPI_SCK, HIGH);
  delayMicroseconds(1);
  digitalWrite(PIN_SPI_SCK, LOW);
}

void spiWord(bool isData, uint8_t value) {
  spiBit(isData);
  for (int i = 7; i >= 0; --i) spiBit((value >> i) & 1);
}

void sendCmd(uint8_t cmd, const uint8_t *data, uint8_t len) {
  digitalWrite(PIN_SPI_CS, LOW);
  spiWord(false, cmd);
  for (uint8_t i = 0; i < len; ++i) spiWord(true, data[i]);
  digitalWrite(PIN_SPI_CS, HIGH);
  delayMicroseconds(2);
}

}  // namespace

bool panelBegin() {
  pinMode(PIN_SPI_CS, OUTPUT);
  pinMode(PIN_SPI_SCK, OUTPUT);
  pinMode(PIN_SPI_SDA, OUTPUT);
  pinMode(PIN_RESET, OUTPUT);
  digitalWrite(PIN_SPI_CS, HIGH);
  digitalWrite(PIN_SPI_SCK, LOW);

  ledcAttach(PIN_BACKLIGHT, 50000, 8);
  panelBacklight(0);

  digitalWrite(PIN_RESET, LOW);
  delay(10);
  digitalWrite(PIN_RESET, HIGH);
  delay(120);

  const uint8_t bk0[] = {0x77, 0x01, 0x00, 0x00, 0x00};
  sendCmd(0xFF, bk0, sizeof bk0);
  for (const InitCmd &c : INIT) {
    sendCmd(c.cmd, c.data, c.len);
    if (c.delay_ms) delay(c.delay_ms);
  }

  esp_lcd_rgb_panel_config_t cfg = {};
  cfg.clk_src = LCD_CLK_SRC_DEFAULT;
  cfg.timings.pclk_hz = 18 * 1000 * 1000;
  cfg.timings.h_res = PANEL_WIDTH;
  cfg.timings.v_res = PANEL_HEIGHT;
  cfg.timings.hsync_back_porch = 30;
  cfg.timings.hsync_front_porch = 30;
  cfg.timings.hsync_pulse_width = 6;
  cfg.timings.vsync_back_porch = 20;
  cfg.timings.vsync_front_porch = 20;
  cfg.timings.vsync_pulse_width = 40;
  cfg.data_width = 16;
  cfg.in_color_format = LCD_COLOR_FMT_RGB565;
  cfg.out_color_format = LCD_COLOR_FMT_RGB565;
  cfg.num_fbs = 1;
  cfg.bounce_buffer_size_px = 10 * PANEL_WIDTH;
  cfg.hsync_gpio_num = (gpio_num_t)PIN_HSYNC;
  cfg.vsync_gpio_num = (gpio_num_t)PIN_VSYNC;
  cfg.de_gpio_num = (gpio_num_t)PIN_DE;
  cfg.pclk_gpio_num = (gpio_num_t)PIN_PCLK;
  cfg.disp_gpio_num = GPIO_NUM_NC;
  for (int i = 0; i < 16; ++i) cfg.data_gpio_nums[i] = (gpio_num_t)DATA_PINS[i];
  cfg.flags.fb_in_psram = 1;

  if (esp_lcd_new_rgb_panel(&cfg, &g_panel) != ESP_OK) return false;
  if (esp_lcd_panel_reset(g_panel) != ESP_OK) return false;
  return esp_lcd_panel_init(g_panel) == ESP_OK;
}

void panelPush(const uint16_t *pixels) {
  if (g_panel) esp_lcd_panel_draw_bitmap(g_panel, 0, 0, PANEL_WIDTH, PANEL_HEIGHT, pixels);
}

// The backlight driver is active-low: duty 0 is full brightness.
void panelBacklight(uint8_t level) { ledcWrite(PIN_BACKLIGHT, 255 - level); }
