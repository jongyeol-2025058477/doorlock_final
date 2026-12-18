#ifndef DOORLOCK_BUZZER_H
#define DOORLOCK_BUZZER_H

#include <Arduino.h>
#include "Queue.h"

class Buzzer {
 public:
  enum Sound : uint8_t { Digit, Lock, Unlock, Error, Warning, Bell };

  void begin() { pinMode(pin, OUTPUT); }

  void request(Sound sound) {
    if (sound == Digit && (phase_ != Idle || pending_.size())) {
      return;
    }
    // Repeated calls and consecutive LED transitions each need only one
    // slot. Actual transitions always alternate, even across local/remote.
    if (pending_.size()) {
      Request& last = pending_.back();
      if (last.count < UINT8_MAX &&
          (last.sound == sound || (transition(last.sound) && transition(sound)))) {
        ++last.count;
        return;
      }
    }
    // Mixed calls and transitions cannot share a run. Give all results
    // the full FIFO, including an error submitted behind a busy doorbell.
    pending_.push({sound, 1});
  }

  void poll(uint32_t now) {
    if (phase_ != Idle) {
      if (now - started_ < duration_) {
        return;
      }
      if (phase_ == Playing) {
        phase_ = Gap;
        noTone(pin);
        started_ = now;
        duration_ = gapMs;
        return;
      }
      if (++note_ == pattern(current_).length) {
        phase_ = Idle;
      }
    }
    if (phase_ == Idle) {
      if (!pending_.size()) {
        return;
      }
      current_ = pending_.front().sound;
      if (--pending_.front().count == 0) {
        pending_.pop();
      } else if (transition(current_)) {
        pending_.front().sound = current_ == Lock ? Unlock : Lock;
      }
      note_ = 0;
    }
    phase_ = Playing;
    const Pattern& notes = pattern(current_);
    started_ = now;
    duration_ = notes.duration;
    tone(pin, notes.hz[note_]);
  }

 private:
  static constexpr uint8_t pin = 10;
  static constexpr uint8_t gapMs = 25;

  static bool transition(Sound sound) {
    return sound == Lock || sound == Unlock;
  }

  struct Request {
    Sound sound;
    uint8_t count;
  };
  struct Pattern {
    uint16_t hz[3];
    uint8_t length;
    uint16_t duration;
  };

  static const Pattern& pattern(Sound sound) {
    static const Pattern patterns[] = {
        {{1200}, 1, 30},              // Digit
        {{330}, 1, 100},              // Lock
        {{330, 660}, 2, 100},         // Unlock
        {{220}, 1, 320},              // Error
        {{880, 880, 880}, 3, 80},     // Warning
        {{1047, 784}, 2, 180},        // Bell
    };
    return patterns[sound];
  }

  Queue<Request, 128> pending_;
  enum Phase : uint8_t { Idle, Playing, Gap };
  Phase phase_ = Idle;
  Sound current_ = Digit;
  uint8_t note_ = 0;
  uint32_t started_ = 0;
  uint16_t duration_ = 0;
};

#endif
