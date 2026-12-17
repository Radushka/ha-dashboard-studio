"""The voice model, read and run with numpy alone (Home Assistant has no onnx runtime).

The model is CAM++ from 3D-Speaker (Apache 2.0), trained on VoxCeleb (CC BY 4.0), as an ONNX file from the
sherpa-onnx project. This file reads that ONNX file (a protobuf) by hand, and runs its graph one step at a
time. It knows only the steps this model uses. Sound in: 16 kHz mono floats. Out: 512 numbers that describe
the voice, the same for the same person.
"""

from __future__ import annotations

import struct
from typing import Any

import numpy as np

# Protobuf


def _varint(buf: memoryview, pos: int) -> tuple[int, int]:
    out = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        out |= (b & 0x7F) << shift
        if b < 0x80:
            return out, pos
        shift += 7


def _fields(buf: memoryview):
    """(field number, wire type, value) of one protobuf message; value is int or memoryview."""
    pos, end = 0, len(buf)
    while pos < end:
        key, pos = _varint(buf, pos)
        num, wire = key >> 3, key & 7
        if wire == 0:
            val, pos = _varint(buf, pos)
        elif wire == 1:
            val = buf[pos : pos + 8]
            pos += 8
        elif wire == 2:
            n, pos = _varint(buf, pos)
            val = buf[pos : pos + n]
            pos += n
        elif wire == 5:
            val = buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"protobuf wire type {wire}")
        yield num, wire, val


def _signed(v: int) -> int:
    return v - (1 << 64) if v >= 1 << 63 else v


def _packed_ints(wire: int, val: Any) -> list[int]:
    if wire == 0:
        return [_signed(val)]
    out, pos = [], 0
    while pos < len(val):
        v, pos = _varint(val, pos)
        out.append(_signed(v))
    return out


_DTYPES = {1: np.float32, 6: np.int32, 7: np.int64, 9: np.bool_, 11: np.float64}


def _tensor(buf: memoryview) -> tuple[str, np.ndarray]:
    dims: list[int] = []
    dtype, name, raw = 1, "", None
    floats: list[float] = []
    ints: list[int] = []
    for num, wire, val in _fields(buf):
        if num == 1:
            dims += _packed_ints(wire, val)
        elif num == 2:
            dtype = val
        elif num == 4:
            floats += list(struct.unpack(f"<{len(val) // 4}f", val)) if wire == 2 else list(struct.unpack("<f", val))
        elif num in (5, 7):
            ints += _packed_ints(wire, val)
        elif num == 8:
            name = bytes(val).decode()
        elif num == 9:
            raw = bytes(val)
    kind = _DTYPES[dtype]
    if raw is not None:
        arr = np.frombuffer(raw, dtype=kind).copy()
    elif floats:
        arr = np.array(floats, dtype=kind)
    else:
        arr = np.array(ints, dtype=kind)
    return name, arr.reshape(dims)


def _attribute(buf: memoryview) -> tuple[str, Any]:
    name, kind = "", 0
    value: dict[int, Any] = {}
    floats: list[float] = []
    ints: list[int] = []
    for num, wire, val in _fields(buf):
        if num == 1:
            name = bytes(val).decode()
        elif num == 2:
            value[2] = struct.unpack("<f", val)[0]
        elif num == 3:
            value[3] = _signed(val)
        elif num == 4:
            value[4] = bytes(val)
        elif num == 5:
            value[5] = _tensor(val)[1]
        elif num == 7:
            floats += list(struct.unpack(f"<{len(val) // 4}f", val)) if wire == 2 else list(struct.unpack("<f", val))
        elif num == 8:
            ints += _packed_ints(wire, val)
        elif num == 20:
            kind = val
    by_kind = {1: 2, 2: 3, 3: 4, 4: 5}
    if kind in by_kind:
        return name, value.get(by_kind[kind])
    if kind == 6:
        return name, floats
    if kind == 7:
        return name, ints
    return name, value.get(3, value.get(2))


