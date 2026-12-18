#ifndef DOORLOCK_KEYPAD_H
#define DOORLOCK_KEYPAD_H

#include <Arduino.h>

namespace keypad {

constexpr uint8_t rows[] = {2, 3, 4, 5};
constexpr uint8_t columns[] = {6, 7, 8, 9};
constexpr char keys[] = "123A456B789C*0#D";
constexpr char pin[] = "1234";  // Public example for the classroom model only.
constexpr uint8_t pinLength = 4;
constexpr uint8_t debounceMs = 20;
constexpr uint8_t failureLimit = 3;
constexpr uint32_t lockoutMs = 30000;

constexpr bool isDigit(char value) {
  return value >= '0' && value <= '9';
}

static_assert(sizeof(pin) == pinLength + 1 && isDigit(pin[0]) &&
              isDigit(pin[1]) && isDigit(pin[2]) && isDigit(pin[3]),
              "The demonstration PIN must contain exactly four digits");

enum class Result : uint8_t { None, Digit, Correct, Wrong, Warning };

class Keypad {
 public:
  void begin() {
    for (uint8_t row : rows) {
      pinMode(row, INPUT_PULLUP);
    }
    for (uint8_t column : columns) {
      digitalWrite(column, LOW);
      pinMode(column, INPUT);
    }
  }

  Result poll(uint32_t now) {
    const uint16_t sample = scan();
    if (sample != candidate_) {
      candidate_ = sample;
      candidateSince_ = now;
    }
    if (failures_ == failureLimit && now - limitedSince_ >= lockoutMs) {
      failures_ = 0;
    }
    // Latch even a partial press during lockout. Like a multi-key sample,
    // it requires a stable release of the entire matrix before rearming.
    if (sample != 0 && (failures_ == failureLimit || (sample & (sample - 1)) != 0)) {
      clearPin();
      blocked_ = true;
    }
    if (now - candidateSince_ < debounceMs) {
      return Result::None;
    }
    if (sample == 0) {
      blocked_ = false;
    }
    if (sample == stable_) {
      return Result::None;
    }
    stable_ = sample;
    if (sample == 0 || blocked_) {
      return Result::None;
    }
    uint8_t index = 0;
    while ((sample & (uint16_t(1) << index)) == 0) {
      ++index;
    }
    return accept(keys[index], now);
  }

 private:
  static uint16_t scan() {
    uint16_t pressed = 0;
    for (uint8_t column = 0; column < 4; ++column) {
      pinMode(columns[column], OUTPUT);
      delayMicroseconds(5);
      for (uint8_t row = 0; row < 4; ++row) {
        if (digitalRead(rows[row]) == LOW) {
          pressed |= uint16_t(1) << (4 * row + column);
        }
      }
      pinMode(columns[column], INPUT);
    }
    return pressed;
  }

  Result accept(char key, uint32_t now) {
    if (key == '#' && length_) {
      const bool correct = length_ == pinLength && matches_;
      clearPin();
      if (correct) {
        failures_ = 0;
        return Result::Correct;
      }
      if (++failures_ == failureLimit) {
        limitedSince_ = now;
        return Result::Warning;
      }
      return Result::Wrong;
    }
    if (key == '*') {
      clearPin();
    } else if (isDigit(key)) {
      // Compare in place. Keep no copy of entered digits.
      if (length_ < pinLength) {
        matches_ &= key == pin[length_];
        ++length_;
      } else {
        matches_ = false;
      }
      return Result::Digit;
    }
    return Result::None;
  }

  void clearPin() {
    length_ = 0;
    matches_ = true;
  }

  bool matches_ = true;
  uint8_t length_ = 0;
  uint8_t failures_ = 0;
  uint32_t limitedSince_ = 0;
  uint16_t candidate_ = 0;
  uint16_t stable_ = 0;
  uint32_t candidateSince_ = 0;
  bool blocked_ = false;
};

}  // namespace keypad

#endif
