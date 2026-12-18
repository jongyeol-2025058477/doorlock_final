#include <Arduino.h>
#include <string.h>
#include "Keypad.h"
#include "Buzzer.h"
#include "Queue.h"

namespace {

constexpr uint8_t lockedLed = 11;
constexpr uint8_t unlockedLed = 12;
constexpr uint8_t motionPin = A0;
constexpr uint8_t bellPin = A1;
constexpr uint32_t warmupMs = 60000;
constexpr uint32_t motionIntervalMs = 10000;
constexpr uint8_t bellDebounceMs = 30;
constexpr uint8_t maxFrameLength = 64;
constexpr uint8_t epochLength = 16;
constexpr uint8_t sequenceLength = 8;
constexpr uint8_t ridLength = epochLength + 1 + sequenceLength;
constexpr uint8_t maxReplyLength = sizeof("OK 0000000000000000:00000000 UNLOCKED UNCHANGED\n") - 1;
constexpr uint8_t rxBytesPerLoop = 16;
constexpr char keypadEvent[] = "EVENT KEYPAD UNLOCKED\n";
constexpr char motionEvent[] = "EVENT MOTION\n";
constexpr char bellEvent[] = "EVENT DOORBELL\n";

keypad::Keypad localKeypad;
Buzzer buzzer;
bool locked = true;
Queue<const char*, 32> events;

uint32_t bootTime = 0;
bool motionReady = false;
bool motionHigh = false;
bool motionWaiting = false;
uint32_t lastMotion = 0;

bool bellCandidate = false;
bool bellPressed = false;
uint32_t bellSince = 0;

void pollMotion(uint32_t now) {
  const bool high = digitalRead(motionPin) == HIGH;
  if (!motionReady) {
    motionReady = now - bootTime >= warmupMs;
    motionHigh = high;  // A high level at the end of warmup is not a new edge.
    return;
  }
  if (motionWaiting && now - lastMotion >= motionIntervalMs) {
    motionWaiting = false;
  }
  if (high && !motionHigh && !motionWaiting) {
    events.push(motionEvent);
    lastMotion = now;
    motionWaiting = true;
  }
  motionHigh = high;  // Consume edges even while waiting.
}

void pollBell(uint32_t now) {
  const bool pressed = digitalRead(bellPin) == LOW;
  if (pressed != bellCandidate) {
    bellCandidate = pressed;
    bellSince = now;
  }
  if (bellCandidate != bellPressed && now - bellSince >= bellDebounceMs) {
    bellPressed = bellCandidate;
    if (bellPressed) {
      events.push(bellEvent);
      buzzer.request(Buzzer::Bell);
    }
  }
}

char frame[maxFrameLength];
uint8_t frameLength = 0;
bool discardFrame = false;

bool synced = false;
char epoch[epochLength];
uint32_t lastSequence = 0;
bool lastTargetLocked = true;
bool lastChanged = false;

void writeIndicators(bool targetLocked) {
  digitalWrite(targetLocked ? unlockedLed : lockedLed, LOW);
  digitalWrite(targetLocked ? lockedLed : unlockedLed, HIGH);
}

bool setLocked(bool targetLocked) {
  if (locked == targetLocked) {
    return false;
  }
  writeIndicators(targetLocked);
  locked = targetLocked;
  buzzer.request(locked ? Buzzer::Lock : Buzzer::Unlock);
  return true;
}

const char* stateName(bool isLocked) {
  return isLocked ? "LOCKED" : "UNLOCKED";
}

void replyPrefix(const char* type, const char* rid) {
  Serial.print(type);
  Serial.write(' ');
  Serial.write(reinterpret_cast<const uint8_t*>(rid), ridLength);
  Serial.write(' ');
}

void replyError(const char* rid, const char* code) {
  replyPrefix("ERR", rid);
  Serial.print(code);
  Serial.write('\n');
}

bool parseRid(const char* rid, uint32_t& sequence) {
  if (rid[epochLength] != ':') {
    return false;
  }
  sequence = 0;
  for (uint8_t index = 0; index < ridLength; ++index) {
    if (index == epochLength) {
      continue;
    }
    const char digit = rid[index];
    uint8_t value;
    if (digit >= '0' && digit <= '9') {
      value = digit - '0';
    } else if (digit >= 'A' && digit <= 'F') {
      value = digit - 'A' + 10;
    } else {
      return false;
    }
    if (index > epochLength) {
      sequence = (sequence << 4) | value;
    }
  }
  return true;
}

void handleGet(const char* rid) {
  if (!synced || memcmp(epoch, rid, epochLength) != 0) {
    memcpy(epoch, rid, epochLength);
    synced = true;
    lastSequence = 0;
  }
  replyPrefix("STATE", rid);
  Serial.print(stateName(locked));
  Serial.write('\n');
}

void handleSet(const char* rid, uint32_t sequence, bool targetLocked) {
  if (!synced || memcmp(epoch, rid, epochLength) != 0) {
    replyError(rid, "UNSYNC");
    return;
  }
  if (sequence < lastSequence) {
    replyError(rid, "STALE");
    return;
  }
  if (sequence == lastSequence && targetLocked != lastTargetLocked) {
    replyError(rid, "ID_CONFLICT");
    return;
  }
  if (sequence > lastSequence) {
    lastChanged = setLocked(targetLocked);
    lastTargetLocked = targetLocked;
    lastSequence = sequence;
  }
  replyPrefix("OK", rid);
  Serial.print(stateName(lastTargetLocked));
  Serial.print(lastChanged ? " CHANGED\n" : " UNCHANGED\n");
}

void handleFrame(uint8_t length) {
  constexpr uint8_t ridEnd = 4 + ridLength;
  if (length < ridEnd) {
    return;
  }

  const char* rid = frame + 4;
  uint32_t sequence;
  if (!parseRid(rid, sequence)) {
    return;
  }
  if (length == ridEnd && memcmp(frame, "GET ", 4) == 0 && sequence == 0) {
    handleGet(rid);
    return;
  }
  if (memcmp(frame, "SET ", 4) != 0 || sequence == 0) {
    return;
  }
  if (length == ridEnd + 7 && memcmp(frame + ridEnd, " LOCKED", 7) == 0) {
    handleSet(rid, sequence, true);
  } else if (length == ridEnd + 9 && memcmp(frame + ridEnd, " UNLOCKED", 9) == 0) {
    handleSet(rid, sequence, false);
  }
}

void receiveByte(char value) {
  if (value == '\n') {
    if (!discardFrame) {
      if (frameLength > 0 && frame[frameLength - 1] == '\r') {
        --frameLength;
      }
      handleFrame(frameLength);
    }
    frameLength = 0;
    discardFrame = false;
  } else if (!discardFrame) {
    if (frameLength == maxFrameLength) {
      discardFrame = true;
    } else {
      frame[frameLength++] = value;
    }
  }
}

void serviceSerial() {
  while (events.size()) {
    const char* line = events.front();
    if (Serial.availableForWrite() < int(strlen(line))) {
      return;
    }
    Serial.print(line);
    events.pop();
  }

  // Leave enough room for a whole reply before admitting another input byte.
  // The Uno UART drains without flow control, even with no Pi reading it.
  for (uint8_t count = 0;
       count < rxBytesPerLoop && Serial.available() > 0 &&
       Serial.availableForWrite() >= maxReplyLength;
       ++count) {
    receiveByte(static_cast<char>(Serial.read()));
  }
}

}  // namespace

void setup() {
  pinMode(lockedLed, OUTPUT);
  pinMode(unlockedLed, OUTPUT);
  writeIndicators(true);
  localKeypad.begin();
  buzzer.begin();
  pinMode(motionPin, INPUT);
  pinMode(bellPin, INPUT_PULLUP);
  bootTime = millis();
  bellCandidate = digitalRead(bellPin) == LOW;
  bellSince = bootTime;
  Serial.begin(9600, SERIAL_8N1);
  Serial.print("BOOT\n");
}

void loop() {
  const uint32_t now = millis();
  switch (localKeypad.poll(now)) {
    case keypad::Result::Correct:
      if (setLocked(false)) {
        events.push(keypadEvent);
      }
      break;
    case keypad::Result::Digit:
      buzzer.request(Buzzer::Digit);
      break;
    case keypad::Result::Wrong:
      buzzer.request(Buzzer::Error);
      break;
    case keypad::Result::Warning:
      buzzer.request(Buzzer::Warning);
      break;
    case keypad::Result::None:
      break;
  }
  pollMotion(now);
  pollBell(now);
  serviceSerial();
  buzzer.poll(now);
}
