"""deepcw_wide_judge: e04's wide DeepCW model as the chorus's tie-breaker.

With cw_decoder chorus, an itila2 call that DeepCW did not spot is held when DeepCW read, near it, a call one Morse
error away (itila2 reads AB3CX, DeepCW TB3CX: they disagree on who it is). The judge takes that bin's last JUDGE_S
seconds of its DeepCW channel (250 Hz complex, kept by the scanner, itila_sc_dcw4_history), makes them into the wide
model's audio (the tone at 800 Hz, 3200 Hz), reads them with e04's reference decoder (wide/decode_morse.py) and the
wide model, and the call goes out when the wide model reads it, and more often than DeepCW's call: two readers of three
agree. A tie settles nothing (TB3CX for AB3CX went out on one read each). The judge reads calls, not who is calling:
a held caller it reads cleanly goes out (N1TB calling II2Q, CQWW 20m).

Measured (13 recorded hours, the rule fixed on the first six; RBN: another skimmer within 1 kHz and 10 min): the held
calls it releases and that were not spotted otherwise were 29 then 58 calls, all on RBN, none unconfirmed (+2-3%).
It is never used for DeepCW-alone calls: there the wide model passed a bust (F6T for EF6T).

The model runs on a worker thread, one judgement at a time (a few dozen an hour in a contest, about a second of CPU
each), so the decode loop never waits for it; its answer is taken at the chorus's next pass."""
from __future__ import annotations

import hashlib
import logging
import os
import queue
import re
import threading
import time
import urllib.request
from collections import deque

import numpy as np

log = logging.getLogger('sparkgap')

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_FILE = os.path.join(HERE, 'wide', 'deepcw-wide.onnx')
META_FILE = os.path.join(HERE, 'wide', 'model.onnx.json')
MODEL_URL = ('https://raw.githubusercontent.com/e04/deepcw-engine/'
             '79104fbe1ea0abd09eb27c6ebf9c6bab364d0d7f/model.onnx')
MODEL_SHA256 = 'cd5ee38106348ad86a8f2d40ef1ce7dccea0d7f7fbfd0f2dee0fd1a8a28773ae'
CHAN_RATE = 250.0          # the DeepCW channel's sample rate (itila2_scanner.c: 2 kHz averaged 8:1)
JUDGE_S = 40.0             # seconds of the bin read; the scanner keeps HISTORY_S
HISTORY_S = 45.0
TONE_HZ = 800.0            # where the wide model's spectrogram is centred (400-1200 Hz)
TONE_SEARCH_HZ = 100.0     # the bin's tone is looked for this far from its centre
REJUDGE_S = 60.0           # one judgement of a call on a frequency per this
VETO_READS = 2             # a DeepCW+extractor call is vetoed only when the wide model reads itila2's call this often
                           # (and more than ours): live 12-18, one read held two real calls (PA3CWN for A3CWN,
                           # T77C for T77K; WF8Z-1, without the veto, spotted both)
REJUDGE_NO_S = 300.0       # ... and per this after the wide model did not read it (a fifth of the judgements were
                           # repeats of a call in the same hour, mostly after a no; CQWW, 12-16)
TOKEN = re.compile(r'[A-Z0-9/?]+')


def fetch_model(path=MODEL_FILE, url=MODEL_URL, sha=MODEL_SHA256, get=None):
    """path when it holds the pinned model, else fetched from e04's repository and checked; None on failure."""
    def ok(p):
        try:
            h = hashlib.sha256()
            with open(p, 'rb') as f:
                for chunk in iter(lambda: f.read(1 << 20), b''):
                    h.update(chunk)
            return h.hexdigest() == sha
        except OSError:
            return False
    if ok(path):
        return path
    try:
        data = get() if get else urllib.request.urlopen(url, timeout=60).read()
    except Exception as e:  # noqa: BLE001 — any failure leaves the judge off
        log.error("deepcw_wide_judge: the wide model could not be fetched from %s (%s); the judge is off", url, e)
        return None
    if hashlib.sha256(data).hexdigest() != sha:
        log.error("deepcw_wide_judge: %s is not the pinned wide model (sha256); the judge is off", url)
        return None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.part'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, path)
    log.info("deepcw_wide_judge: fetched the wide model to %s", path)
    return path


def channel_audio(iq, rate=CHAN_RATE, out_rate=3200, tone=TONE_HZ, search=TONE_SEARCH_HZ):
    """A bin's DeepCW channel (complex, rate Hz, the signal near 0 Hz) as real audio at out_rate with the strongest
    tone within search Hz moved to tone Hz, peak-normalised (the model wants each window at a usable level)."""
    iq = np.asarray(iq, dtype=np.complex128)
    n = len(iq)
    if n < int(rate):
        return np.zeros(0, dtype=np.float32)
    spec = np.abs(np.fft.fft(iq * np.hanning(n)))
    fr = np.fft.fftfreq(n, 1.0 / rate)
    near = np.abs(fr) <= search
    off = float(fr[near][np.argmax(spec[near])]) if near.any() else 0.0
    m = int(round(n * out_rate / rate))                      # resample by zero-padding the spectrum
    X = np.fft.fft(iq)
    Y = np.zeros(m, dtype=np.complex128)
    h = n // 2
    Y[:h] = X[:h]
    Y[-(n - h):] = X[h:]
    up = np.fft.ifft(Y) * (m / n)
    t = np.arange(m) / out_rate
    audio = np.real(up * np.exp(2j * np.pi * (tone - off) * t))
    peak = np.max(np.abs(audio))
    return (audio / peak * 0.5).astype(np.float32) if peak > 0 else audio.astype(np.float32)