def _names(buf: memoryview) -> str:
    return next((bytes(v).decode() for n, _w, v in _fields(buf) if n == 1), "")


class Graph:
    """The model's steps and weights, read from the ONNX file's bytes."""

    def __init__(self, data: bytes) -> None:
        self.nodes: list[tuple[str, list[str], list[str], dict[str, Any]]] = []
        self.weights: dict[str, np.ndarray] = {}
        self.inputs: list[str] = []
        self.outputs: list[str] = []
        self.meta: dict[str, str] = {}
        graph = None
        for num, _w, val in _fields(memoryview(data)):
            if num == 7:
                graph = val
            elif num == 14:
                kv = {n: bytes(v).decode() for n, _x, v in _fields(val)}
                self.meta[kv.get(1, "")] = kv.get(2, "")
        if graph is None:
            raise ValueError("no graph in the model")
        for num, _w, val in _fields(graph):
            if num == 1:
                ins: list[str] = []
                outs: list[str] = []
                op, attrs = "", {}
                for n, _x, v in _fields(val):
                    if n == 1:
                        ins.append(bytes(v).decode())
                    elif n == 2:
                        outs.append(bytes(v).decode())
                    elif n == 4:
                        op = bytes(v).decode()
                    elif n == 5:
                        k, a = _attribute(v)
                        attrs[k] = a
                self.nodes.append((op, ins, outs, attrs))
            elif num == 5:
                k, t = _tensor(val)
                self.weights[k] = t
            elif num == 11:
                self.inputs.append(_names(val))
            elif num == 12:
                self.outputs.append(_names(val))
        self.inputs = [i for i in self.inputs if i not in self.weights]
        self._fold()

    def _fold(self) -> None:
        """Fold BatchNormalization into the Conv before it when that Conv feeds nothing else (faster)."""
        users: dict[str, int] = {}
        for _op, ins, _outs, _a in self.nodes:
            for i in ins:
                users[i] = users.get(i, 0) + 1
        made = {outs[0]: k for k, (_op, _i, outs, _a) in enumerate(self.nodes) if outs}
        drop = set()
        for k, (op, ins, outs, attrs) in enumerate(self.nodes):
            if op != "BatchNormalization" or ins[0] not in made or users.get(ins[0]) != 1:
                continue
            c = made[ins[0]]
            cop, cins, couts, cattrs = self.nodes[c]
            if cop != "Conv" or cins[1] not in self.weights or any(n not in self.weights for n in ins[1:5]):
                continue
            scale, bias, mean, var = (self.weights[n].astype(np.float32) for n in ins[1:5])
            g = scale / np.sqrt(var + float(attrs.get("epsilon", 1e-5)))
            w = self.weights[cins[1]].astype(np.float32)
            b = self.weights[cins[2]].astype(np.float32) if len(cins) > 2 and cins[2] else np.zeros(w.shape[0], np.float32)
            wn, bn = f"{cins[1]}__bn", f"{cins[1]}__bnb"
            self.weights[wn] = w * g.reshape((-1,) + (1,) * (w.ndim - 1))
            self.weights[bn] = (b - mean) * g + bias
            self.nodes[c] = (cop, [cins[0], wn, bn], [outs[0]], cattrs)
            drop.add(k)
        self.nodes = [n for k, n in enumerate(self.nodes) if k not in drop]

    def run(self, feeds: dict[str, np.ndarray]) -> list[np.ndarray]:
        env: dict[str, Any] = dict(self.weights)
        env.update(feeds)
        for op, ins, outs, attrs in self.nodes:
            args = [env[i] if i else None for i in ins]
            fn = _OPS.get(op)
            if fn is None:
                raise ValueError(f"the model needs a step we do not know: {op}")
            res = fn(args, attrs)
            if not isinstance(res, tuple):
                res = (res,)
            for name, val in zip(outs, res):
                env[name] = val
        return [env[o] for o in self.outputs]


