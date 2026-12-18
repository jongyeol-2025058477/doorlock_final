#ifndef DOORLOCK_QUEUE_H
#define DOORLOCK_QUEUE_H

#include <stdint.h>

// Fixed storage for the Uno. Callers check size() before reading either end.
template <typename T, uint8_t capacity>
class Queue {
 public:
  uint8_t size() const { return size_; }
  T& front() { return items_[head_]; }
  T& back() { return items_[(head_ + size_ - 1) % capacity]; }

  void push(T item) {
    if (size_ < capacity) {
      items_[(head_ + size_) % capacity] = item;
      ++size_;
    }
  }

  void pop() {
    head_ = (head_ + 1) % capacity;
    --size_;
  }

 private:
  T items_[capacity];
  uint8_t head_ = 0;
  uint8_t size_ = 0;
};

#endif
