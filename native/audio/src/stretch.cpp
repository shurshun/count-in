// Streaming adapter for the same Signalsmith preset and latency convention
// used by python-stretch 0.3.1. One process() per continuous region preserves
// its global FFT offsets, including the float rounding on long songs.
#include <cmath>
#include <cstddef>
#include <vector>
#include "signalsmith-stretch.h"

#if defined(__APPLE__)
#include <pthread/qos.h>
#elif defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#endif

// Called once on a dedicated producer after a fast pre-roll. Scheduling
// hints are best effort. The device callback never changes its own priority.
extern "C" void countin_background_stretch() noexcept {
#if defined(__APPLE__)
    pthread_set_qos_class_self_np(QOS_CLASS_UTILITY, 0);
#elif defined(_WIN32)
    SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_BELOW_NORMAL);
#endif
}

namespace {
using Emit = bool (*)(void *, const float *, int);

struct Source {
    const float *data;
    int frames, channels, offset;
    struct Channel {
        const Source &source;
        int channel;
        float operator[](int i) const {
            i += source.offset;
            return i >= 0 && i < source.frames ? source.data[size_t(i)*source.channels + channel] : 0.f;
        }
    };
    Channel operator[](int c) const { return {*this, c}; }
};

struct Cancelled {};

// process() writes in frame order; flush() writes by channel and modifies its
// tail in place, so it must finish before any tail frames are published.
struct Output {
    void *context;
    Emit emit;
    int channels, skip, capacity;
    std::vector<float> page;
    int count = 0;
    void publish() {
        if (count && !emit(context, page.data(), count)) throw Cancelled{};
        count = 0;
    }
    struct Sample {
        Output &out;
        int channel, frame;
        void operator=(float v) {
            if (frame < out.skip) return;
            out.page[size_t(out.count)*out.channels + channel] = v;
            if (channel == out.channels - 1 && ++out.count == out.capacity) out.publish();
        }
    };
    struct Channel {
        Output &out;
        int channel;
        Sample operator[](int i) { return {out, channel, i}; }
    };
    Channel operator[](int c) { return {*this, c}; }
};
}

extern "C" int countin_stretch(const float *data, int frames, int channels,
                               int sr, float speed, float semis, int page,
                               void *context, Emit emit) noexcept {
    try {
        signalsmith::stretch::SignalsmithStretch<float> engine;
        engine.presetDefault(channels, sr);
        if (semis != 0) engine.setTransposeSemitones(semis);
        const int n = int(std::round(float(frames)/speed));
        const int tail = engine.outputLatency();
        Source input{data, frames, channels, 0};
        engine.seek(input, engine.inputLatency(), speed);
        input.offset = engine.inputLatency();
        Output output{context, emit, channels, tail, page, std::vector<float>(size_t(page)*channels)};
        engine.process(input, frames, output, n);
        std::vector<std::vector<float>> end(channels, std::vector<float>(tail));
        engine.flush(end, tail);
        for (int i = std::max(0, tail-n); i < tail; ++i) {
            for (int c = 0; c < channels; ++c) output[c][tail] = end[c][i];
        }
        output.publish();
        return 0;
    } catch (const Cancelled &) {
        return 1;
    } catch (...) {
        return -1;
    }
}