# Steps


def _conv(args, a):
    x, w = args[0], args[1]
    b = args[2] if len(args) > 2 else None
    nd = w.ndim - 2
    group = int(a.get("group", 1))
    strides = list(a.get("strides", [1] * nd))
    dil = list(a.get("dilations", [1] * nd))
    pads = list(a.get("pads", [0] * (2 * nd)))
    if nd == 1:
        x, w = x[:, :, None, :], w[:, :, None, :]
        strides, dil, pads = [1] + strides, [1] + dil, [0, pads[0], 0, pads[1]]
    n, c, h, wd = x.shape
    oc, icg, kh, kw = w.shape
    x = np.pad(x, ((0, 0), (0, 0), (pads[0], pads[2]), (pads[1], pads[3])))
    hp, wp = x.shape[2], x.shape[3]
    oh = (hp - dil[0] * (kh - 1) - 1) // strides[0] + 1
    ow = (wp - dil[1] * (kw - 1) - 1) // strides[1] + 1
    ocg = oc // group
    out = np.empty((n, oc, oh, ow), np.float32)
    for g in range(group):
        xg = x[:, g * icg : (g + 1) * icg]
        wg = w[g * ocg : (g + 1) * ocg].reshape(ocg, -1)
        if kh == 1 and kw == 1 and strides == [1, 1]:
            cols = xg[:, :, :oh, :ow].reshape(n, icg, -1)
            out[:, g * ocg : (g + 1) * ocg] = np.matmul(wg, cols).reshape(n, ocg, oh, ow)
            continue
        cols = np.empty((n, icg, kh, kw, oh, ow), np.float32)
        for i in range(kh):
            for j in range(kw):
                hi, wj = i * dil[0], j * dil[1]
                cols[:, :, i, j] = xg[:, :, hi : hi + strides[0] * oh : strides[0], wj : wj + strides[1] * ow : strides[1]]
        out[:, g * ocg : (g + 1) * ocg] = np.matmul(wg, cols.reshape(n, icg * kh * kw, oh * ow)).reshape(n, ocg, oh, ow)
    if b is not None:
        out += b.reshape(1, -1, 1, 1)
    return out[:, :, 0, :] if nd == 1 else out


def _bn(args, a):
    x, s, b, m, v = args
    sh = (1, -1) + (1,) * (x.ndim - 2)
    g = s / np.sqrt(v + float(a.get("epsilon", 1e-5)))
    return ((x - m.reshape(sh)) * g.reshape(sh) + b.reshape(sh)).astype(np.float32)


def _axes(args, a, x):
    axes = a.get("axes")
    if axes is None and len(args) > 1 and args[1] is not None:
        axes = [int(i) for i in np.asarray(args[1]).reshape(-1)]
    return tuple(int(i) % x.ndim for i in axes) if axes is not None else None


def _reduce(fn):
    def run(args, a):
        x = args[0]
        return fn(x, axis=_axes(args, a, x), keepdims=bool(a.get("keepdims", 1)))

    return run


def _unsqueeze(args, a):
    x = np.asarray(args[0])
    axes = a.get("axes")
    if axes is None:
        axes = [int(i) for i in np.asarray(args[1]).reshape(-1)]
    nd = x.ndim + len(axes)
    for ax in sorted(int(i) % nd for i in axes):
        x = np.expand_dims(x, ax)
    return x


def _squeeze(args, a):
    x = np.asarray(args[0])
    axes = a.get("axes")
    if axes is None and len(args) > 1 and args[1] is not None:
        axes = [int(i) for i in np.asarray(args[1]).reshape(-1)]
    return np.squeeze(x, axis=tuple(int(i) % x.ndim for i in axes)) if axes is not None else np.squeeze(x)