class WideReader:
    """e04's reference decoder (wide/decode_morse.py) over one clip, with the wide model, one ONNX Runtime thread."""

    def __init__(self, model_path, meta_path=META_FILE):
        import importlib.util
        import onnxruntime as ort
        spec = importlib.util.spec_from_file_location('sg_wide_decode_morse', os.path.join(HERE, 'wide', 'decode_morse.py'))
        import sys
        self.dm = sys.modules.get('sg_wide_decode_morse') or importlib.util.module_from_spec(spec)
        if 'sg_wide_decode_morse' not in sys.modules:
            sys.modules['sg_wide_decode_morse'] = self.dm        # its dataclasses look themselves up there
            spec.loader.exec_module(self.dm)
        from pathlib import Path
        self.meta = self.dm.load_metadata(Path(meta_path))
        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        self.session = ort.InferenceSession(model_path, so, providers=['CPUExecutionProvider'])

    def read(self, audio):
        """The text the wide model reads in audio (real, at the model's sample rate): the whole clip at once, in the
        reference decoder's longest windows with its stitching (Decoder.finalize). Its live loop (a window every second)
        reads each second of a clip many times; at once is 3.4x less CPU with the same verdict on 39 of 40 held clips
        (CQWW, 12-16; the other one read once more). An int8 model was twice as slow on these CPUs, and clips shorter
        than 40 s lost calls (30 s: 7 of 40 verdicts changed, 20 s: 12; calls are sent once in 20-40 s)."""
        dm = self.dm
        d = dm.Decoder.__new__(dm.Decoder)
        d.metadata, d.session = self.meta, self.session
        d.stitcher, d.transcript = dm.PosteriorStitcher(self.meta), ''
        return d.finalize(audio)


class WideJudge:
    """Judges held calls on a worker thread. submit() takes the clip at once (the bin's audio as it is now);
    take() gives the calls judged since the last take whose clip the wide model read the call in."""

    def __init__(self, reader, clock=time.time):
        self.reader = reader
        self.clock = clock
        self._q = queue.Queue(maxsize=200)
        self._done = deque()
        self._lock = threading.Lock()
        self._asked = {}              # (call, kHz*10) -> when last submitted
        self._no = set()              # (call, kHz*10) whose last judgement the wide model did not read
        self.stats = {'asked': 0, 'yes': 0, 'no': 0, 'no_audio': 0, 'dropped': 0}
        threading.Thread(target=self._run, name='wide-judge', daemon=True).start()

    def wanted(self, call, f_khz, now):
        """False when this call on this frequency was judged in the last REJUDGE_S."""
        key = (call, round(f_khz * 10))
        t = self._asked.get(key)
        return t is None or now - t >= (REJUDGE_NO_S if key in self._no else REJUDGE_S)

    def submit(self, spot, rival, iq, now):
        key = (spot['call'], round(spot['freq_khz'] * 10))
        self._asked[key] = now
        if len(self._asked) > 5000:
            self._asked = {k: t for k, t in self._asked.items() if now - t < REJUDGE_NO_S}
            self._no &= set(self._asked)
        if iq is None or len(iq) < int(10 * CHAN_RATE):
            self.stats['no_audio'] += 1
            return False
        try:
            self._q.put_nowait((spot, rival, iq))
        except queue.Full:
            self.stats['dropped'] += 1
            return False
        self.stats['asked'] += 1
        return True

    def _run(self):
        while True:
            spot, rival, iq = self._q.get()
            try:
                t0 = time.process_time()
                text = self.reader.read(channel_audio(iq))
                cpu = time.process_time() - t0
                toks = TOKEN.findall(text.upper())
                n, nr = toks.count(spot['call']), toks.count(rival)
                # it sides with itila2 only when it reads itila2's call more often than DeepCW's: a tie settles
                # nothing (TB3CX, itila2's read of AB3CX with the leading dit lost, read once each, went out: CQWW 80m)
                # a DeepCW+extractor call (two voices already) is only vetoed: held when itila2's call is read more
                if spot.get('_rival_by') == 'itila2':
                    yes = not ((nr > n and nr >= VETO_READS)                     # itila2's call, read more and twice
                               or (nr == n and n >= 1 and spot.get('_tie_hold')))   # a tie: the known station
                else:
                    yes = n >= 1 and n > nr
                self.stats['yes' if yes else 'no'] += 1
                key = (spot['call'], round(spot['freq_khz'] * 10))
                (self._no.discard if yes else self._no.add)(key)
                log.info("WIDE judge %s %.1f (%s read %s): wide read it %d times, %s %d; %s (%.2f s CPU)",
                         spot['call'], spot['freq_khz'], spot.get('_rival_by', 'DeepCW'), rival, n, rival, nr,
                         'spot' if yes else 'held', cpu)
                if yes:
                    spot['_beat'] = rival      # the call it won over: the chorus holds that one there (#275)
                    with self._lock:
                        self._done.append(spot)
            except Exception:  # noqa: BLE001 — a judgement that fails holds the call, as without the judge
                log.exception("WIDE judge %s %.1f failed; held", spot.get('call'), spot.get('freq_khz', 0.0))
            finally:
                self._q.task_done()

    def take(self):
        with self._lock:
            out = list(self._done)
            self._done.clear()
        return out

    def drain(self, timeout=30.0):
        """Wait until every submitted clip is judged (file mode's end, tests)."""
        end = time.time() + timeout
        while self._q.unfinished_tasks and time.time() < end:
            time.sleep(0.05)
