"""O-0108 status cue sounds, synthesized from scratch (sines + filtered noise). Run: python ios/make_sounds.py ios/BossVoice/Sounds"""
import sys, wave
import numpy as np
SR = 22050
rng = np.random.default_rng(108)

def t(d): return np.arange(int(SR * d)) / SR
def env(n, a=0.004, tau=0.15):
    x = np.arange(n) / SR
    return np.minimum(1, x / a) * np.exp(-x / tau)
def bell(f, d=0.45, tau=0.16):
    x = t(d)
    return (np.sin(2*np.pi*f*x) + 0.25*np.sin(2*np.pi*2*f*x) + 0.08*np.sin(2*np.pi*3*f*x)) * env(len(x), tau=tau)
def lowpass(x, k):  # one-pole
    y = np.zeros_like(x); a = 0.0
    for i, v in enumerate(x): a += k * (v - a); y[i] = a
    return y
def tick(f, tau=0.018, d=0.09):
    x = t(d); n = lowpass(rng.standard_normal(len(x)), 0.3) * 0.3
    return (np.sin(2*np.pi*f*x) + n) * env(len(x), a=0.001, tau=tau)
def mix(parts, total):
    out = np.zeros(int(SR * total))
    for start, sig in parts:
        i = int(SR * start); out[i:i+len(sig)] += sig[:len(out)-i]
    return out
def write(path, x, peak):
    x = x / (np.max(np.abs(x)) or 1) * peak
    fade = min(len(x), int(SR * 0.01)); x[-fade:] *= np.linspace(1, 0, fade)
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
        w.writeframes((x * 32767).astype("<i2").tobytes())

def breath(d=0.8):
    n = lowpass(rng.standard_normal(int(SR*d)), 0.06)
    return n * np.sin(np.pi * np.arange(len(n)) / len(n)) ** 2
def felt():
    x = t(0.06); n = lowpass(rng.standard_normal(len(x)), 0.25)
    return (n + 0.6*np.sin(2*np.pi*190*x)) * env(len(x), a=0.0015, tau=0.012)
def airy(d=0.22):
    x = t(d); n = lowpass(rng.standard_normal(len(x)), 0.35)
    f = 520 + 380 * x / d
    s = 0.5*np.sin(2*np.pi*np.cumsum(f)/SR)
    return (n*0.6 + s) * np.minimum(1, x/0.12) * np.minimum(1, (d-x)/0.05)

out = sys.argv[1]
G4, B4, C5, E5 = 392.0, 493.9, 523.3, 659.3
sounds = {
    "connected":    (mix([(0, bell(G4)), (0.11, bell(C5)), (0.22, bell(E5, 0.5))], 0.75), 0.30),
    "reconnected":  (mix([(0, bell(C5)), (0.12, bell(E5, 0.5))], 0.65), 0.30),
    "heard":        (mix([(0, tick(880)), (0.07, tick(1175))], 0.2), 0.28),
    "breath":       (breath(), 0.07),
    "typing":       (mix([(0.0, felt()), (0.21, felt()), (0.47, felt()), (0.62, felt())], 0.9), 0.14),
    "ready":        (airy(), 0.12),
    "disconnected": (mix([(0, bell(E5, 0.4, 0.12)), (0.17, bell(B4, 0.5, 0.18))], 0.7), 0.24),
    "tick":         (tick(1000, 0.012, 0.06), 0.12),
    "knock":        (mix([(0, tick(150, 0.05, 0.25))], 0.25), 0.35),
}
for name, (x, peak) in sounds.items():
    write(f"{out}/cue-{name}.wav", x, peak)
    print(name, f"{len(x)/SR:.2f}s")