def _reshape(args, a):
    x, shape = args[0], [int(i) for i in np.asarray(args[1]).reshape(-1)]
    shape = [x.shape[k] if s == 0 else s for k, s in enumerate(shape)]
    return x.reshape(shape)


def _slice(args, a):
    x = args[0]
    starts, ends = np.asarray(args[1]).reshape(-1), np.asarray(args[2]).reshape(-1)
    axes = np.asarray(args[3]).reshape(-1) if len(args) > 3 and args[3] is not None else np.arange(len(starts))
    steps = np.asarray(args[4]).reshape(-1) if len(args) > 4 and args[4] is not None else np.ones(len(starts), int)
    idx = [slice(None)] * x.ndim
    for s, e, ax, st in zip(starts, ends, axes, steps):
        dim = x.shape[int(ax)]
        s, e = int(max(min(s, 2**62), -(2**62))), int(max(min(e, 2**62), -(2**62)))
        idx[int(ax)] = slice(*slice(s, e, int(st)).indices(dim))
    return x[tuple(idx)]


def _avgpool(args, a):
    """Average over stretches of time; the last, shorter stretch is the average of what it has (ceil mode)."""
    x = args[0]
    k = list(a["kernel_shape"])
    st = list(a.get("strides", k))
    if len(k) != 1 or any(a.get("pads", [0, 0])):
        raise ValueError("AveragePool shape we do not know")
    n, c, t = x.shape
    k, s = k[0], st[0]
    if a.get("ceil_mode", 0):
        o = max(1, -(-(t - k) // s) + 1)
        if (o - 1) * s >= t:
            o -= 1
    else:
        o = (t - k) // s + 1
    cs = np.cumsum(np.pad(x, ((0, 0), (0, 0), (1, 0))), axis=2, dtype=np.float64)
    starts = np.arange(o) * s
    ends = np.minimum(starts + k, t)
    return ((cs[:, :, ends] - cs[:, :, starts]) / (ends - starts)).astype(np.float32)


def _gather(args, a):
    return np.take(args[0], np.asarray(args[1]).astype(np.int64), axis=int(a.get("axis", 0)))


def _cast(args, a):
    return np.asarray(args[0]).astype(_DTYPES.get(int(a["to"]), np.float32))


def _flatten(args, a):
    x = args[0]
    ax = int(a.get("axis", 1)) % x.ndim if x.ndim else 0
    return x.reshape(int(np.prod(x.shape[:ax])), -1)


def _expand(args, a):
    x, shape = args[0], [int(i) for i in np.asarray(args[1]).reshape(-1)]
    return x * np.ones(shape, dtype=x.dtype)


def _const_of_shape(args, a):
    v = a.get("value")
    v = np.zeros(1, np.float32) if v is None else v
    return np.full([int(i) for i in np.asarray(args[0]).reshape(-1)], v.reshape(-1)[0], dtype=v.dtype)


_OPS = {
    "Constant": lambda args, a: a["value"],
    "Identity": lambda args, a: args[0],
    "Shape": lambda args, a: np.array(np.shape(args[0]), dtype=np.int64),
    "Conv": _conv,
    "BatchNormalization": _bn,
    "Relu": lambda args, a: np.maximum(args[0], 0),
    "Sigmoid": lambda args, a: (1.0 / (1.0 + np.exp(-args[0]))).astype(np.float32),
    "Add": lambda args, a: args[0] + args[1],
    "Sub": lambda args, a: args[0] - args[1],
    "Mul": lambda args, a: args[0] * args[1],
    "Div": lambda args, a: (args[0] // args[1]) if np.asarray(args[0]).dtype.kind in "iu" else args[0] / args[1],
    "Sqrt": lambda args, a: np.sqrt(args[0]),
    "Equal": lambda args, a: np.equal(args[0], args[1]),
    "Where": lambda args, a: np.where(args[0], args[1], args[2]),
    "Concat": lambda args, a: np.concatenate([np.asarray(x) for x in args], axis=int(a["axis"])),
    "Gather": _gather,
    "Unsqueeze": _unsqueeze,
    "Squeeze": _squeeze,
    "Reshape": _reshape,
    "Transpose": lambda args, a: np.transpose(args[0], a.get("perm")),
    "Slice": _slice,
    "Expand": _expand,
    "ConstantOfShape": _const_of_shape,
    "ReduceMean": _reduce(np.mean),
    "ReduceProd": _reduce(np.prod),
    "ReduceSum": _reduce(np.sum),
    "AveragePool": _avgpool,
    "Cast": _cast,
    "Flatten": _flatten,
}


# Sound to features: Kaldi's filter bank (80 bands, 25 ms frames every 10 ms), as the model was trained with.

RATE = 16000
_FRAME, _SHIFT, _FFT, _BANDS = 400, 160, 512, 80


def _mel(f: np.ndarray) -> np.ndarray:
    return 1127.0 * np.log(1.0 + f / 700.0)


def _bank() -> np.ndarray:
    bins = _FFT // 2
    low, high = _mel(np.array(20.0)), _mel(np.array(RATE / 2))
    delta = (high - low) / (_BANDS + 1)
    freqs = _mel(np.arange(bins) * RATE / _FFT)
    out = np.zeros((_BANDS, bins + 1), np.float32)
    for m in range(_BANDS):
        left, center, right = low + m * delta, low + (m + 1) * delta, low + (m + 2) * delta
        up = (freqs - left) / (center - left)
        down = (right - freqs) / (right - center)
        out[m, :bins] = np.maximum(0.0, np.minimum(up, down))
    return out


_BANK = _bank()
_WINDOW = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(_FRAME) / (_FRAME - 1))) ** 0.85


def features(samples: np.ndarray) -> np.ndarray:
    """Filter bank features (frames x 80) of 16 kHz floats in -1..1: only the frames with a voice in them (the
    quiet before and after, and pauses, would only blur the voice), each band less its mean over those frames."""
    x = np.asarray(samples, np.float32)
    if len(x) < _FRAME:
        return np.zeros((0, _BANDS), np.float32)
    count = 1 + (len(x) - _FRAME) // _SHIFT
    idx = np.arange(_FRAME)[None, :] + _SHIFT * np.arange(count)[:, None]
    frames = x[idx].astype(np.float64)
    frames -= frames.mean(axis=1, keepdims=True)
    frames = np.concatenate([frames[:, :1] - 0.97 * frames[:, :1], frames[:, 1:] - 0.97 * frames[:, :-1]], axis=1)
    frames *= _WINDOW
    power = np.abs(np.fft.rfft(frames, n=_FFT)) ** 2
    feats = np.log(np.maximum(power @ _BANK.T.astype(np.float64), np.finfo(np.float32).eps)).astype(np.float32)
    # A voice: within 30 dB of the loudest stretch of the sound, and above a floor that a quiet room stays under.
    energy = np.log(np.maximum(power.sum(axis=1), 1e-10))
    loud = np.percentile(energy, 95)
    voiced = (energy > loud - 6.9) & (energy > _FLOOR)
    feats = feats[voiced]
    if not len(feats):
        return np.zeros((0, _BANDS), np.float32)
    return feats - feats.mean(axis=0, keepdims=True)


# Natural log of a frame's power for a very quiet sound (about -70 dB of full scale).
_FLOOR = float(np.log(_FRAME * (10 ** (-70 / 20)) ** 2 * _FFT))
SECONDS_PER_FRAME = _SHIFT / RATE


def voiceprint(graph: Graph, feats: np.ndarray) -> np.ndarray:
    """The 512 numbers of a voice from its features, length one."""
    out = graph.run({graph.inputs[0]: feats[None]})[0].reshape(-1).astype(np.float32)
    return out / max(float(np.linalg.norm(out)), 1e-9)
