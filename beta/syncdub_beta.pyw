#!/usr/bin/env python3
"""syncdub: 日本語吹き替え音声を英語版映像に区間指定で合わせるツール (単体ファイル版)。syncdub GUI: 日本語吹き替え音声を英語版映像に区間指定で合わせるツール。

操作の流れ
  1. 英語版映像と日本語録画を指定して「読み込み」
  2. 上段=英語版 / 下段=日本語録画 の波形。クリックでカーソル移動、
     ホイール=ズーム、Shift+ホイール or 右ドラッグ=横移動
  3. 英語側と日本語側で「同じ場面」にカーソルを置く(←→でフレーム単位、Shiftで1秒、Ctrlで10フレーム)
     「A 自動吸着」で英語側カーソル位置の音に日本語側カーソルを自動で合わせられる
  4. 「S 開始点」→ 区間の終わりで同様に合わせて「E 終了点」で区間を追加
     (CMなど日本語側だけにある部分は、どの区間にも入れなければ消える)
  5. 「区間を検証」でズレを確認 → 「合成」
キー: S 開始点 / E 終了点 / A 自動吸着 / Space 再生 / ←→ フレーム移動 / Tab 英語⇔日本語の切替

要件: Python 3 + numpy / ffmpeg・ffprobe・ffplay (PATH)
"""
import base64
import concurrent.futures
import contextlib
import os
import urllib.request
import io
import queue
import shutil
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:  # ドラッグ&ドロップ対応(任意): pip install tkinterdnd2
    from tkinterdnd2 import DND_FILES, TkinterDnD
    _TkBase = TkinterDnD.Tk
except Exception:  # noqa: BLE001
    DND_FILES, _TkBase = None, tk.Tk

import argparse
import hashlib
import json
import re
from datetime import datetime
import subprocess as _subprocess


class Cancelled(BaseException):
    """「中止」で ffmpeg を止めたときに投げる(普通の Exception では握りつぶされないように BaseException)。"""


_LIVE = set()                      # 動いている ffmpeg など
_LIVE_LOCK = threading.Lock()
_CANCEL = threading.Event()        # 立っている間は、新しい外部プログラムを始めない(ソフトを終わるときだけ使う)
_TL = threading.local()            # スレッドごとの「いまの仕事」(Job)


class Job:
    """中止できる仕事(自動合わせ・合成・切り出し・録画から探す)1つぶん。中止は、その仕事が動かしている ffmpeg だけを止める
    (ほかのタブで動いている仕事は止めない)。仕事をするスレッドのはじめに use() を呼ぶ。"""

    def __init__(self):
        self.ev = threading.Event()
        self.procs = set()

    def use(self):
        _TL.job = self

    def cancel(self):
        with _LIVE_LOCK:
            self.ev.set()
            for p in list(self.procs):
                try:
                    p.kill()
                except OSError:
                    pass

    def check(self):
        """計算だけの所(ffmpeg を動かしていない所)で、中止されていれば Cancelled を投げる。"""
        if self.ev.is_set() or _CANCEL.is_set():
            raise Cancelled()


def cancel_all():
    """動いている外部プログラム(ffmpeg)を、全部止める(ソフトを終わるとき)。止めた処理は Cancelled を投げる。"""
    _CANCEL.set()
    with _LIVE_LOCK:
        for p in list(_LIVE):
            try:
                p.kill()
            except OSError:
                pass


class _Sub:
    """subprocess の代わり。run だけ、動いている間「止められる」ように登録する。"""

    def __getattr__(self, n):
        return getattr(_subprocess, n)

    def run(self, cmd, input=None, capture_output=False, check=False, timeout=None, **kw):
        job = getattr(_TL, "job", None)
        off = lambda: _CANCEL.is_set() or (job is not None and job.ev.is_set())  # noqa: E731
        if off():
            raise Cancelled()
        if capture_output:
            kw["stdout"] = kw["stderr"] = _subprocess.PIPE
        if input is not None:
            kw["stdin"] = _subprocess.PIPE
        p = _subprocess.Popen(cmd, **kw)
        with _LIVE_LOCK:
            _LIVE.add(p)
            if job is not None:
                job.procs.add(p)
            if off():          # 始めるのと同時に中止されたとき
                p.kill()
        try:
            out, err = p.communicate(input, timeout=timeout)   # 時間切れ(TimeoutExpired)のときも、下で止めてから投げ直す
        except BaseException:
            p.kill()
            p.wait()
            raise
        finally:
            with _LIVE_LOCK:
                _LIVE.discard(p)
                if job is not None:
                    job.procs.discard(p)
        if off() and p.returncode != 0:
            raise Cancelled()
        if check and p.returncode:
            raise _subprocess.CalledProcessError(p.returncode, cmd, out, err)
        return _subprocess.CompletedProcess(cmd, p.returncode, out, err)


subprocess = _Sub()


def rm_retry(path, tries=8):
    """書きかけのファイルを消す。止めた直後は使用中で消せないことがあるので、少し待って何度か試す。"""
    for _ in range(tries):
        try:
            Path(path).unlink(missing_ok=True)
            return True
        except OSError:
            time.sleep(0.3)
    return False


def replace_retry(src, dst, tries=10):
    """出来上がったファイルを、本来の名前に置きかえる。ウイルス対策ソフトなどが一瞬つかんでいることがあるので、少し待って何度か試す。"""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError as ex:
            if i == tries - 1:
                raise PermissionError(f"Permission denied: {dst} に置きかえられません(ほかのアプリで開かれていないか確かめてください)") from ex
            time.sleep(0.5)


import sys
from pathlib import Path

# ---------------------------------------------------------------- 時刻の解釈


def parse_time(v, fps=None):
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    m = re.fullmatch(r"(\d+)f", s)
    if m:
        if not fps:
            raise ValueError(f"フレーム指定 '{s}' には fps が必要です")
        return int(m.group(1)) / fps
    parts = s.split(":")
    if len(parts) == 4:  # HH:MM:SS:FF
        if not fps:
            raise ValueError(f"'{s}' には fps が必要です")
        h, mi, se, ff = parts
        return int(h) * 3600 + int(mi) * 60 + int(se) + int(ff) / fps
    if len(parts) in (2, 3):
        sec = 0.0
        for p in parts:
            sec = sec * 60 + float(p)
        return sec
    return float(s)


# ---------------------------------------------------------------- ffprobe


def run(cmd, **kw):
    if sys.platform == "win32":  # .pyw から呼んでもコンソールが出ないように
        kw.setdefault("creationflags", 0x08000000)
    # 日本語Windowsの既定(cp932)で読むと文字化けするのでUTF-8固定
    return subprocess.run(cmd, check=True, capture_output=True, encoding="utf-8", errors="replace", **kw)


def probe(path):
    # ファイル名やタグ(日本語・記号を含みやすい)は取得せず、必要な数値項目だけ読む
    out = run(["ffprobe", "-v", "error", "-show_entries",
               "format=start_time,duration:stream=index,codec_type,codec_name,channels,sample_rate,"
               "start_time,avg_frame_rate,field_order", "-of", "json", str(path)]).stdout
    try:
        return json.loads(out)
    except ValueError:  # 念のため: 不正なバックスラッシュを無害化して再試行
        return json.loads(re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", out))


def fmt_start(info):
    return float(info["format"].get("start_time") or 0.0)


def fmt_duration(info):
    return float(info["format"].get("duration") or 0.0)


def video_start_offset(info):
    """映像の最初のフレーム時刻 - コンテナ開始時刻。時刻指定の基準(=0)を映像の先頭に置くための補正量。"""
    for st in info["streams"]:
        if st["codec_type"] == "video" and st.get("start_time") not in (None, "N/A"):
            return max(0.0, float(st["start_time"]) - fmt_start(info))
    return 0.0


_START_SHIFT = {}


def input_start_shift(path, maps):
    """ffmpeg が、この入力の時刻の基準(0秒)を、コンテナの開始時刻からどれだけ後ろへ動かすか(秒)。ふつうは 0。
    TS / m2ts / VOB などでは、ffmpeg は「使うストリームの中で、いちばん早い開始時刻」を 0秒にする。そのため、日本語の録画から音声だけを
    使うとき、音声が映像より遅れて始まる録画だと、音声の時刻がその分だけ前へ詰まる(フィルターの中の時刻が、映像を基準にした時刻とずれる)。
    どの形式・どの版の ffmpeg で起きるかを表に持つかわりに、同じ使い方(maps = 使うストリーム)で ffmpeg に入力を開かせて、
    「Correcting start time … by N us」の記録から読む。読めなければ 0(今までと同じ動き)。"""
    key = (str(path), tuple(maps))
    try:
        key += (os.path.getmtime(path), os.path.getsize(path))
    except OSError:
        pass
    if key in _START_SHIFT:
        return _START_SHIFT[key]
    v = 0.0
    try:
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "debug", "-i", str(path)]
        for m in maps:
            cmd += ["-map", m]
        r = subprocess.run(cmd + ["-t", "0", "-f", "null", "-"], capture_output=True, timeout=120,
                           **({"creationflags": 0x08000000} if sys.platform == "win32" else {}))
        m = re.search(rb"Correcting start time[^\n]*? by (-?\d+)", r.stderr or b"")
        if m:
            v = int(m.group(1)) / 1e6
    except (OSError, subprocess.SubprocessError, ValueError):
        v = 0.0
    _START_SHIFT[key] = v
    return v


_SRC_KIND = {}
TS_PREROLL = 2.0      # TS 系の映像を途中から読むとき、目当ての位置よりこの秒数だけ手前から読み始める(キーフレームを1つは含めるため)


def source_kind(path):
    """(TS 系の入れものか, 映像があるか, 音声があるか)。TS 系 = mpegts(ts / m2ts) と mpeg(VOB / mpg)。分からなければ (False, True, True)。
    TS 系は、途中から読む(-ss)ときに気をつけることが2つあるので、見分ける(video_read_cmd / KEEP_STREAMS)。"""
    key = str(path)
    try:
        key = (key, os.path.getmtime(path), os.path.getsize(path))
    except OSError:
        pass
    if key not in _SRC_KIND:
        try:
            r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=format_name:stream=codec_type", "-of", "json", str(path)],
                               capture_output=True, timeout=120, **({"creationflags": 0x08000000} if sys.platform == "win32" else {}))
            d = json.loads(r.stdout.decode("utf-8", "ignore") or "{}")
            names = str(d.get("format", {}).get("format_name", "")).split(",")
            kinds = [x.get("codec_type") for x in d.get("streams", [])]
            _SRC_KIND[key] = (any(n in ("mpegts", "mpeg") for n in names), "video" in kinds, "audio" in kinds)
        except Exception:  # noqa: BLE001
            _SRC_KIND[key] = (False, True, True)
    return _SRC_KIND[key]


# TS 系の入力から、映像だけ・音声だけを -ss つきで読むと、ffmpeg が時刻の基準を動かし(input_start_shift)、読み始める位置が不規則にずれる
# (音声: 位置がずれて長さも足りない / 映像: コンテナの開始時刻の分だけ遅れて、同じコマが続く)。
# 読まないほうのストリームも「中身そのままで捨てる」出力として使っておくと、基準がコンテナの開始時刻のままになる。
# 出力が2つになるので、入力に -t を付けて読む長さを切ること(付けないと、ファイルの終わりまで読んでしまう)。1つ目の出力は pipe:1 と書く。
def keep_streams(path, video=True, audio=True):
    ts, has_v, has_a = source_kind(path)
    if not ts:
        return []
    maps = (["-map", "0:v?"] if video and has_v else []) + (["-map", "0:a?"] if audio and has_a else [])
    return maps + ["-c", "copy", "-f", "null", "-"] if maps else []


def video_read_cmd(path, ss, dur, vf, out, one=False, pre=()):
    """映像を「コンテナの開始から ss 秒」の所から読む ffmpeg のコマンドを作る。
    dur: 読む長さ(None = 最後まで)。vf: フィルター。out: 出力側の引数(最後の "-" は標準出力)。one: 1コマだけ読む。pre: -i より前に足す引数。
    ・ふつうの入れもの(mkv / mp4 など)は、今までと同じコマンド。
    ・TS 系は、(1) 音声も使っていることにして時刻の基準を動かさない (2) 目当てより TS_PREROLL 秒手前から読んで、フィルターで目当ての位置まで捨てる。
      (2) をしないと、目当ての位置の「次の」キーフレームから始まってしまい、最初の最大1つ分の GOP(0.5秒ほど)が、同じコマで埋まる。
    ・最初から最後まで読むとき(ss = 0, dur = None)は、最初のコマを 0秒に置く(映像が遅れて始まるファイルで、同じコマで埋まらないように)。"""
    ts, _has_v, has_a = source_kind(path)
    cmd = ["ffmpeg", "-v", "error", "-nostdin", *pre]
    out = list(out)
    if ss <= 0 and dur is None and not one:
        return cmd + ["-i", str(path), "-an", "-sn", "-vf", "setpts=PTS-STARTPTS," + vf] + out
    if not ts:
        if ss > 0:
            cmd += ["-ss", f"{ss:.4f}"]
        if dur is not None:
            cmd += ["-t", f"{dur:.4f}"]
        return cmd + ["-i", str(path)] + (["-frames:v", "1"] if one else ["-an", "-sn"]) + ["-vf", vf] + out
    if dur is None:
        dur = 0.5 if one else None
    s0 = max(ss - TS_PREROLL, 0.0)
    lead = max(ss, 0.0) - s0
    if s0 > 0:
        cmd += ["-ss", f"{s0:.4f}"]
    if dur is not None:
        cmd += ["-t", f"{dur + lead + 0.1:.4f}"]
    tr = f"trim=start={lead:.4f}" + (f":duration={dur:.4f}" if dur is not None and not one else "") + ",setpts=PTS-STARTPTS,"
    keep = ["-map", "0:a?", "-c", "copy", "-f", "null", "-"] if has_a and dur is not None else []
    if out and out[-1] == "-":
        out[-1] = "pipe:1"
    return cmd + ["-i", str(path), "-map", "0:v:0", "-sn", "-vf", tr + vf] + (["-frames:v", "1"] if one else []) + out + keep


def audio_streams(info):
    return [s for s in info["streams"] if s["codec_type"] == "audio"]


JP_CH = {"": "そのまま (ふつうの録画)", "left": "左の音だけ (二か国語音声の主音声など)", "right": "右の音だけ"}


def channel_pan(info, a_index, ch, layout="stereo"):
    """二か国語音声のように左右で別の音が入っているとき、片方だけを使うための ffmpeg のフィルター("pan=…")。使わないときは ""。
    2チャンネルの音声だけが対象(モノラルや 5.1ch では、何もしない)。"""
    auds = audio_streams(info)
    if ch not in ("left", "right") or not 0 <= a_index < len(auds) or int(auds[a_index].get("channels") or 0) != 2:
        return ""
    c = "c0" if ch == "left" else "c1"
    return f"pan=mono|c0={c}" if layout == "mono" else f"pan=stereo|c0={c}|c1={c}"


def video_fps(info):
    for s in info["streams"]:
        if s["codec_type"] == "video":
            n, d = s.get("avg_frame_rate", "0/1").split("/")
            if int(d):
                return int(n) / int(d)
    return None


# ---------------------------------------------------------------- 区間の正規化


class Seg:
    def __init__(self, en_start, en_end, jp_start=None, jp_end=None, fit="stretch", note="", english=False):
        self.en_start, self.en_end = en_start, en_end
        self.jp_start, self.jp_end = jp_start, jp_end
        self.fit, self.note = fit, note
        self.english = english  # True: この区間は英語版の音声をそのまま使う
        self.resample = False   # True: 伸び縮みを、回転数を変える方式で行う(速さと一緒に音の高さも変わる。PAL版の録画を元の速さに戻すとき)

    @property
    def silent(self):
        return self.jp_start is None and not self.english

    @property
    def dur(self):
        return self.en_end - self.en_start


def load_segments(proj, en_dur, en_fps, jp_fps):
    segs = []
    for i, d in enumerate(proj["segments"]):
        t = d.get("type", "match")
        es = parse_time(d["en_start"], en_fps)
        ee = parse_time(d["en_end"], en_fps) if "en_end" in d else None
        if t in ("silence", "english"):
            if ee is None:
                raise ValueError(f"segments[{i}]: {t} には en_end が必要")
            segs.append(Seg(es, ee, note=d.get("note", ""), english=(t == "english")))
            continue
        js = parse_time(d["jp_start"], jp_fps)
        je = parse_time(d["jp_end"], jp_fps) if "jp_end" in d else None
        if ee is None and je is None:
            raise ValueError(f"segments[{i}]: en_end か jp_end のどちらかが必要")
        if ee is None:
            ee = es + (je - js)
        fit = d.get("fit", "stretch")
        if fit not in ("stretch", "pad", "trim"):
            raise ValueError(f"segments[{i}]: fit は stretch/pad/trim")
        if es < 0:        # 映像の先頭より前の部分は使えない(残すと、そのぶん全体が後ろへずれる)
            if ee <= 0:
                continue
            js += -es * ((je - js) / (ee - es) if je is not None else 1.0)
            es = 0.0
        segs.append(Seg(es, ee, js, je, fit, d.get("note", "")))
    segs.sort(key=lambda s: s.en_start)
    for a, b in zip(segs, segs[1:]):
        if b.en_start < a.en_end - 1e-6:
            raise ValueError(f"区間が重なっています: {a.en_start}-{a.en_end} と {b.en_start}-{b.en_end}")
    for s in segs:
        if s.dur <= 0:
            raise ValueError(f"区間の長さが0以下: {s.en_start}-{s.en_end}")
    # ひと続きで、速さの割合も同じ伸び縮みの区間は、1つにまとめる(速さの違う版(PAL版)では、全部の区間が伸び縮みになる。
    # 細かく分かれたままだと、つなぎ目ごとに切り位置を測ることになり、時間がかかる)
    merged = []
    for s in segs:
        p = merged[-1] if merged else None
        if (p is not None and not p.english and not s.english and p.fit == s.fit == "stretch" and p.jp_end is not None
                and s.jp_end is not None and abs(p.en_end - s.en_start) < 2e-3 and abs(p.jp_end - s.jp_start) < 2e-3
                and abs((p.jp_end - p.jp_start) / p.dur - (s.jp_end - s.jp_start) / s.dur) < 2e-5):
            p.en_end, p.jp_end = s.en_end, s.jp_end
        else:
            merged.append(s)
    segs = merged
    if proj.get("jp_pitch") == "follow":
        for s in segs:
            s.resample = True
    # 隙間と末尾を無音で埋める
    full, t = [], 0.0
    for s in segs:
        if s.en_start > t + 1e-6:
            full.append(Seg(t, s.en_start, note="(自動)隙間"))
        full.append(s)
        t = s.en_end
    if en_dur and en_dur > t + 1e-6:
        full.append(Seg(t, en_dur, note="(自動)末尾"))
    return full


# ---------------------------------------------------------------- フィルタ生成


def atempo_chain(r):
    """atempo は 0.5〜2.0 のみ。範囲外は連結。"""
    parts = []
    while r > 2.0:
        parts.append("atempo=2.0")
        r /= 2.0
    while r < 0.5:
        parts.append("atempo=0.5")
        r /= 0.5
    parts.append(f"atempo={r:.9f}")
    return ",".join(parts)


def resample_chain(sr, r, dur):
    """回転数を変えて速さを r 倍にするフィルター(音の高さも r 倍になる)。dur: 出来上がりの長さ(秒)。
    asetrate は整数しか受け付けない(48014.91 → 48015)。そのまま使うと、長い区間の終わりで数ミリ秒ずれて(18分で最大 11ミリ秒)、
    次の区間と波形が続かず、つなぎ目でプツッと鳴る。丸めの影響が 0.02ミリ秒を超えるときは、先にサンプリング周波数を
    少しだけ上げて(sr〜sr+4000)、「整数 ÷ 整数」が r にいちばん近くなる組にする。"""
    a = int(round(sr * r))
    if abs(a / sr / r - 1) * dur <= 2e-5:
        return f"asetrate={a},aresample={sr}"
    b = np.arange(sr, sr + 4001)
    k = int(np.argmin(np.abs(np.round(b * r) / b - r)))
    return f"aresample={b[k]},asetrate={int(round(b[k] * r))},aresample={sr}"


def _seg_src_end(x):
    return x.jp_end if x.jp_end is not None else x.jp_start + x.dur


def _seg_continuous(a, b):
    """a の直後に b が来て、元の音も途切れずつながっているか (つながっているなら、境目にフェードは不要)。"""
    if a is None or a.silent or b.silent or a.english != b.english or abs(a.en_end - b.en_start) > 2e-3:
        return False
    if a.english:
        return True
    return abs(_seg_src_end(a) - b.jp_start) < 2e-3


def _seg_atempo(x):
    """この区間は、音の高さを保つ伸び縮み(atempo)で合成するか。"""
    if x.silent or x.english or x.fit != "stretch" or x.jp_end is None or x.dur <= 0.2 or x.resample:
        return False
    return abs((x.jp_end - x.jp_start) / x.dur - 1) > STRETCH_RESAMPLE_MAX


def stretch_carry(segs, joins):
    """区間ごとの「日本語の読み出し位置のずらし」(秒)と、それが確定しているか、を返す。
    音の高さを保つ伸び縮みは、波形を切り貼りして作るので、終わりの位置が元の音と数ミリ秒ずれる。そのまま次の区間をつなぐと
    波形が続かず、プツッと鳴る。そこで、伸び縮みの終わりの波形が元の音のどこに当たるか(joins[i] = (頭の位置, 終わりのずれ))を測っておき、
    続きの区間をそのずれの分だけずらして読み出す。重ねたりフェードしたりはしない(切る位置を合わせるだけ)。
    ずらしは、音がひと続きのあいだだけ引き継ぐ。"""
    carry, known, out = 0.0, True, []
    for i, x in enumerate(segs):
        if x.silent or x.english or not (i > 0 and _seg_continuous(segs[i - 1], x)):
            carry, known = 0.0, True
        out.append((carry, known))
        if not x.silent and not x.english and _seg_atempo(x):
            if joins is not None and i in joins:
                carry += joins[i][1]
            else:
                known = False
    return out


def measure_stretch_joins(segs, src, a_index, jp_off, sr, layout, tmp=None, pre=(), pan=""):
    """音の高さを保つ伸び縮みの区間について、前後の区間と波形がぴったり続く切り位置を測る。戻り値 {区間の番号: (頭の位置, 終わりのずれ)}。
    合成と同じ処理で、伸び縮みさせた音を一度だけ作ってみて、頭と終わりの波形を元の音と突き合わせる。
    pan: 左右の片方だけを使うときのフィルター(channel_pan)。合成と同じものを渡す。"""
    import tempfile
    import wave
    joins = {}
    fmt = f"aformat=sample_fmts=fltp:sample_rates={sr}:channel_layouts={layout}"
    W = int(0.02 * sr)

    def rd(f):
        with wave.open(f) as w:
            return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float64)

    def nc(a, b):
        if len(a) != len(b) or not len(a):
            return -1.0
        a, b = a - a.mean(), b - b.mean()
        d = float(np.linalg.norm(a) * np.linalg.norm(b))
        return float((a * b).sum() / d) if d > 1e-6 else -1.0
    while True:
        st = stretch_carry(segs, joins)
        todo = [i for i, x in enumerate(segs) if not x.silent and not x.english and _seg_atempo(x) and i not in joins and st[i][1]]
        if not todo:
            return joins
        d = tempfile.mkdtemp(prefix="syncdub_join_")
        files, lines, maps = [], [], []
        outs = "".join(f"[s{k}_{q}]" for k in range(len(todo)) for q in range(3))
        lines.append(f"[0:a:{a_index}]{pan + ',' if pan else ''}{fmt},apad=pad_dur=7200,asplit={3 * len(todo)}{outs}")
        geo = {}
        for k, i in enumerate(todo):
            x = segs[i]
            js, je = x.jp_start + jp_off + st[i][0], x.jp_end + jp_off + st[i][0]
            r = (je - js) / x.dur
            a0 = min(0.1, max(js, 0.0))
            geo[i] = (a0, r, x.dur)
            lines.append(f"[s{k}_0]atrim={js - a0:.6f}:{je + 0.1:.6f},asetpts=PTS-STARTPTS,apad=whole_dur={je - js + a0 + 0.1:.6f},{atempo_chain(r)}[y{k}]")
            lines.append(f"[s{k}_1]atrim={js:.6f}:{js + 0.03:.6f},asetpts=PTS-STARTPTS[h{k}]")
            lines.append(f"[s{k}_2]atrim={max(je - 0.03, 0.0):.6f}:{je + 0.06:.6f},asetpts=PTS-STARTPTS[t{k}]")
            for tag in "yht":
                f = str(Path(d) / f"{tag}{k}.wav")
                files.append(f)
                maps += ["-map", f"[{tag}{k}]", "-ac", "1", "-c:a", "pcm_s16le", f]
        if tmp is not None:
            tmp.extend(files)
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-vn", *pre, "-i", src, "-filter_complex", ";".join(lines)] + maps,
                           capture_output=True, check=True, **({"creationflags": 0x08000000} if sys.platform == "win32" else {}))
            for k, i in enumerate(todo):
                a0, r, D = geo[i]
                y, hx, tx = (rd(str(Path(d) / f"{tag}{k}.wav")) for tag in "yht")
                # 頭: 伸び縮みさせた音の中で、元の音の頭(hx)とぴったり合う所
                c, rad = int(round(a0 / r * sr)), int(0.02 * sr)
                sc = [nc(y[c + u:c + u + W], hx[:W]) if c + u >= 0 else -1.0 for u in range(-rad, rad + 1)]
                u = int(np.argmax(sc))
                h = c + u - rad if sc[u] >= 0.8 else c
                # 終わり: 伸び縮みさせた音の終わり(のすぐ先)の波形が、元の音のどこに当たるか
                e = h + int(round(D * sr))
                sc = [nc(tx[v:v + W], y[e:e + W]) for v in range(0, len(tx) - W)]
                v = int(np.argmax(sc)) if sc else 0
                eps = v / sr - 0.03 if sc and sc[v] >= 0.8 else 0.0
                joins[i] = (h / sr, eps)
        except (OSError, ValueError, _subprocess.CalledProcessError):
            for i in todo:      # 測れなければ、そのまま切る(合成は続ける)
                a0, r, _D = geo.get(i, (0.1, 1.0, 0.0))
                joins.setdefault(i, (a0 / r, 0.0))
        finally:
            for f in files:
                Path(f).unlink(missing_ok=True)
            try:
                Path(d).rmdir()
            except OSError:
                pass


def build_filter(segs, jp_off, a_index, sr, layout, fade, in_idx=0, lead=0.0, en_idx=None, en_off=0.0, joins=None, pan=""):
    """pan: 日本語の録画の、左右の片方だけを使うときのフィルター(channel_pan)。
    en_idx: 英語版の音声を使う区間(type=english)がある場合の、英語版ファイルの入力番号。
    joins: measure_stretch_joins の結果(音の高さを保つ伸び縮みの区間を、前後とぴったりつなぐための切り位置)。"""
    fmt = f"aformat=sample_fmts=fltp:sample_rates={sr}:channel_layouts={layout}"
    continuous = _seg_continuous
    carry = stretch_carry(segs, joins)
    nj = sum(1 for s in segs if not s.silent and not s.english)
    ne = sum(1 for s in segs if s.english)
    if ne and en_idx is None:
        ne = 0  # 英語版が入力にない時は無音にする
    lines, labels, kj, ke = [], [], 0, 0
    for tag, n, idx, ai in (("j", nj, in_idx, a_index), ("e", ne, en_idx, 0)):
        if n:
            outs = "".join(f"[s{tag}{i}]" for i in range(n))
            # 音の終わりのあとに無音を足しておく。区間が録画の終わりを越えていても、切り出した結果が空にならないようにする
            # (空のままだと、あとの無音埋めが働かず、時刻のおかしい音が出て合成が失敗する)。使われない分は作られない
            pad = (pan + "," if pan and tag == "j" else "") + fmt + ",apad=pad_dur=7200"
            lines.append(f"[{idx}:a:{ai}]{pad},asplit={n}{outs}" if n > 1 else f"[{idx}:a:{ai}]{pad}[s{tag}0]")
    warns = []

    for i, s in enumerate(segs):
        D = s.dur
        f = min(fade, D / 2)
        f_in = 0.0 if i > 0 and continuous(segs[i - 1], s) else f
        f_out = 0.0 if i + 1 < len(segs) and continuous(s, segs[i + 1]) else f
        if s.silent or (s.english and not ne):
            lines.append(f"anullsrc=r={sr}:cl={layout},atrim=0:{D:.6f},asetpts=PTS-STARTPTS[o{i}]")
        else:
            if s.english:
                es = s.en_start + en_off  # 英語版: 映像の先頭=0 → コンテナ時刻へ
                chain = [f"atrim={es:.6f}:{es + D:.6f}", "asetpts=PTS-STARTPTS"]
                src = f"[se{ke}]"
                ke += 1
            else:
                # ffmpegは入力のタイムスタンプをコンテナ開始=0に正規化する。
                # 指定時刻は映像の先頭=0 なので、その差(jp_off)を足す。
                js = s.jp_start + jp_off + carry[i][0]      # carry: 手前の伸び縮みと波形を続けるための、数ミリ秒のずらし
                je = (s.jp_end + jp_off + carry[i][0]) if s.jp_end is not None else js + D
                jdur = je - js
                if s.fit == "stretch" and abs(jdur - D) > 1e-6:
                    r = jdur / D
                    if abs(r - 1) > 0.05:
                        warns.append(f"区間{i} ({s.en_start:.3f}-{s.en_end:.3f}): 速度比 {r:.3f} は大きい")
                    # atempo は出力の頭と末尾に数msの欠け(無音)ができるため、前後に余白をつけて通し、
                    # 余白ぶんを切り捨てる (これをしないと、区間の境目で「ぶつぶつ」と音が途切れる)
                    a0 = min(0.1, max(js, 0.0))
                    a1 = 0.1
                    if abs(r - 1) <= STRETCH_RESAMPLE_MAX or s.resample:
                        # 速さの違いがごくわずかなら、テープの回転を少し変えるのと同じ方法(サンプリング周波数の変換)で合わせる。
                        # 波形がそのままつながるので、境目で鳴らない。音の高さもその割合だけ変わるが、この範囲なら聞き分けられない
                        stretch = resample_chain(sr, r, D)
                    else:
                        # 音の高さを保ったまま、速さだけ変える。前後の区間とは、波形がぴったり続く位置で切ってつなぐ(stretch_carry)
                        stretch = atempo_chain(r)
                    h0 = joins[i][0] if joins and i in joins and _seg_atempo(s) else a0 / r
                    # 日本語の音がその範囲にない(録画の終わりを越えている)ときも、無音で埋めてから伸縮する。
                    # (埋めないと、伸縮の処理に音が1つも届かず、時刻のおかしい音が出て合成が失敗する)
                    chain = [f"atrim={js - a0:.6f}:{je + a1:.6f}", "asetpts=PTS-STARTPTS",
                             f"apad=whole_dur={jdur + a0 + a1:.6f}", stretch,
                             f"atrim={h0:.6f}:{h0 + D:.6f}", "asetpts=PTS-STARTPTS"]
                else:
                    chain = [f"atrim={js:.6f}:{je:.6f}", "asetpts=PTS-STARTPTS"]
                src = f"[sj{kj}]"
                kj += 1
            chain.append(f"apad=whole_dur={D:.6f}")
            chain.append(f"atrim=0:{D:.6f}")
            chain.append("asetpts=PTS-STARTPTS")
            if f_in > 0:
                chain.append(f"afade=t=in:d={f_in:.4f}:curve=hsin")
            if f_out > 0:
                chain.append(f"afade=t=out:st={D - f_out:.6f}:d={f_out:.4f}:curve=hsin")
            lines.append(src + ",".join(chain) + f"[o{i}]")
        labels.append(f"[o{i}]")
    if lead > 1e-6:  # 英語版の映像先頭がコンテナ開始より遅い分だけ、先頭に無音を置く
        lines.append(f"anullsrc=r={sr}:cl={layout},atrim=0:{lead:.6f},asetpts=PTS-STARTPTS[olead]")
        labels.insert(0, "[olead]")
    lines.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1[aout]")
    return ";\n".join(lines), warns


def clip_segments(segs, c0, c1):
    """英語版の c0〜c1 だけを残し、時刻を c0=0 に詰めた区間リストを返す (切り出し用)。"""
    out = []
    for s in segs:
        a, b = max(s.en_start, c0), min(s.en_end, c1)
        if b - a <= 1e-6:
            continue
        n = Seg(a - c0, b - c0, s.jp_start, s.jp_end, s.fit, s.note, s.english)
        n.resample = s.resample
        if s.jp_start is not None and s.dur > 0:
            je = s.jp_end if s.jp_end is not None else s.jp_start + s.dur
            r = (je - s.jp_start) / s.dur  # 日本語側は、切り詰めた分だけ(速度比をかけて)進める
            n.jp_start = s.jp_start + (a - s.en_start) * r
            if s.jp_end is not None:
                n.jp_end = s.jp_start + (b - s.en_start) * r
        out.append(n)
    return out


def render_preview(proj, c0, c1, wav):
    """出来上がりの日本語の音声のうち、英語版の c0〜c1 秒の部分だけを wav に作る(手動調整の「前後を試聴」用)。
    合成と同じ処理(load_segments → build_filter)を使うので、つなぎ目の聞こえ方は、合成したものと同じになる。
    速くするため、素材は必要な所の少し手前から読む。"""
    en_path, jp_path = proj["en_video"], proj["jp_media"]
    en, jp = probe(en_path), probe(jp_path)
    segs = load_segments(proj, fmt_duration(en), proj.get("en_fps") or video_fps(en), proj.get("jp_fps") or video_fps(jp))
    segs = clip_segments(segs, c0, c1)
    if not segs:
        raise ValueError("この位置には、区間がありません")
    sr, layout = 48000, "stereo"
    fade = float(proj.get("fade_ms", 3)) / 1000
    jp_a = int(proj.get("jp_audio_stream", 0))
    # 日本語の録画も英語版も、ここでは音声だけを読む。TS などで時刻の基準が動く分を引いておく(input_start_shift)
    jp_off = video_start_offset(jp) - input_start_shift(jp_path, [f"0:a:{jp_a}"])
    en_off = video_start_offset(en) - (input_start_shift(en_path, ["0:a:0"]) if any(x.english for x in segs) else 0.0)
    js = [x.jp_start for x in segs if not x.silent and not x.english]
    sj = max(0.0, min(js) + jp_off - 2.0) if js else 0.0        # 日本語の録画を読み始める位置
    if input_start_shift(jp_path, [f"0:a:{jp_a}"]):             # 時刻の基準が動く録画(TS など)は、途中から読むと位置が不規則にずれる。頭から読む
        sj = 0.0
    se = max(0.0, c0 + en_off)                                  # 英語版を読み始める位置(英語版の音声を使う区間のため)
    pre_j = ["-ss", f"{sj:.6f}"] if sj > 0 else []
    pan = channel_pan(jp, jp_a, proj.get("jp_channel", ""), layout)
    joins = measure_stretch_joins(segs, jp_path, jp_a, jp_off - sj, sr, layout, pre=pre_j, pan=pan)
    filt, _w = build_filter(segs, jp_off - sj, jp_a, sr, layout, fade, in_idx=0, lead=0.0, en_idx=1, en_off=c0 + en_off - se, joins=joins, pan=pan)
    fd, script = tempfile.mkstemp(prefix="syncdub_", suffix=".filter.txt")
    os.close(fd)
    try:
        Path(script).write_text(filt, encoding="utf-8")
        run(["ffmpeg", "-y", "-v", "error", "-vn", *pre_j, "-i", jp_path, "-vn", "-ss", f"{se:.6f}", "-i", en_path,
             "-filter_complex_script", script, "-map", "[aout]", "-c:a", "pcm_s16le", wav], timeout=120, stdin=subprocess.DEVNULL)
    finally:
        Path(script).unlink(missing_ok=True)


_ENC_OK = {}


def encoder_works(name):
    """ffmpeg にそのエンコーダがあり、実際に動くか(短い試験で確かめる。GPUがない等で動かないものを除く)。"""
    if name not in _ENC_OK:
        try:
            r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x240:r=30:d=0.3",
                                "-c:v", name, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                               capture_output=True, timeout=60, **NOWIN)
            _ENC_OK[name] = r.returncode == 0
        except Exception:  # noqa: BLE001
            _ENC_OK[name] = False
    return _ENC_OK[name]


ENC_LABEL = {"hevc_nvenc": "HEVC (NVIDIA)", "libx265": "HEVC (x265)", "libx264": "H.264 (x264)"}


def pick_video_encoder(prefer="auto", interlaced=False):
    """切り出しで使う映像エンコーダ。HEVC(NVIDIA → x265)を優先し、使えなければ H.264(x264)。
    prefer="h264" なら H.264 固定。インターレース映像は、縞を保てる x264 を使う。"""
    if prefer == "h264" or interlaced:
        return "libx264"
    for name in ("hevc_nvenc", "libx265"):
        if encoder_works(name):
            return name
    return "libx264"


def drop_cut_gaps(segs, fps, thr=0.5):
    """切り出しで、英語版にだけある長い隙間(日本語版でカットされた所)を取り除く。
    戻り値: (区間リスト, つなぐ範囲 [(開始, 終了), …])。範囲の端はフレームの境目に合わせる(映像と音のずれを防ぐ)。"""
    keep = [s for s in segs if not (s.silent and s.note.startswith("(自動)") and s.dur >= thr)]
    groups = []
    for s in keep:
        if groups and abs(groups[-1][-1].en_end - s.en_start) < 1e-3:
            groups[-1].append(s)
        else:
            groups.append([s])
    if len(groups) <= 1:
        return keep, [(keep[0].en_start, keep[-1].en_end)] if keep else []
    snap = lambda t: round(t * fps) / fps  # noqa: E731
    pieces = []
    for g in groups:
        a, b = snap(g[0].en_start), snap(g[-1].en_end)
        f0, f1 = g[0], g[-1]
        if f0.jp_start is not None and f0.dur > 0:  # 先頭を動かした分、日本語側の位置も進める
            je = f0.jp_end if f0.jp_end is not None else f0.jp_start + f0.dur
            f0.jp_start += (a - f0.en_start) * ((je - f0.jp_start) / f0.dur)
        f0.en_start = a
        f1.en_end = b
        pieces.append((a, b))
    return [s for g in groups for s in g if s.dur > 1e-3], pieces


# ---------------------------------------------------------------- メイン


def audio_lag(path, win=6.0, rng=3.0, sr=8000):
    """書き出したファイルの日本語音声(1本目)と英語音声(2本目)を、BGM・効果音で突き合わせて、
    全体が一定量ずれていないか調べる。戻り値: ずれ(秒; 負=日本語が早い)、または None(ずれなし・判定不能)"""
    try:
        raws = []
        for i in (0, 1):
            r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", f"0:a:{i}", "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                               capture_output=True, check=True, **NOWIN).stdout
            raws.append(np.frombuffer(r, dtype=np.int16).astype(np.float32))
        j, e = raws
        n = min(len(j), len(e))
        W, R = int(win * sr), int(rng * sr)
        if n < W + 2 * R:
            # 短いCM(約12秒未満)は、全体を1回で突き合わせる(±2秒)。はっきりした山が1つだけあるときだけ採用する
            if n < 5 * sr:
                return None
            R = int(2.0 * sr)
            a, b = e[:n], j[:n]
            if a.std() < 30 or b.std() < 30:
                return None
            m = 1 << int(np.ceil(np.log2(2 * n)))
            full = np.fft.irfft(np.fft.rfft(b, m) * np.conj(np.fft.rfft(a, m)), m)
            c = np.concatenate([full[m - R:], full[:R + 1]]) / np.sqrt(float((a * a).sum()) * float((b * b).sum()) + 1e-9)
            i = int(np.argmax(c))
            lag = (i - R) / sr
            far = np.abs(np.arange(len(c)) - i) > int(0.1 * sr)
            if c[i] < 0.45 or abs(lag) < 0.06 or c[R] > 0.5 * c[i] or c[far].max() > 0.8 * c[i]:
                return None
            return float(lag)
        lags, ok0 = [], 0
        for st in range(R, n - W - R + 1, W):
            a = e[st:st + W]
            b = j[st - R:st + W + R]
            if a.std() < 30 or b.std() < 30:
                continue
            m = 1 << int(np.ceil(np.log2(len(a) + len(b))))
            c = np.fft.irfft(np.fft.rfft(b, m) * np.conj(np.fft.rfft(a, m)), m)[:len(b) - len(a) + 1]
            e2 = np.concatenate([[0.0], np.cumsum(b.astype(np.float64) ** 2)])      # 足し上げの差(たたみ込みより、ずっと速い。check_tracks と同じ)
            nrm = np.sqrt(np.maximum(e2[len(a):] - e2[:-len(a)], 0.0)[:len(c)] * float((a.astype(np.float64) ** 2).sum()) + 1e-9)
            c = c / nrm
            i = int(np.argmax(c))
            if c[i] >= 0.2 and c[R] < 0.5 * c[i]:
                lags.append((i - R) / sr)
            elif c[R] >= 0.2:
                ok0 += 1
        if len(lags) < 3:
            return None
        med = float(np.median(lags))
        near = [x for x in lags if abs(x - med) < 0.03]
        # 少なくとも3か所が同じずれを指し、かつ「ずれなしで合っている所」より多いときだけ採用する
        if abs(med) < 0.06 or len(near) < 3 or len(near) < 2 * ok0 or len(near) < 0.5 * len(lags):
            return None
        return float(np.mean(near))
    except Exception:
        return None


def main(argv=None):
    tmp = []  # 作業用の一時ファイルは、成功・失敗にかかわらず最後に必ず消す
    try:
        _main(argv, tmp)
    finally:
        for f in tmp:
            Path(f).unlink(missing_ok=True)


def _main(argv, tmp):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project")
    ap.add_argument("--dry-run", action="store_true", help="ffmpegを実行せずコマンドを表示")
    ap.add_argument("--probe", action="store_true", help="入力の開始時刻などを表示して終了")
    ap.add_argument("--audio-only", metavar="FILE", help="音声のみ(wav/flac等)で出力して終了")
    a = ap.parse_args(argv)

    pp = Path(a.project)
    proj = json.loads(pp.read_text(encoding="utf-8"))
    base = pp.parent
    res = lambda p: str((base / p).resolve()) if p else None

    en_path, jp_path = res(proj["en_video"]), res(proj["jp_media"])
    en, jp = probe(en_path), probe(jp_path)
    en_dur = fmt_duration(en)

    if a.probe:
        for name, info, p in (("EN", en, en_path), ("JP", jp, jp_path)):
            print(f"[{name}] {p}\n  開始時刻 {fmt_start(info):.6f}s  長さ {fmt_duration(info):.3f}s  fps {video_fps(info)}")
            for i, s in enumerate(audio_streams(info)):
                print(f"  audio#{i}: {s.get('codec_name')} {s.get('channels')}ch {s.get('sample_rate')}Hz start={s.get('start_time')}")
        return

    en_fps = proj.get("en_fps") or video_fps(en)
    jp_fps = proj.get("jp_fps") or video_fps(jp)
    segs = load_segments(proj, en_dur, en_fps, jp_fps)

    sr = int(proj.get("sample_rate", 48000))
    layout = proj.get("channel_layout", "stereo")
    fade = float(proj.get("fade_ms", 3)) / 1000
    jp_a = int(proj.get("jp_audio_stream", 0))
    pan = channel_pan(jp, jp_a, proj.get("jp_channel", ""), layout)
    single = bool(a.audio_only)
    # 映像の頭を 0秒とした時刻 → ffmpeg の中の時刻、への足し算の量。
    # 日本語の録画は音声だけを使う。英語版は、映像と(残すなら)音声を使う。TS などでは、使うストリームしだいで時刻の基準が動くので、その分を引く
    en_uses_audio = bool(audio_streams(en)) and (single or proj.get("keep_en_audio", True) or any(x.english for x in segs))
    en_maps = (["0:a:0"] if single else ["0:v:0"] + (["0:a:0"] if en_uses_audio else []))
    jp_off = video_start_offset(jp) - input_start_shift(jp_path, [f"0:a:{jp_a}"])
    en_off = video_start_offset(en) - (input_start_shift(en_path, en_maps) if (not single or en_uses_audio) else 0.0)
    clip = None if single else proj.get("clip")
    if clip:
        # 切り出し: 英語版の c0〜c1 だけを書き出す。英語版の入力は c0 から読むので、音声の時刻も c0=0 に詰める
        c0 = max(0.0, float(clip["start"]))
        c1 = min(en_dur, float(clip["end"])) if en_dur else float(clip["end"])
        fps_c = en_fps or 30000 / 1001
        c0 = round(c0 * fps_c) / fps_c  # 先頭はフレームの境目に合わせる
        segs = clip_segments(segs, c0, c1)
        if not segs or c1 - c0 <= 0.05:
            raise ValueError("切り出す範囲が空です")
        segs, pieces = drop_cut_gaps(segs, fps_c)
        joins = measure_stretch_joins(segs, jp_path, jp_a, jp_off, sr, layout, tmp, pan=pan)
        filt, warns = build_filter(segs, jp_off, jp_a, sr, layout, fade, in_idx=1, lead=0.0, en_idx=0, en_off=0.0, joins=joins, pan=pan)
        vchain = None
        if len(pieces) > 1:
            # 日本語版でカットされた(英語版にだけある)部分は、映像も音も飛ばしてつなぐ
            n_ = len(pieces)
            vl = ["[0:v]split=%d%s" % (n_, "".join(f"[vs{i}]" for i in range(n_)))]
            for i, (a_, b_) in enumerate(pieces):
                vl.append(f"[vs{i}]trim=start={a_:.6f}:end={b_:.6f},setpts=PTS-STARTPTS[vt{i}]")
            vl.append("".join(f"[vt{i}]" for i in range(n_)) + f"concat=n={n_}:v=1:a=0[vout]")
            ef, _w = build_filter([Seg(a_, b_, english=True) for a_, b_ in pieces], jp_off, jp_a, sr, layout, fade,
                                  in_idx=1, lead=0.0, en_idx=0, en_off=0.0)
            ef = re.sub(r"\[(se\d+|sj\d+|o\d+|olead|aout)\]", lambda m_: "[x" + m_.group(1) + "]", ef)
            vchain = ";\n".join(vl) + ";\n" + ef
            filt = filt + ";\n" + vchain
            print(f"カット部分を飛ばして {n_} か所をつなぎます: " + ", ".join(f"{a_:.2f}-{b_:.2f}" for a_, b_ in pieces))
    else:
        joins = measure_stretch_joins(segs, jp_path, jp_a, jp_off, sr, layout, tmp, pan=pan)
        filt, warns = build_filter(segs, jp_off, jp_a, sr, layout, fade,
                                   in_idx=0 if single else 1, lead=0.0 if single else en_off,
                                   en_idx=1 if single else 0, en_off=en_off, joins=joins, pan=pan)

    print(f"EN映像先頭 {en_off:+.3f}s / JP映像先頭 {jp_off:+.3f}s (ffmpeg の中の時刻で) / EN長さ {en_dur:.3f}s / 区間 {len(segs)}")
    sh_j = input_start_shift(jp_path, [f"0:a:{jp_a}"])
    if sh_j:
        print(f"日本語の録画は、音声が映像より {sh_j:.3f}秒 遅れて始まります(TS など)。その分を合わせて切り出します")
    for i, s in enumerate(segs):
        if s.english:
            desc = "英語版の音声のまま"
        elif s.silent:
            desc = "無音"
        else:
            je = f"{s.jp_end:.3f}" if s.jp_end is not None else "-"
            desc = f"JP {s.jp_start:.3f}-{je} fit={s.fit}"
        print(f"  [{i:2d}] EN {s.en_start:9.3f}-{s.en_end:9.3f}  {desc}  {s.note}")
    for w in warns:
        print("警告:", w, file=sys.stderr)

    fd, script = tempfile.mkstemp(prefix="syncdub_", suffix=".filter.txt")
    os.close(fd)
    script = Path(script)
    tmp.append(script)
    script.write_text(filt, encoding="utf-8")

    if a.audio_only:
        cmd = ["ffmpeg", "-y", "-i", jp_path, "-i", en_path, "-filter_complex_script", str(script),
               "-map", "[aout]", a.audio_only]
    else:
        out = res(proj["output"])
        codec = proj.get("audio_codec", "aac")
        bitrate = proj.get("audio_bitrate", "256k")
        keep_en = proj.get("keep_en_audio", True)
        pre = ["-ss", f"{c0 + en_off:.6f}", "-t", f"{c1 - c0:.6f}"] if clip else []
        cmd = ["ffmpeg", "-y"] + pre + ["-i", en_path, "-i", jp_path, "-filter_complex_script", str(script),
                                         "-map", "[vout]" if (clip and vchain) else "0:v:0", "-map", "[aout]"]
        if keep_en:
            cmd += ["-map", "[xaout]" if (clip and vchain) else "0:a:0"]
        if clip:  # 映像を再エンコード (キーフレームに関係なく、フレーム単位で切り出せる)
            fo = next((st.get("field_order") for st in en["streams"] if st["codec_type"] == "video"), None)
            interlaced = fo in ("tt", "bb", "tb", "bt")
            enc = pick_video_encoder(str(clip.get("codec", "auto")), interlaced)
            crf = int(clip.get("crf", 18))
            if enc == "hevc_nvenc":
                cmd += ["-c:v", enc, "-preset", "p5", "-rc", "vbr", "-cq", str(crf), "-b:v", "0", "-forced-idr", "1", "-bf", "0"]
            elif enc == "libx265":
                cmd += ["-c:v", enc, "-preset", str(clip.get("preset", "medium")), "-crf", str(crf),
                        "-x265-params", "log-level=error:bframes=0:open-gop=0"]
            else:
                cmd += ["-c:v", "libx264", "-preset", str(clip.get("preset", "medium")), "-crf", str(crf), "-bf", "0"]
                if interlaced:  # インターレース映像は、そのまま(縞を保って)エンコードする
                    cmd += ["-flags", "+ilme+ildct", "-top", "1" if fo in ("tt", "tb") else "0"]
            # 約2秒ごとに必ずキーフレームを入れ、Bフレームなし・閉じたGOPにする (プレーヤーでシークしたとき、映像が乱れにくい単純な構造)
            cmd += ["-pix_fmt", "yuv420p", "-force_key_frames", "expr:gte(t,n_forced*2)", "-avoid_negative_ts", "make_zero"]
            print(f"映像エンコーダ: {enc}")
        else:
            cmd += ["-c:v", "copy"]
        cmd += ["-c:a:0", codec]
        if codec in ("aac", "ac3", "eac3", "libopus"):
            cmd += ["-b:a:0", bitrate]
        if keep_en:
            # 切り出しでは、英語版の音声も(シークの位置ずれを避けるため)エンコードし直す。通常は無加工コピー
            cmd += ["-c:a:1", codec] if clip else ["-c:a:1", "copy"]
            if clip and codec in ("aac", "ac3", "eac3", "libopus"):
                cmd += ["-b:a:1", bitrate]
        cmd += ["-metadata:s:a:0", "language=jpn", "-metadata:s:a:0", "title=Japanese dub (synced)",
                "-disposition:a:0", "default"]
        if keep_en:
            cmd += ["-metadata:s:a:1", "language=eng", "-disposition:a:1", "0"]
        if a.dry_run:
            print("\n$", " ".join(cmd + [out]))
            return
        # いったん別の名前で書き出し、最後まで出来てから、本来の名前に置きかえる。
        # 途中で失敗・中止しても、前に作った同じ名前の動画は壊れず、書きかけのファイルも残らない
        part = Path(out).with_name(f"syncdub_作成中_{os.getpid():x}{threading.get_ident() & 0xffff:04x}{Path(out).suffix}")
        try:
            run(cmd + [str(part)], stdin=subprocess.DEVNULL)
            replace_retry(part, out)
        except BaseException:
            rm_retry(part)
            raise
        print("完了:", out)
        return

    if a.dry_run:
        print("\n$", " ".join(cmd))
        return
    run(cmd)
    print("完了:", a.audio_only)


import numpy as np


APP_VERSION = "2026.11.21.45"
BETA_REVIEW = True   # ベータ版かどうか。True: 更新先が beta/version.json、表示に「ベータ」、「録画から探す」の確認ウインドウ。正式版では False
BETA_BUILD = 64       # ベータ版の通し番号(直すたびに上げる)。ベータ版は beta/version.json を見て、自分で更新する
BETA_FILE = "beta/syncdub_beta.pyw"
REPO = "tatata17/syncdub"
APP_FILE = "syncdub.pyw"
KEEP_BACKUPS = 5
TEST_BASE = os.environ.get("SYNCDUB_TEST_BASE")  # 試験用: ローカルサーバのURL
SR = 8000          # 波形・解析用のサンプルレート
PYR = 64           # 波形ピラミッドの縮約率
NOWIN = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
# ファイルを選ぶ画面で見せる種類(指定しないと、環境によっては .m2ts などが一覧に出ないことがある)
MEDIA_TYPES = [("動画・音声", "*.m2ts *.ts *.mts *.m2t *.mp4 *.mkv *.mov *.avi *.wmv *.mpg *.mpeg *.m4v *.flv *.webm *.vob "
                              "*.wav *.mp3 *.aac *.m4a *.ac3 *.flac *.mka *.ogg *.opus *.wma"), ("すべてのファイル", "*.*")]
# 区間ごとの色(薄い色=帯、濃い色=文字や境界線)。英語側・日本語側で同じ区間は同じ色になる
PASTEL = ["#ffd9d9", "#d9e8ff", "#dcf3d2", "#fff1c9", "#e8dcff", "#ffdcee", "#d3f2f1", "#ece9cf"]
DARK = ["#c0392b", "#2f6fd0", "#2e8b3d", "#b8860b", "#7b4fd0", "#c2307a", "#1f8f8c", "#7a7a2a"]
FIT_JA = {"stretch": "伸縮して合わせる", "pad": "足りない分は無音で埋める", "trim": "余った分は切り捨てる"}
JA_FIT = {v: k for k, v in FIT_JA.items()}


def seg_letter(i):
    """0→A, 1→B, … 25→Z, 26→AA"""
    i, out = i + 1, ""
    while i:
        i, r = divmod(i - 1, 26)
        out = chr(65 + r) + out
    return out


# ------------------------------------------------------------------ GitHub自己更新
# 公開リポジトリ main の version.json {"version": "...", "file": "syncdub.pyw", "notes": ""} を見に行く。
# 配信キャッシュで版が食い違わないよう、最新コミットIDを調べてコミット固定URLから取得する。


def _http(url, accept=None, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "syncdub-updater", **({"Accept": accept} if accept else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


def _http_bytes(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "syncdub-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def vkey(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def fetch_update_info(beta=None):
    """戻り値: (info, ref)。ref はコミットID(取れなければ 'main')。ベータ版は beta/version.json を見る。
    beta: どちらの版の記録を見るか(省くと、いま動いている版と同じほう。版の切り替えのときだけ指定する)。"""
    vj = "beta/version.json" if (BETA_REVIEW if beta is None else beta) else "version.json"
    if TEST_BASE:
        return json.loads(_http(f"{TEST_BASE}/{vj}")), ""
    ref = "main"
    try:
        sha = _http(f"https://api.github.com/repos/{REPO}/commits/main",
                    accept="application/vnd.github.sha").strip()
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            ref = sha
    except Exception:  # noqa: BLE001  (API制限などは main にフォールバック)
        pass
    return json.loads(_http(f"https://raw.githubusercontent.com/{REPO}/{ref}/{vj}")), ref


def update_is_newer(info):
    """version.json の版が、いま動いている版より新しいか。ベータ版は (版番号, ベータの通し番号) で比べる。"""
    if BETA_REVIEW:
        return (vkey(info["version"]), int(info.get("beta", 0))) > (vkey(APP_VERSION), BETA_BUILD)
    return vkey(info["version"]) > vkey(APP_VERSION)


def ver_label(info=None):
    if info is None:
        return f"v{APP_VERSION}" + (f" ベータ{BETA_BUILD}" if BETA_REVIEW else "")
    return f"v{info['version']}" + (f" ベータ{info.get('beta', 0)}" if BETA_REVIEW else "")


# ---------- 想定外のエラーの記録と、診断情報 ----------
ERROR_LOG = "syncdub_error.log"
ERROR_LOG_MAX = 300_000      # これを超えたら、古い方を捨てて後ろ半分だけ残す


def write_text_safely(path, text):
    """ファイルを書きかえる。いったん別の名前で書いてから置きかえるので、途中で止まっても、元のファイルは壊れない。"""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def disk_shortage(out, en_path, dur):
    """合成の出来上がり(英語版の映像と音声のコピー + 日本語の音声 256kbps)が、保存先の空きに入らないとき (空き, 必要) を返す(バイト)。足りる・調べられないときは None。"""
    try:
        need = os.path.getsize(en_path) + int(dur * 32000 * 1.05)
        free = shutil.disk_usage(Path(out).resolve().parent).free
    except (OSError, ValueError):
        return None
    return (free, need) if free < need else None


def unique_outs(files, outd, tail="_jpdub.mkv"):
    """日本語のファイルごとの出力の名前。別のフォルダにある同じ名前のファイルどうしが、同じ名前にならないように (2)、(3) を付ける。"""
    used, outs = set(), []
    for p in files:
        stem, n = Path(p).stem, 1
        name = stem + tail
        while name.lower() in used:
            n += 1
            name = f"{stem} ({n}){tail}"
        used.add(name.lower())
        outs.append(Path(outd) / name)
    return outs


def error_log_path():
    return Path(__file__).resolve().parent / ERROR_LOG


def log_exception(where, exc_type, exc, tb):
    """つかまえられなかった例外を、本体と同じフォルダのログに書き足す。書けなくても、ここでは何も起こさない。"""
    import traceback
    try:
        text = (f"\n==== {datetime.now():%Y-%m-%d %H:%M:%S}  {ver_label()}  ({where}) ====\n"
                + "".join(traceback.format_exception(exc_type, exc, tb)))
        f = error_log_path()
        old = f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
        if len(old) > ERROR_LOG_MAX:
            old = "(古い記録は省きました)\n" + old[-ERROR_LOG_MAX // 2:]
        f.write_text(old + text, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    try:
        sys.__stderr__.write(text)
    except Exception:  # noqa: BLE001  .pyw には出力先がない
        pass


def install_exception_log():
    """画面の処理・作業スレッドのどちらで起きた例外も、ログに残るようにする。"""
    sys.excepthook = lambda t, e, tb: log_exception("本体", t, e, tb)
    threading.excepthook = lambda a: None if issubclass(a.exc_type, Cancelled) else log_exception(f"作業スレッド {a.thread.name if a.thread else ''}", a.exc_type, a.exc_value, a.exc_traceback)


REPORT_FORM = "https://docs.google.com/forms/d/e/1FAIpQLSeDEg1vt7aIWJxcsnap5GY1SO2O8uXHnblUWv2THUctDcV7Vg/viewform"      # 不具合・要望の報告フォーム(Google フォーム。アカウント不要、作者だけが読める)


def report_env():
    """報告に書く、版とパソコンの環境(1行)。"""
    import platform
    env = f"{platform.system()} {platform.release()} / Python {sys.version.split()[0]}"
    try:
        r = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10, **NOWIN)
        env += " / " + " ".join(((r.stdout or "").splitlines() or [""])[0].split()[:3])
    except Exception:  # noqa: BLE001
        env += " / ffmpeg: 動かせません"
    return env


def report_url():
    """GitHub の不具合の報告のページ(入力フォーム)の場所。版とパソコンの環境は、あらかじめ入れておく。"""
    import urllib.parse
    q = urllib.parse.urlencode({"template": "bug_report.yml", "version": ver_label(), "env": report_env()})
    return f"https://github.com/{REPO}/issues/new?{q}"


def diagnostic_text(extra=()):
    """不具合の報告に付ける診断情報(版・環境・設定・直近の警告・エラーの記録)を、1つの文面にする。"""
    import platform
    out = [f"syncdub 診断情報  {datetime.now():%Y-%m-%d %H:%M:%S}",
           f"版: {ver_label()}  (ファイル: {Path(__file__).name})",
           f"Python: {sys.version.split()[0]}  /  {platform.platform()}"]
    for tool in ("ffmpeg", "ffprobe"):
        try:
            r = subprocess.run([tool, "-version"], capture_output=True, text=True, timeout=15, **NOWIN)
            out.append(f"{tool}: " + ((r.stdout or r.stderr).splitlines() or ["(版が分かりません)"])[0])
        except Exception as e:  # noqa: BLE001
            out.append(f"{tool}: 動かせません ({type(e).__name__}: {e})")
    out.append("\n---- 設定 (syncdub_settings.json) ----")
    try:
        out.append((Path(__file__).resolve().parent / "syncdub_settings.json").read_text(encoding="utf-8"))
    except OSError:
        out.append("(設定ファイルはありません)")
    for title, body in extra:
        out.append(f"\n---- {title} ----")
        out.append(body or "(なし)")
    out.append(f"\n---- エラーの記録 ({ERROR_LOG}) の終わりの方 ----")
    try:
        out.append(error_log_path().read_text(encoding="utf-8", errors="replace")[-20000:])
    except OSError:
        out.append("(エラーの記録はありません)")
    return "\n".join(out) + "\n"


def check_project(d):
    """設定ファイル(プロジェクト)の中身を確かめる。問題があれば、その説明を返す。なければ None。"""
    if not isinstance(d, dict):
        return "中身の形が違います"
    for k in ("en_video", "jp_media"):
        if not isinstance(d.get(k), str) or not d[k]:
            return f"「{k}」(素材のファイル名)がありません"
    items = d.get("items", [])
    if not isinstance(items, list):
        return "「items」(指定の一覧)の形が違います"
    need = {"pt": ("en", "jp"), "cm": ("jp0", "jp1"), "cut": ("en0", "en1"), "dim": ("en0", "en1", "jp0", "jp1")}
    for n, it in enumerate(items, 1):
        if not isinstance(it, dict) or it.get("k") not in need:
            return f"指定の一覧の {n} 番目が、知らない種類です"
        for k in need[it["k"]]:
            v = it.get(k)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) > 1e7:
                return f"指定の一覧の {n} 番目の時刻「{k}」が、数字ではありません"
    return None


def download_update_source(info, ref, beta=None):
    beta = BETA_REVIEW if beta is None else beta
    base = TEST_BASE or f"https://raw.githubusercontent.com/{REPO}/{ref}"
    raw = _http_bytes(f"{base}/{info.get('file', BETA_FILE if beta else APP_FILE)}")
    # 配布ファイルが途中で壊れたり、別の版と入れ違ったりしていないかを確かめる。確かめるための値がなければ、更新しない
    if not info.get("sha256"):
        raise ValueError("配布元の記録に、ファイルを確かめるための値(SHA-256)がありません。安全のため、更新をやめました。\n"
                         "しばらく待っても同じときは、配布ページから新しいファイルを入れ直してください")
    # 改行を LF にそろえてから比べる(tools/release.py と同じ計算。改行コードの違いだけで更新が止まらないように)
    got = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
    if got != str(info["sha256"]).lower():
        raise ValueError("ダウンロードしたファイルが、配布元の記録(SHA-256)と一致しません。\n"
                         "公開直後なら、数分待つと直ります。しばらく待っても同じときは、待っても直りません。"
                         "配布ページから新しいファイルを入れ直してください")
    code = raw.decode("utf-8").replace("\r\n", "\n")   # 保存のときに改行が二重にならないように、LF にそろえておく
    m = re.search(r'^APP_VERSION = "([^"]+)"', code, re.M)
    mr = re.search(r"^BETA_REVIEW = (True|False)", code, re.M)
    if not mr or (mr.group(1) == "True") != beta:      # 正式版のつもりでベータ版が(またはその逆が)入らないように
        raise ValueError("ダウンロードしたファイルが、選んだ版(正式版 / ベータ版)のものではありません。少し待って再試行してください")
    if beta:
        mb = re.search(r"^BETA_BUILD = (\d+)", code, re.M)
        if not mb or int(mb.group(1)) != int(info.get("beta", 0)):
            raise ValueError(f"ベータの番号が一致しません (version.json {info.get('beta')} / 本体 {mb.group(1) if mb else '?'})。"
                             "公開直後の可能性があります。少し待って再試行してください")
    if not m or m.group(1) != info["version"]:
        raise ValueError(f"版番号が一致しません (version.json {info['version']} / 本体 {m.group(1) if m else '?'})。"
                         "公開直後の可能性があります。少し待って再試行してください")
    compile(code, APP_FILE, "exec")  # 壊れたファイルで上書きしないための構文チェック
    return code


def _backup_dir(me):   # ベータ版のバックアップは、正式版のものと混ざらないように別のフォルダに置く
    return me.parent / ("syncdub_beta_backups" if BETA_REVIEW else "syncdub_backups")


def install_update(code, me):
    bdir = _backup_dir(me)
    bdir.mkdir(exist_ok=True)
    tag = f"{APP_VERSION}.b{BETA_BUILD}" if BETA_REVIEW else APP_VERSION
    (bdir / f"syncdub_{tag}.pyw").write_text(me.read_text(encoding="utf-8"), encoding="utf-8")
    for old in sorted(bdir.glob("syncdub_*.pyw"), key=lambda f: vkey(f.stem))[:-KEEP_BACKUPS]:
        old.unlink()
    tmp = me.with_suffix(me.suffix + ".new")
    tmp.write_text(code, encoding="utf-8")
    os.replace(tmp, me)


def latest_backup(me):
    files = sorted(_backup_dir(me).glob("syncdub_*.pyw"), key=lambda f: vkey(f.stem))
    return files[-1] if files else None


# ------------------------------------------------------------------ 時刻の書式


def tc(t):
    sign = "-" if t < 0 else ""
    t = round(abs(t), 3)          # 先に丸める(59.9996秒が「00:00:60.000」にならないように)
    return f"{sign}{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def parse_tc(text, fps):
    text = text.strip()
    neg = text.startswith("-")
    v = parse_time(text.lstrip("-"), fps)
    return -v if neg else v


# ------------------------------------------------------------------ メディア
LR_DIFF_CORR = 0.2    # 0.5秒ごとに左右の波形を比べて、似かた(相関)がこれ未満なら「左右で別の音」と数える
LR_DIFF_FRAC = 0.35   # 「左右で別の音」が、音のある時間のこの割合以上なら、二か国語音声かもしれないと知らせる
#   目安: 左右に別々の声を入れた音(合成して作った二か国語)は 0.9 前後、左右に広がった音楽つきのステレオでも 0.15 ほど


def lr_difference(path, astream, dur, n=6, win=20.0, sr=8000):
    """左右の音が、どのくらい別物か。戻り値: 「左右で別の音」だった時間の割合(0〜1)。2チャンネルでない・音が少ないときは None。
    二か国語音声(左=日本語・右=英語)に気づくためのもの。知らせるだけで、合わせ方や出力は変えない。
    全体から n か所を win 秒ずつ読む(全部は読まない。長い録画でも数秒で済む)。"""
    vals = []
    for k in range(n):
        t = max(0.0, dur * (k + 0.5) / n - win / 2)
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-t", f"{win}", "-i", path, "-map", f"0:a:{astream}", "-vn",
                              "-ac", "2", "-ar", str(sr), "-f", "s16le", "-"], capture_output=True, **NOWIN).stdout
        x = np.frombuffer(raw[: len(raw) // 4 * 4], dtype=np.int16).astype(np.float32).reshape(-1, 2)
        m = sr // 2
        for i in range(0, len(x) - m, m):
            a, b = x[i:i + m, 0], x[i:i + m, 1]
            a, b = a - a.mean(), b - b.mean()
            ea, eb = float((a * a).mean()), float((b * b).mean())
            if max(ea, eb) < 200.0 ** 2:        # ほぼ無音の所は数えない
                continue
            vals.append(abs(float((a * b).mean())) / (float(np.sqrt(ea * eb)) + 1e-9))
    if len(vals) < 20:
        return None
    return float(np.mean(np.array(vals) < LR_DIFF_CORR))


def lr_note(media):
    """日本語の録画が二か国語音声かもしれないときの、知らせる文。そうでなければ ""。調べられないときも ""(知らせない)。"""
    if media.ch:            # もう片方だけにしてある
        return ""
    try:
        st = audio_streams(media.info)[media.astream]
        if int(st.get("channels") or 0) != 2:
            return ""
        d = lr_difference(media.path, media.astream, max(float(media.end), 1.0))
    except Exception:  # noqa: BLE001
        return ""
    if d is None or d < LR_DIFF_FRAC:
        return ""
    return ("⚠ 日本語の録画は、左右で音が大きく違います。二か国語音声(左=日本語・右=英語 など)かもしれません。"
            "そのまま合成すると、出来上がりに両方の声が入ります。左右を聞いて確かめて、そうなら「かんたん」タブの「詳細設定」の"
            "「日本語の録画の左右の音」で、日本語のほうだけを選んでください(自動では切り替えません)。")


def flag_level(flag):
    """「要確認」の理由から、合い具合の段階を決める。0=高い(理由なし) / 1=位置などが不確か / 2=一致度が低い・映像と合わない。"""
    if not flag:
        return 0
    return 2 if any(w in flag for w in ("一致度が低め", "映像が合いません", "おおまかに合わせただけ", "違う結果")) else 1


LEVEL_NAME = ("高い", "不確か", "低い")
LEVEL_COLOR = ("#2e9e57", "#e3a400", "#d8434a")


class Media:
    def __init__(self, path, astream=0, parts=None, ch=""):
        """ch: "left" / "right" なら、左右の片方だけを使う(二か国語音声の録画。JP_CH)。
        parts: [(開始, 終了), …] を渡すと、その区間の音声だけを読み込む(slice で使えるのはその区間の中だけ)。"""
        self.path = path
        self.info = probe(path)
        self.cstart = fmt_start(self.info)
        self.voff = video_start_offset(self.info)
        self.fps = video_fps(self.info) or 29.97
        auds = audio_streams(self.info)
        if not auds:
            raise RuntimeError("音声ストリームがありません")
        self.astream = min(astream, len(auds) - 1)
        self.pan = channel_pan(self.info, self.astream, ch)                  # 再生用(左右とも同じ音にする)
        self.ch = ch if self.pan else ""
        af = ["-af", channel_pan(self.info, self.astream, ch, "mono")] if self.pan else []
        st = auds[self.astream].get("start_time")
        ast = float(st) if st not in (None, "N/A") else self.cstart
        self.a_origin = (ast - self.cstart) - self.voff  # 音声先頭の時刻(映像先頭=0基準)
        self.chunks = None
        if parts is not None:
            self.chunks = []
            for t0, t1 in parts:
                ta = max(t0 - 0.1, self.a_origin)
                tb = t1 + 0.1
                if tb <= ta:
                    continue
                # 2つ目の出力(映像と音声を、中身はそのままで捨てる)は、時刻の基準を動かさないためのもの。
                # TS などで音声だけを使うと、ffmpeg が 0秒の位置を動かし(input_start_shift)、-ss で読み始める位置も不規則にずれる。
                # ほかのストリームも「使っている」ことにしておくと、コンテナの開始時刻が基準のままになる(読むだけなので、時間はかからない)
                r = subprocess.run(
                    ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{ta + self.voff:.4f}", "-t", f"{tb - ta:.4f}", "-i", path,
                     "-map", f"0:a:{self.astream}", "-vn", *af, "-ac", "1", "-ar", str(SR), "-f", "s16le", "pipe:1", *keep_streams(path)],
                    capture_output=True, check=True, **NOWIN).stdout
                self.chunks.append((int(round((ta - self.a_origin) * SR)), np.frombuffer(r, dtype=np.int16).astype(np.float32) / 32768))
            self.x = np.zeros(0, np.float32)
            self.mn = self.mx = np.zeros(0, np.float32)
            self.scale = 1.0
            self.end = fmt_duration(self.info) - self.voff
            return
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-map", f"0:a:{self.astream}", "-vn", *af,
             "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
            capture_output=True, check=True, **NOWIN).stdout
        self.x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
        n = len(self.x) // PYR
        blk = self.x[: n * PYR].reshape(n, PYR)
        self.mn, self.mx = blk.min(axis=1), blk.max(axis=1)
        self.scale = float(np.percentile(np.abs(self.x[::7]), 99.8)) + 1e-6
        self.end = max(self.a_origin + len(self.x) / SR, fmt_duration(self.info) - self.voff)

    # --- 波形 ---
    def slice(self, t0, t1):
        i0 = int(round((t0 - self.a_origin) * SR))
        n = int(round((t1 - t0) * SR))
        out = np.zeros(max(n, 0), np.float32)
        if self.chunks is not None:   # 区間だけ読み込んだ場合
            for cs, cx in self.chunks:
                a, b = max(i0, cs), min(i0 + n, cs + len(cx))
                if b > a:
                    out[a - i0: b - i0] = cx[a - cs: b - cs]
            return out
        a, b = max(i0, 0), min(i0 + n, len(self.x))
        if b > a:
            out[a - i0: b - i0] = self.x[a:b]
        return out

    def envelope(self, t0, t1, W):
        """表示範囲(t0,t1)をW画素に畳んだ (列番号, 最小, 最大) または折れ線 (xs, ys)。"""
        i0 = (t0 - self.a_origin) * SR
        span = (t1 - t0) * SR
        if span / W < 1.5:  # 十分拡大 → 生サンプルの折れ線
            a, b = max(int(i0), 0), min(int(i0 + span) + 1, len(self.x))
            if b - a < 2:
                return None
            idx = np.arange(a, b)
            xs = (idx - i0) / span * W
            return ("line", xs, self.x[a:b])
        edges = (i0 + np.arange(W + 1) * span / W).astype(np.int64)
        if span / W >= 2 * PYR:
            src_mn, src_mx, edges = self.mn, self.mx, edges // PYR
        else:
            src_mn, src_mx = self.x, self.x
        L = len(src_mn)
        e0, e1 = edges[:-1], edges[1:]
        valid = (e0 >= 0) & (e1 < L) & (e1 > e0)
        cols = np.where(valid)[0]
        if len(cols) == 0:
            return None
        pairs = np.stack([e0[cols], e1[cols]], 1).ravel()
        mn = np.minimum.reduceat(src_mn, pairs)[::2]
        mx = np.maximum.reduceat(src_mx, pairs)[::2]
        return ("env", cols, mn, mx)

    # --- フレーム ---
    def frame_png(self, t, width=192):
        ts = max(0.0, t + self.voff)
        r = subprocess.run(video_read_cmd(self.path, ts, None, f"scale={width}:-2", ["-f", "image2pipe", "-vcodec", "png", "-"], one=True),
                           capture_output=True, **NOWIN)
        return r.stdout


class LightMedia:
    """探索専用の軽い読み込み。音声だけを4kHzで読み込む(波形表示用の処理をしない)。"""
    sr = 4000

    def __init__(self, path, astream=0):
        info = probe(path)
        cstart, voff = fmt_start(info), video_start_offset(info)
        auds = audio_streams(info)
        if not auds:
            raise RuntimeError("音声ストリームがありません")
        astream = min(astream, len(auds) - 1)
        st = auds[astream].get("start_time")
        ast = float(st) if st not in (None, "N/A") else cstart
        self.a_origin = (ast - cstart) - voff
        self.path, self.voff = path, voff
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-map", f"0:a:{astream}", "-vn",
             "-ac", "1", "-ar", str(self.sr), "-f", "s16le", "-"],
            capture_output=True, check=True, **NOWIN).stdout
        self.x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768


def xcorr_find(ref, ref_t, tgt, tgt_t, win=8.0, search=60.0, rate=1.0):
    """ref の [ref_t, ref_t+win] に最も似た音を tgt の tgt_t±search から探す。
    rate: 速さの違う版(PAL版)どうしのとき、「tgt の時間 ÷ ref の時間」。tgt の音を、ref と同じ速さに読みかえてから比べる
          (回転数を変えるのと同じ読みかえなので、音の高さも一緒にそろう。PAL版がふつうの早回しで作られている場合に合う)。
    戻り値: (見つかった時刻(tgt の時刻), 正規化相関, 突出度z)"""
    a = ref.slice(ref_t, ref_t + win).astype(np.float64)
    if len(a) < SR or np.abs(a).max() < 1e-4:
        return None
    a = a - a.mean()
    s0 = tgt_t - search
    step = 1.0
    if abs(rate - 1.0) > 1e-6:
        raw = tgt.slice(s0, tgt_t + search + win * rate).astype(np.float64)
        if len(raw) < 2:
            return None
        step = float(rate)                      # 読みかえた音の1サンプル = tgt の step サンプル
        b = np.interp(np.arange(int((len(raw) - 1) / step)) * step, np.arange(len(raw)), raw)
    else:
        b = tgt.slice(s0, tgt_t + search + win).astype(np.float64)
    n = len(a)
    if len(b) <= n:
        return None
    N = 1 << int(np.ceil(np.log2(len(b) + n)))
    c = np.fft.irfft(np.fft.rfft(b, N) * np.conj(np.fft.rfft(a, N)), N)[: len(b) - n + 1]
    e = np.concatenate([[0], np.cumsum(b ** 2)])
    loc = np.sqrt(np.maximum(e[n:] - e[:-n], 0) + 1e-9) * np.sqrt((a ** 2).sum())
    nc = c / loc
    k = int(nc.argmax())
    z = (nc[k] - nc.mean()) / (nc.std() + 1e-9)
    return s0 + k * step / SR, float(nc[k]), float(z)


# ------------------------------------------------------------------ 自動検出

def _nc_local(a, b):
    """a(基準) と b(探索範囲) の正規化相関を全ラグで返す。長さ len(b)-len(a)+1。"""
    n, m = len(a), len(b)
    N = 1 << int(np.ceil(np.log2(m + n)))
    c = np.fft.irfft(np.fft.rfft(b, N) * np.conj(np.fft.rfft(a, N)), N)[: m - n + 1]
    e = np.concatenate([[0], np.cumsum(b.astype(np.float64) ** 2)])
    loc = np.sqrt(np.maximum(e[n:] - e[:-n], 0) + 1e-9) * np.sqrt((a.astype(np.float64) ** 2).sum() + 1e-12)
    return c / loc


def _phat_local(a, b, fs):
    """位相相関(白色化した相関)。吹き替えの声のように「共通しない音」が大きくても、BGM・効果音の一致を拾いやすい。
    長さ len(b)-len(a)+1 の配列を返す。"""
    n, m = len(a), len(b)
    N = 1 << int(np.ceil(np.log2(m + n)))
    G = np.fft.rfft(b - b.mean(), N) * np.conj(np.fft.rfft(a - a.mean(), N))
    G = G / (np.abs(G) + 1e-9)
    f = np.fft.rfftfreq(N, 1 / fs)
    G = G * ((f > 250) & (f < fs * 0.48))
    return np.fft.irfft(G, N)[: m - n + 1]


def vscroll(tree):
    """表(Treeview)の右に縦のスクロールバーを付ける。tree.pack(side="left") の直後に呼ぶ。"""
    sb = ttk.Scrollbar(tree.master, orient="vertical", command=tree.yview)
    sb.pack(side="left", fill="y")
    tree.configure(yscrollcommand=sb.set)


def enable_multiselect(tree, on_delete=None):
    """一覧の複数選択(RangeSelect)に、Ctrl+A(全部選ぶ)と Delete(外す)を足す。"""
    tree._range = RangeSelect(tree)

    def all_(e):
        tree.selection_set(list(tree.get_children()))
        return "break"
    tree.bind("<Control-a>", all_)
    tree.bind("<Control-A>", all_)
    if on_delete:
        tree.bind("<Delete>", lambda e: (on_delete(), "break")[1])


def _thumb(m, t, W=48, H=36):
    """時刻 t(映像の先頭=0)の画面を、小さな白黒画像にして返す。取れない・真っ暗なときは None。"""
    t = t * getattr(m, "tscale", 1.0)       # 速さを読みかえた写し(speed_view)のときは、元の録画の時刻に直す
    r = subprocess.run(video_read_cmd(m.path, max(0.0, t + m.voff), None, f"scale={W}:{H},format=gray", ["-f", "rawvideo", "-"], one=True),
                       capture_output=True, **NOWIN)
    if len(r.stdout) != W * H:
        return None
    a = np.frombuffer(r.stdout, np.uint8).astype(np.float32).reshape(H, W)
    sd = float(a.std())
    return None if sd < 4.0 else (a - a.mean()) / sd


def _has_video(m):
    return any(s["codec_type"] == "video" for s in m.info["streams"])


def _fmt_t(t):
    return f"{int(t // 60)}:{t % 60:04.1f}"


def _pair_sim(a, b):
    return float((a * b).mean())


def _pick_offset_by_video(en, jp, js, dur, offs, offs_z, own, e_dur):
    """日本語の js〜js+dur に合う英語版の位置(オフセット)を、音の候補どうしで画面の似かたから比べる。
    戻り値: (最も似ているオフセット, 一致度, 自分の一致度, [(オフセット, 一致度), …])。判定できなければ None。"""
    ts = [js + dur * f for f in (0.08, 0.22, 0.36, 0.5, 0.64, 0.78, 0.92)]
    jt = [(t, _thumb(jp, t)) for t in ts]
    jt = [(t, a) for t, a in jt if a is not None]
    if len(jt) < 3:
        return None
    cands = {round(own, 3): own}
    order = sorted(range(len(offs)), key=lambda i: -offs_z[i])
    for i in order[:8]:
        if offs_z[i] >= 6:
            cands.setdefault(round(offs[i], 3), offs[i])
    res = []
    for o in cands.values():
        sc = []
        for t, a in jt:
            et = t - o
            if et < 0 or et > e_dur - 0.05:
                continue
            b = _thumb(en, et)
            if b is not None:
                sc.append(_pair_sim(a, b))
        if len(sc) >= 3:
            res.append((o, float(np.mean(sc))))
    if not res:
        return None
    own_v = next((v for o, v in res if abs(o - own) < 1e-3), None)
    if own_v is None:
        return None
    best = max(res, key=lambda x: x[1])
    return best[0], best[1], own_v, res


VID_MIN = 0.62   # 映像の似かた(相関)がこれ未満なら「映像が合わない」とみなして書き出さない(BGMだけ同じ別CMは0.61以下、本物は0.67以上だった)
VID_OK = 0.70    # これ以上なら映像が合っているとみなし、音の「一部だけ一致」「別のCMとも似ている」の要確認は付けない


def vid_good(d):
    """映像まで合っているとみなせるか。0.70以上、または音がとても強ければ0.60以上(本物は0.67〜0.98、偽物は0.61が最高だった)。"""
    v = d.get("v")
    return v is not None and (v >= VID_OK or (v >= 0.60 and d.get("z", 0) >= 40))


DRIFT_K = 0.00045   # 録画によっては音声の時刻が映像より時間に比例して遅れる(実測: 約0.00045秒/秒。1時間で約1.6秒)

def video_similarity(en, a, L, jp, t, cache, fr=(0.1, 0.3, 0.5, 0.7, 0.9), detail=None):
    """英語版CM(en の a〜a+L 秒)と、録画(jp)の t から L 秒の画面を、数か所で見比べた平均の似かた。比べられなければ None。
    後半の時刻では、音声の遅れ分だけ早い位置の映像でも見て、高いほうを採る。"""
    v = _video_sim(en, a, L, jp, t, cache, fr, detail)
    if t > 300 and (v is None or v < VID_OK):
        d2 = [] if detail is not None else None
        v2 = _video_sim(en, a, L, jp, t - DRIFT_K * t, cache, fr, d2)
        if v2 is not None and (v is None or v2 > v):
            if detail is not None:
                detail[:] = d2
            return v2
    return v


def _video_sim(en, a, L, jp, t, cache, fr, detail):
    sc = []
    for q in fr:
        key = ("e", round(a + L * q, 2))   # 時刻そのものをキーにする(同じ開始でも長さが違えば別の画面)
        if key not in cache:
            cache[key] = _thumb(en, a + L * q)
        x = cache[key]
        if x is None:
            continue
        jk = ("j", round(t + L * q, 1))
        if jk not in cache:
            cache[jk] = _thumb(jp, t + L * q)
        y = cache[jk]
        if y is not None:
            sc.append(_pair_sim(x, y))
    if detail is not None:
        detail.extend(round(float(c), 2) for c in sc)
    return round(float(np.mean(sc)), 2) if len(sc) >= 3 else None


def _best_peak(a0, b, fs):
    """通常の正規化相関と位相相関の両方で一番はっきりした山を探し、(位置, 突出度z) を返す。"""
    best = (0, -1.0)
    for c in (_nc_local(a0, b), _phat_local(a0, b, fs)):
        k = int(c.argmax())
        z = (c[k] - c.mean()) / (c.std() + 1e-9)
        if z > best[1]:
            best = (k, float(z))
    return best


def _refine_offsets(segs, esl, jsl, fs, rms_thr):
    """区間の中で、音の合う位置を3秒おきに測り直し、途中で時間差が少しだけ変わる所(0.03秒以上)があれば、そこで区間を分ける。
    区間全体が同じだけずれているときは、その分だけ直す。伸縮つきの区間も、「一定の時間差がいくつか続く形」のほうが
    よく合うなら、その形に直す。測れる所が少ない区間や、時間差が速く動き続ける区間は変えない。"""
    WL, RAD, TOL = 5.0, 0.35, 0.03
    out = []
    for sg in segs:
        d = sg["en_end"] - sg["en_start"]
        if d < 30.0:
            out.append(sg)
            continue
        o_s = sg["jp_start"] - sg["en_start"]
        o_e = o_s if sg.get("jp_end") is None else sg["jp_end"] - sg["en_end"]

        def o_now(t, sg=sg, o_s=o_s, o_e=o_e, d=d):     # いまの区間が、時刻 t に当てている時間差
            return o_s + (o_e - o_s) * (t - sg["en_start"]) / d
        smp = []
        for t in np.arange(sg["en_start"], sg["en_end"] - WL, 3.0):
            a = esl(t, WL)
            if float(np.sqrt((a ** 2).mean())) < rms_thr:
                continue
            oc = o_now(t + WL / 2)
            b = jsl(t + oc - RAD, WL + 2 * RAD)
            if np.abs(b).max() < 1e-6:
                continue
            k_, z_ = _best_peak(a - a.mean(), b, fs)
            lag = -RAD + k_ / fs
            if z_ >= 6.0 and abs(lag) < RAD - 0.03:
                smp.append((float(t), oc + lag))
        # 時間差がそろっているまとまりに分ける(1つだけ外れた値は捨て、2つ続けて新しい値になったら別のまとまり)
        groups, cur, pend = [], None, []
        for i, (t, o) in enumerate(smp):
            if cur is not None and abs(o - float(np.median([smp[k][1] for k in cur]))) <= TOL:
                cur.append(i)
                pend = []
            else:
                pend.append(i)
                if len(pend) >= 2 and abs(smp[pend[-1]][1] - smp[pend[-2]][1]) <= TOL:
                    cur = pend[-2:]
                    groups.append(cur)
                    pend = []
        big = [g for g in groups if len(g) >= 4]
        if not big or sum(len(g) for g in big) < 0.7 * len(smp):
            out.append(sg)                              # 測れる所が少ない・時間差が動き続けている → そのまま
            continue
        mg = []
        for g in big:
            a_ = float(np.median([smp[k][1] for k in g]))
            if mg and abs(a_ - mg[-1]["a"]) < TOL:
                mg[-1]["t_last"], mg[-1]["n"] = smp[g[-1]][0], mg[-1]["n"] + len(g)
            else:
                mg.append({"a": a_, "t_first": smp[g[0]][0], "t_last": smp[g[-1]][0], "n": len(g)})
        if all(abs(g["a"] - o_now(t_)) < TOL for g in mg for t_ in (g["t_first"], g["t_last"] + WL)):
            out.append(sg)                              # いまのままで合っている
            continue

        def ncc(t, o):
            a = esl(t, 1.0)
            b = jsl(t + o - 0.01, 1.02)
            a = a - a.mean()
            na = float(np.linalg.norm(a))
            if na < rms_thr * np.sqrt(len(a)):
                return None
            cc = np.correlate(b, a, "valid")
            e2 = np.convolve(b ** 2, np.ones(len(a)), "valid")
            return float((cc / (na * np.sqrt(np.maximum(e2, 1e-12)))).max())
        bnd = [sg["en_start"]]
        for g1, g2 in zip(mg, mg[1:]):
            # 切り替わる所は、測れた範囲の少し外(手前3秒〜先8秒)まで広げて探す。3秒おきの測定は、繰り返しのある音では
            # 端の1〜2個がとなりの時間差に引っぱられることがあり、その内側だけで探すと切り替わる所を早く(遅く)決めてしまう
            ts = np.arange(max(sg["en_start"] + 1.0, g1["t_last"] - 3.0),
                           min(sg["en_end"] - 2.0, max(g1["t_last"] + 0.25, g2["t_first"] + WL + 8.0)), 0.25)
            pf = []
            for t in ts:
                c1, c2 = ncc(t, g1["a"]), ncc(t, g2["a"])
                pf.append(0.0 if c1 is None or c2 is None or max(c1, c2) < 0.15 else c1 - c2)   # どちらにも合わない所は判断に使わない
            pf = np.array(pf)
            if not len(pf) or np.abs(pf).max() < 0.05:
                x = (g1["t_last"] + g2["t_first"] + WL) / 2
            else:
                k = int(np.argmax([pf[:i].sum() - pf[i:].sum() for i in range(len(pf) + 1)]))
                x = float(ts[k] if k < len(ts) else ts[-1] + 0.25)
            bnd.append(min(max(x, bnd[-1] + 1.0), sg["en_end"] - 1.0))
        bnd.append(sg["en_end"])
        prev_je = None
        for q, (g, x0, x1) in enumerate(zip(mg, bnd, bnd[1:])):
            js = x0 + g["a"]
            if prev_je is not None and js < prev_je:      # 日本語が重なる(英語版のほうが少し長い) → その分、英語側に間をあける
                x0, js = x0 + (prev_je - js), prev_je
            if x1 - x0 < 0.5:
                continue
            ns = dict(sg, en_start=round(float(x0), 4), en_end=round(float(x1), 4), jp_start=round(float(js), 4), jp_end=None)
            if q > 0:
                ns.pop("trim_s", None)
            if q < len(mg) - 1:
                ns.pop("trim_e", None)
            out.append(ns)
            prev_je = js + (x1 - x0)
    segs[:] = out


def _flux(x, fs):
    """音の「立ち上がり」の強さ(帯域ごと、1秒に200コマ)。声や音量のちがう吹き替えどうしでも、曲や効果音の出だしは同じ所に出る。"""
    hop, n = int(round(fs / 200)), 128
    if len(x) < n + hop:
        return np.zeros((32, 0))
    k = (len(x) - n) // hop + 1
    idx = np.arange(n)[None, :] + hop * np.arange(k)[:, None]
    mag = np.abs(np.fft.rfft(x[idx] * np.hanning(n), axis=1))[:, 1:65]
    mag = mag.reshape(len(mag), 32, 2).sum(2)       # 32帯域にまとめる(速くするため)
    mag = np.log1p(mag / (np.median(mag) * 4 + 1e-9))
    return np.maximum(np.diff(mag, axis=0), 0.0).T


def _recheck_wide(segs, esl, jsl, fs, rms_thr):
    """時間差が一定の区間を、広い幅(±1.5秒)で測り直し、0.3秒以上ずれたままになっている所を直す。
    会話ばかりで音の手がかりが弱い場面は、となりのはっきり合う場面の時間差をそのまま当てはめているので、
    その間に英語版だけ少し長い所があると、1秒近くずれたままになる(波形の一致では弱すぎて見えない)。
    音の立ち上がり(_flux)の一致を 6秒の窓・3秒おきに測り、同じずれが 5回以上続けて出たときだけ、その範囲の時間差を直す。"""
    WL, RAD, FPS, TOL = 6.0, 1.5, 200, 0.03
    n, m = int(WL * FPS), int(RAD * FPS)

    def corr(a, B, k0, k1):
        """a(帯域×n) を B の中でずらして、ずらし幅ごとの一致を返す。"""
        a = a - a.mean(1, keepdims=True)
        na = float(np.linalg.norm(a))
        out = np.full(k1 - k0, -1.0)
        if na < 1e-9:
            return out
        for q, k in enumerate(range(k0, k1)):
            if k < 0 or k + a.shape[1] > B.shape[1]:
                continue
            b = B[:, k:k + a.shape[1]]
            b = b - b.mean(1, keepdims=True)
            out[q] = float((a * b).sum() / (na * float(np.linalg.norm(b)) + 1e-9))
        return out
    out = []
    for sg in segs:
        d = sg["en_end"] - sg["en_start"]
        if d < 30.0 or sg.get("jp_end") is not None:
            out.append(sg)
            continue
        o = sg["jp_start"] - sg["en_start"]
        E = _flux(esl(sg["en_start"], d), fs)
        J = _flux(jsl(sg["jp_start"] - RAD - 0.5, d + 2 * RAD + 1.0), fs)
        j0 = int(round((RAD + 0.5) * FPS))              # J の中で、E の先頭に当たる位置
        smp = []
        for t in np.arange(0.0, d - WL, 3.0):
            if float(np.sqrt((esl(sg["en_start"] + t, WL) ** 2).mean())) < rms_thr:
                continue
            i0 = int(t * FPS)
            c = corr(E[:, i0:i0 + n], J, j0 + i0 - m, j0 + i0 + m + 1)
            k = int(c.argmax())
            z = (c[k] - np.median(c)) / (c.std() + 1e-9)
            if z >= 4.0 and 2 <= k <= 2 * m - 2:
                smp.append((float(t), (k - m) / FPS, float(z)))
        groups, cur, pend = [], None, []
        for i, (t, lg, _z) in enumerate(smp):
            if cur is not None and abs(lg - float(np.median([smp[q][1] for q in cur]))) <= TOL:
                cur.append(i)
                pend = []
            else:
                pend.append(i)
                if len(pend) >= 2 and abs(smp[pend[-1]][1] - smp[pend[-2]][1]) <= TOL:
                    cur = pend[-2:]
                    groups.append(cur)
                    pend = []
        mg = []
        for g in groups:
            a_ = float(np.median([smp[q][1] for q in g]))
            if abs(a_) < 0.3:
                a_ = 0.0                                # 小さなずれは、ここでは扱わない(_refine_offsets の仕事)
            else:
                # 大きなずれは、同じ値が5回以上続けて測れたときだけ信じる。基準は2段:
                #  きびしい基準(z 5 以上)だけで5回 → 直す
                #  ゆるい基準(z 4 以上)を混ぜて5回 → いまの時間差が「合っていなさそうな所」に限って直す
                #    (その範囲に、いまの時間差をきびしい基準で支える測定が1つもなく、ずれのほうにはきびしい基準の測定が2回以上ある)
                n_strict = sum(1 for q in g if smp[q][2] >= 5.0)
                t_a, t_b = smp[g[0]][0], smp[g[-1]][0]
                held = any(z_ >= 5.0 and abs(l_) < 0.3 and t_a <= t_ <= t_b for t_, l_, z_ in smp)
                if not (n_strict >= 5 or (len(g) >= 5 and n_strict >= 2 and not held)):
                    continue
            if mg and abs(a_ - mg[-1]["a"]) < TOL:
                mg[-1]["t1"] = smp[g[-1]][0]
            else:
                mg.append({"a": a_, "t0": smp[g[0]][0], "t1": smp[g[-1]][0]})
        if not any(g["a"] for g in mg):
            out.append(sg)
            continue
        bnd = [0.0]
        for g1, g2 in zip(mg, mg[1:]):                  # 切り替わる所: 2秒の窓で、どちらの時間差によく合うかを比べる
            ts = np.arange(max(g1["t1"], 0.0), min(g2["t0"] + WL, d - 2.0), 0.25)
            pf = []
            for t in ts:
                i0 = int(t * FPS)
                a = E[:, i0:i0 + 2 * FPS]
                c1 = corr(a, J, j0 + i0 + int(round(g1["a"] * FPS)), j0 + i0 + int(round(g1["a"] * FPS)) + 1)[0]
                c2 = corr(a, J, j0 + i0 + int(round(g2["a"] * FPS)), j0 + i0 + int(round(g2["a"] * FPS)) + 1)[0]
                pf.append(0.0 if max(c1, c2) < 0.1 else c1 - c2)
            pf = np.array(pf)
            if not len(pf) or np.abs(pf).max() < 0.05:
                x = (g1["t1"] + WL + g2["t0"]) / 2
            else:
                sc = np.array([pf[:i].sum() - pf[i:].sum() for i in range(len(pf) + 1)])
                ks = np.flatnonzero(sc >= sc.max() - 1e-9)      # どちらとも言えない所(会話だけ)が続くと、同点が並ぶ → そのまん中
                k = int((ks[0] + ks[-1]) // 2)                  # (このあと _splice_at_quiet が、近くの音の切れ目へ動かす)
                x = float(ts[k] + 1.0 if k < len(ts) else ts[-1] + 1.25)     # 窓のまん中あたりで切り替える
            bnd.append(min(max(x, bnd[-1] + 1.0), d - 1.0))
        bnd.append(d)
        prev_je = None
        for q, (g, x0, x1) in enumerate(zip(mg, bnd, bnd[1:])):
            es, ee = sg["en_start"] + x0, sg["en_start"] + x1
            js = es + o + g["a"]
            if prev_je is not None and js < prev_je:      # 日本語が重なる(英語版のほうが少し長い) → その分、英語側に間をあける
                es, js = es + (prev_je - js), prev_je
            if ee - es < 0.5:
                continue
            ns = dict(sg, en_start=round(float(es), 4), en_end=round(float(ee), 4), jp_start=round(float(js), 4), jp_end=None)
            if g["a"]:
                ns["flag"] = "・".join(x for x in (sg.get("flag", ""), "広く測り直して合わせました") if x)
            if q > 0:
                ns.pop("trim_s", None)
            if q < len(mg) - 1:
                ns.pop("trim_e", None)
            out.append(ns)
            prev_je = js + (ee - es)
    # 時間差を直した区間が、前後の区間と日本語側で重なったら(同じ音が2回出る)、重なるぶんだけ英語側に間をあける
    fixed = []
    for sg in out:
        p = fixed[-1] if fixed else None
        if p is not None and "広く測り直して" in (p.get("flag", "") + sg.get("flag", "")):
            pe = p["jp_end"] if p["jp_end"] is not None else p["jp_start"] + (p["en_end"] - p["en_start"])
            ov = pe - sg["jp_start"]
            if 1e-3 < ov < 2.0 and sg["jp_start"] > p["jp_start"]:
                if "広く測り直して" in p.get("flag", "") and p["jp_end"] is None and p["en_end"] - p["en_start"] > ov + 1.0:
                    p["en_end"] = round(p["en_end"] - ov, 4)             # 直した区間の終わりを削る
                elif sg["jp_end"] is None and sg["en_end"] - sg["en_start"] > ov + 1.0:
                    sg = dict(sg, en_start=round(sg["en_start"] + ov, 4), jp_start=round(sg["jp_start"] + ov, 4))
        fixed.append(sg)
    segs[:] = fixed


def _refine_edges(segs, esl, jsl, fs, rms_thr):
    """区間の頭と終わりの短い部分(題名の曲など、数秒だけ)が、区間の本体と少しだけ(0.03〜0.3秒)ずれているとき、そこを分ける。
    頭・終わりの3秒を1秒ずらして2回測り、2回とも同じだけずれていて、一致がはっきりしているときだけ直す。"""
    WL, RAD = 3.0, 0.35

    def lag_at(t, o):
        a = esl(t, WL)
        if float(np.sqrt((a ** 2).mean())) < rms_thr:
            return None
        b = jsl(t + o - RAD, WL + 2 * RAD)
        if np.abs(b).max() < 1e-6:
            return None
        k_, z_ = _best_peak(a - a.mean(), b, fs)
        lag = -RAD + k_ / fs
        return lag if z_ >= 8.0 and abs(lag) < RAD - 0.03 else None

    def ncc(t, o):
        a = esl(t, 1.0)
        b = jsl(t + o - 0.01, 1.02)
        a = a - a.mean()
        na = float(np.linalg.norm(a))
        if na < rms_thr * np.sqrt(len(a)):
            return None
        cc = np.correlate(b, a, "valid")
        e2 = np.convolve(b ** 2, np.ones(len(a)), "valid")
        return float((cc / (na * np.sqrt(np.maximum(e2, 1e-12)))).max())

    def edge(sg, head):
        o = sg["jp_start"] - sg["en_start"]
        ts = (sg["en_start"], sg["en_start"] + 1.0) if head else (sg["en_end"] - WL, sg["en_end"] - WL - 1.0)
        ls = [lag_at(t, o) for t in ts]
        if None in ls or abs(ls[0] - ls[1]) > 0.03 or not 0.03 <= abs(sum(ls) / 2) <= 0.3:
            return None
        oe = o + sum(ls) / 2
        # 本体に切り替わる所: 端から12秒までを0.25秒おきに見て、どちらの時間差に合うかで決める
        grid = np.arange(0.0, min(12.0, sg["en_end"] - sg["en_start"] - 4.0), 0.25)
        pf = []
        for u in grid:
            t = sg["en_start"] + u if head else sg["en_end"] - 1.0 - u
            c1, c2 = ncc(t, oe), ncc(t, o)
            pf.append(0.0 if c1 is None or c2 is None else c1 - c2)
        pf = np.array(pf)
        if not len(pf) or pf[:4].sum() < 0.2:      # 端の1秒で、はっきり端の時間差のほうが合っていること
            return None
        k = int(np.argmax([pf[:i].sum() - pf[i:].sum() for i in range(len(pf) + 1)]))
        if k < 4 or k >= len(grid):               # 1秒未満、または12秒以上 → 端だけのずれではない
            return None
        return oe, float(grid[k])

    out = []
    for sg in segs:
        if sg.get("jp_end") is not None or sg["en_end"] - sg["en_start"] < 10.0:
            out.append(sg)
            continue
        o = sg["jp_start"] - sg["en_start"]
        parts = [(sg["en_start"], sg["en_end"], o)]
        h = edge(sg, True)
        if h:
            parts = [(sg["en_start"], sg["en_start"] + h[1], h[0]), (sg["en_start"] + h[1], sg["en_end"], o)]
        t_ = edge(sg, False)
        if t_ and sg["en_end"] - t_[1] - parts[-1][0] > 4.0:
            x0, x1, oo = parts[-1]
            parts[-1:] = [(x0, sg["en_end"] - t_[1], oo), (sg["en_end"] - t_[1], x1, t_[0])]
        if len(parts) == 1:
            out.append(sg)
            continue
        prev_je = None
        if out:
            pv = out[-1]
            prev_je = pv["jp_end"] if pv.get("jp_end") is not None else pv["jp_start"] + (pv["en_end"] - pv["en_start"])
        for q, (x0, x1, oo) in enumerate(parts):
            js = x0 + oo
            if prev_je is not None and js < prev_je and prev_je - js < 0.5:   # 日本語が少し重なる → その分、英語側に間をあける
                x0, js = x0 + (prev_je - js), prev_je
            ns = dict(sg, en_start=round(float(x0), 4), en_end=round(float(x1), 4), jp_start=round(float(js), 4), jp_end=None)
            if q > 0:
                ns.pop("trim_s", None)
            if q < len(parts) - 1:
                ns.pop("trim_e", None)
            out.append(ns)
            prev_je = js + (x1 - x0)
    segs[:] = out


def _splice_at_quiet(segs, jsl, jthr, reach=2.0, esl=None, en_thr=None):
    """となり合う区間のつなぎ目が、日本語の音の鳴っている最中にあるとき、近く(前後 reach 秒)の日本語が静かな所へずらす。
    英語版だけ少し長い(短い)所では、日本語を少し飛ばす(間をあける)ことになる。その切れ目が曲の途中にあると
    音がプツッと切れて聞こえるので、無音の所に持っていく。大きく離れた区間(CMをまたぐ所)は対象にしない。"""
    def jq(t):      # 日本語の、時刻 t の前後0.1秒の音量
        return float(np.sqrt((jsl(t - 0.1, 0.2) ** 2).mean()))
    quiet = 0.5 * jthr
    for p, s in zip(segs, segs[1:]):
        if s.get("jp_end") is not None:
            continue                                  # 後ろが伸縮のある区間なら動かさない
        p_str = p.get("jp_end") is not None           # 前が伸縮つき: 英語の無音へ移す処理だけ行う
        rp = (p["jp_end"] - p["jp_start"]) / (p["en_end"] - p["en_start"]) if p_str else 1.0
        pe = p["jp_end"] if p_str else p["jp_start"] + (p["en_end"] - p["en_start"])
        g_en, g_jp = s["en_start"] - p["en_end"], s["jp_start"] - pe
        if -0.12 <= g_jp < -0.002 and s["en_end"] - s["en_start"] > 1.0 - g_jp:
            # 日本語が少し重なっている(同じ所を2度使う形) → 後ろの区間の頭をその分だけ遅らせて、日本語がひと続きになるようにする
            s["en_start"] = round(s["en_start"] - g_jp, 4)
            s["jp_start"] = round(pe, 4)
            g_en, g_jp = s["en_start"] - p["en_end"], 0.0
        if not (-0.01 <= g_en <= 3.0 and -0.01 <= g_jp <= 3.0) or (g_en < 0.02 and g_jp < 0.02):
            continue
        if max(jq(pe), jq(s["jp_start"])) < quiet:
            continue                                  # もう静かな所で切れている
        # 英語版だけが少し長い所(日本語はつながっている)は、近く(前後10秒)に「英語がその長さぶん無音」の所があれば、そこが本当の場所。
        # (英語版は場面の変わり目の無音が長く、日本語の録画は短い、という形が多い) 見つかれば、間をそこへ移す
        # 端を詰めた(頭詰め・末尾詰め)せいで、日本語側にも同じだけ間があいている形(g_jp > 0)も、詰める前の形に戻して同じように探す。
        # ただし、詰めた所のすぐそば(戻すだけになる所)は候補にしない
        untrim = 0.0
        if esl is not None and en_thr is not None and not p_str and 0.02 <= g_jp <= 0.6 and g_en - g_jp >= 0.05:
            untrim = g_jp
        if esl is not None and en_thr is not None and (untrim or (g_en >= 0.05 and abs(g_jp) < 0.02)):
            base_en, base_jp, g_en0 = p["en_end"] + untrim, pe + untrim, g_en
            g_en = g_en - untrim
            lo6 = -min(10.0, base_en - p["en_start"] - 1.0)
            hi6 = min(10.0, s["en_end"] - (base_en + g_en) - 1.0)

            def rms_of(x_):
                return float(np.sqrt((x_ ** 2).mean())) if len(x_) else 0.0
            cand = []
            for dd in np.arange(lo6, hi6 + 1e-6, 0.02):
                if untrim and -untrim - 0.3 < dd < 0.3:
                    continue
                x = base_en + dd
                jr = rms_of(jsl(base_jp + dd * rp - 0.03, 0.06))     # 日本語を切る所(前後0.03秒)の音量
                if jr >= 0.5 * jthr:
                    continue                                          # 日本語が鳴っている最中では切らない
                er = rms_of(esl(x, g_en))                             # 間にする範囲の、英語の音量
                e_min = min(rms_of(esl(x + u, 0.1)) for u in np.arange(0.0, max(g_en - 0.1, 0.0) + 1e-6, 0.05))
                # 英語側は、その範囲のどこかで無音になり、全体としても静か(ふだんの半分以下)であること。
                # 曲の余韻が少し残っていてもよい(日本語の録画は、余韻と無音をまとめて短くしていることがある)
                if e_min < en_thr and er < 5.0 * en_thr:
                    cand.append((er, abs(dd), float(dd)))
            if cand:
                dd = min(cand)[2]
                p["en_end"] = round(base_en + dd, 4)
                if p_str:
                    p["jp_end"] = round(p["jp_end"] + dd * rp, 4)
                s["en_start"] = round(base_en + dd + g_en, 4)
                s["jp_start"] = round(base_jp + dd * rp + (0.0 if untrim else g_jp), 4)
                if untrim:
                    p.pop("trim_e", None)
                    s.pop("trim_s", None)
                continue
            g_en = g_en0
        if p_str:
            continue
        lo = -min(reach, p["en_end"] - p["en_start"] - 1.0)
        hi = min(reach, s["en_end"] - s["en_start"] - 1.0)
        best = None
        for d in np.arange(0.05, max(hi, -lo) + 1e-6, 0.05):
            for dd in (d, -d):
                if lo <= dd <= hi and max(jq(pe + dd), jq(s["jp_start"] + dd)) < quiet:
                    best = float(dd)
                    break
            if best is not None:
                break
        if best is None:
            continue
        p["en_end"] = round(p["en_end"] + best, 4)
        s["en_start"] = round(s["en_start"] + best, 4)
        s["jp_start"] = round(s["jp_start"] + best, 4)
    # 静かな所が近くになく、音の鳴っている最中に小さな食い違い(0.12秒以下)が残ったつなぎ目は、
    # 無音を入れたり音を飛ばしたりせず、手前の数秒をごくわずかに伸び縮みさせて吸収する(プツッという途切れを作らない)
    out = []
    for q, sg in enumerate(segs):
        nx = segs[q + 1] if q + 1 < len(segs) else None
        if nx is None or sg.get("jp_end") is not None or nx.get("jp_end") is not None:
            out.append(sg)
            continue
        d = sg["en_end"] - sg["en_start"]
        pe = sg["jp_start"] + d
        g_en, g_jp = nx["en_start"] - sg["en_end"], nx["jp_start"] - pe
        if not (-0.002 <= g_en <= 0.12 and -0.002 <= g_jp <= 0.12) or abs(g_en - g_jp) < 0.005:
            out.append(sg)
            continue
        if max(jq(pe), jq(nx["jp_start"])) < quiet:
            out.append(sg)                               # 静かな所で切れているので、そのままで聞こえない
            continue
        T = min(max(3.0, abs(g_en - g_jp) / 0.01), d - 1.0)    # 伸び縮みは1%まで(最低3秒かけてならす)
        if T < 0.5:
            out.append(sg)
            continue
        x = round(sg["en_end"] - T, 4)
        br = dict(sg, en_start=x, en_end=nx["en_start"], jp_start=round(pe - T, 4), jp_end=nx["jp_start"])
        br["flag"] = ""          # つなぎの数秒は、前の区間の続き。要確認には数えない
        br.pop("trim_s", None)
        br.pop("trim_e", None)
        te = sg.pop("trim_e", None)
        sg["en_end"] = x
        out += [sg, br]
        if te:
            br["trim_e"] = te
    segs[:] = out


STRETCH_RESAMPLE_MAX = 0.012   # 速さの違いがこの割合までなら、回転数を変える方式(音の高さもこの割合だけ変わる)。超えたら、高さを保つ方式
STRETCH_GAP_MAX = 0.6      # 英語版だけ長い分がこの秒数までなら、無音を入れずに、日本語の音を伸ばしてつなぐ
STRETCH_GAP_RATE = 0.029   # 伸ばす割合(3%未満。この範囲なら、合成は回転数を変える方式なので、境目でプツッと鳴らない)


def _stretch_small_gaps(segs, jsl, jthr):
    """英語版だけ少し長い所(日本語はひと続き、または同じ所を2回使っている)で、切れ目が日本語の音の鳴っている最中にあるとき、
    無音をはさむかわりに、前後の日本語の音を少しだけ(3%未満)遅く再生して、その長さを埋める。
    日本語のほうが少し長い所(日本語を少し飛ばしている)は、同じように少しだけ速く再生して、飛ばさずにおさめる。
    切れ目(飛ばす所)が日本語の無音にあるときは、何もしない(間の長さが少し変わるだけで、途切れには聞こえない。口の動きとも合ったまま)。
    合成では、音の高さを保ったまま速さだけ変える。伸び縮みの範囲では、口の動きとのずれが最大で「長さの差の半分」出る。
    なので、差が大きいとき(STRETCH_GAP_MAX 超)は行わない。"""
    def jq(t):
        return float(np.sqrt((jsl(t - 0.1, 0.2) ** 2).mean()))
    quiet = 0.5 * jthr
    out = []
    for q, sg in enumerate(segs):
        nx = segs[q + 1] if q + 1 < len(segs) else None
        if nx is None or sg.get("jp_end") is not None or nx.get("jp_end") is not None:
            out.append(sg)
            continue
        d = sg["en_end"] - sg["en_start"]
        pe = sg["jp_start"] + d
        g_en, g_jp = nx["en_start"] - sg["en_end"], nx["jp_start"] - pe
        net = g_en - g_jp
        # g_jp < 0 は、英語版の長い分を、日本語の同じ所をもう一度使って埋めている形(同じ音が2回出る)。これも伸ばしてつなぐ
        longer_en = g_en >= -0.002 and -STRETCH_GAP_MAX <= g_jp <= 0.02 and 0.02 < net <= STRETCH_GAP_MAX
        # 逆に、日本語のほうが少し長い所(英語はひと続きで、日本語を少し飛ばしている)は、飛ばさずに、前後を少し速くしておさめる
        longer_jp = -0.002 <= g_en <= 0.02 and g_jp >= -0.002 and 0.02 < -net <= STRETCH_GAP_MAX
        if not (longer_en or longer_jp):
            out.append(sg)
            continue
        if longer_en:
            rep_q = g_jp > -0.02 or float(np.sqrt((jsl(nx["jp_start"], -g_jp) ** 2).mean())) < quiet     # くり返す所は無音か
            if max(jq(pe), jq(nx["jp_start"])) < quiet and rep_q:
                out.append(sg)                          # 無音の所で切れている → 間が少し長くなるだけ。そのまま
                continue
            L = (g_en - (1.0 + STRETCH_GAP_RATE) * g_jp) / STRETCH_GAP_RATE      # 伸ばすのに使う、英語側の長さ(間を除く)
        else:
            if float(np.sqrt((jsl(pe, g_jp) ** 2).mean())) < quiet:
                out.append(sg)                          # 飛ばす所が無音 → 間が少し短くなるだけ。そのまま
                continue
            L = (g_jp - (1.0 + STRETCH_GAP_RATE) * g_en) / STRETCH_GAP_RATE
        room_a, room_b = d - 1.0, (nx["en_end"] - nx["en_start"]) - 1.0
        a = min(L / 2, room_a)
        b = min(L - a, room_b)
        a = min(L - b, room_a)
        if a < 0 or b < 0 or a + b < L - 1e-6:
            out.append(sg)                              # 前後の区間が短くて、3%未満では埋めきれない → そのまま
            continue
        x0, x1 = round(sg["en_end"] - a, 4), round(nx["en_start"] + b, 4)
        br = dict(sg, en_start=x0, en_end=x1, jp_start=round(pe - a, 4), jp_end=round(nx["jp_start"] + b, 4))
        br["flag"] = ""          # 前後の区間の続き。要確認には数えない
        br.pop("trim_s", None)
        br.pop("trim_e", None)
        sg.pop("trim_e", None)
        sg["en_end"] = x0
        nx["jp_start"] = round(nx["jp_start"] + (x1 - nx["en_start"]), 4)
        nx["en_start"] = x1
        nx.pop("trim_s", None)
        out += [sg, br]
    segs[:] = out


def _trim_to_en_silence(segs, esl, jsl, rms_thr, jthr, min_tail=0.3):
    """区間の端が英語側の無音に掛かっているとき、そこまで日本語を入れない(segs を書き換える)。"""
    # ---- 6.9) 区間の端が英語側の無音に掛かっているとき、そこまで日本語を入れない
    #      (CM明けのジングルなど、日本語にだけある音が英語の無音部分に混ざるのを防ぐ)
    def _cm_after(sg0):   # この区間のすぐあとに、日本語にだけある所(CM)が1秒以上あるか
        je0 = sg0["jp_end"] if sg0["jp_end"] is not None else sg0["jp_start"] + (sg0["en_end"] - sg0["en_start"])
        nx = [x for x in segs if x["en_start"] >= sg0["en_end"] - 1e-6 and x is not sg0]
        return bool(nx) and min(nx, key=lambda x: x["en_start"])["jp_start"] - je0 > 1.0

    def _cm_before(sg0):  # この区間のすぐ前に、日本語にだけある所(CM)が1秒以上あるか
        pv = [x for x in segs if x["en_end"] <= sg0["en_start"] + 1e-6 and x is not sg0]
        if not pv:
            return False
        p0 = max(pv, key=lambda x: x["en_end"])
        pje = p0["jp_end"] if p0["jp_end"] is not None else p0["jp_start"] + (p0["en_end"] - p0["en_start"])
        return sg0["jp_start"] - pje > 1.0

    QT = 1.0   # 英語の0.1秒の音量が、「音がある所」の目安のこの倍率より小さければ無音とみなす
    for sg_ in segs:
        d_en = sg_["en_end"] - sg_["en_start"]
        if d_en < 1.0:
            continue
        # 日本語がわずかに伸縮している区間(jp_end あり)は、その比率で日本語側の時刻も動かす
        r_ = 1.0 if sg_["jp_end"] is None else (sg_["jp_end"] - sg_["jp_start"]) / d_en

        def jrms(t0_, t1_):
            return float(np.sqrt((jsl(t0_, max(t1_ - t0_, 0.05)) ** 2).mean()))

        # CM(日本語にだけある所)の直後: 頭から4秒以内に英語の無音(0.4秒以上)があって、そこに日本語の音があるなら、
        #   無音の終わり(英語の音が始まる所)まで頭を詰める (CM明けのジングルなどが、英語の無音に重なるのを防ぐ。
        #   区間の頭が、英語の前の場面の余韻に少し掛かっていて、無音から始まっていないときにも効く)
        if _cm_before(sg_):
            run_s, run_e, n_q = None, None, 0
            t_ = sg_["en_start"]
            while t_ < min(sg_["en_start"] + 8.0, sg_["en_end"] - 1.0):
                if float(np.sqrt((esl(t_, 0.1) ** 2).mean())) < QT * rms_thr:
                    if run_s is None:
                        if t_ - sg_["en_start"] > 4.0:
                            break                      # 無音の始まりは、頭から4秒以内だけを見る
                        run_s = t_
                    n_q += 1
                    run_e = t_ + 0.1
                elif run_s is not None:
                    if n_q >= 4:
                        break
                    run_s, run_e, n_q = None, None, 0
                t_ += 0.1
            if run_s is not None and n_q >= 4:
                j0 = sg_["jp_start"] + (run_s - sg_["en_start"]) * r_
                j1 = sg_["jp_start"] + (run_e - sg_["en_start"]) * r_
                if jrms(j0, j1) >= 0.25 * jthr:
                    sg_["en_start"], sg_["jp_start"] = round(float(run_e), 4), round(float(j1), 4)
                    sg_["trim_s"] = True
        # いちばん前の区間・CM の直後: 頭に、CM や前の番組の終わりの音が残っていることがある(英語側が無音ではないので、上の規則では落ちない)。
        #   放送の切り替わりには短い無音があるので、頭から6秒以内に日本語の無音(0.3秒以上)があり、その手前の日本語がそのあとの 4倍以上
        #   大きく、英語側にはそういう音量の差がない(2倍未満)とき、無音の終わりまで頭を詰める
        first = not any(x["en_end"] <= sg_["en_start"] + 1e-6 for x in segs if x is not sg_)
        if (first or _cm_before(sg_)) and d_en > 12.0:
            q_s, q_e, u = None, None, 0.0
            while u < 6.0:
                if jrms(sg_["jp_start"] + u * r_, sg_["jp_start"] + (u + 0.05) * r_) < 0.5 * jthr:
                    if q_s is None:
                        q_s = u
                    q_e = u + 0.05
                elif q_s is not None:
                    if q_e - q_s >= 0.3:
                        break
                    q_s, q_e = None, None
                u += 0.05
            if q_s is not None and q_e - q_s >= 0.3 and q_s >= 0.3:
                def erms(a_, b_):
                    return float(np.sqrt((esl(sg_["en_start"] + a_, b_ - a_) ** 2).mean()))
                j_bef = jrms(sg_["jp_start"], sg_["jp_start"] + q_s * r_)
                j_aft = jrms(sg_["jp_start"] + q_e * r_, sg_["jp_start"] + (q_e + 4.0) * r_)
                e_bef, e_aft = erms(0.0, q_s), erms(q_e, q_e + 4.0)
                if j_bef >= 4.0 * max(j_aft, 0.25 * jthr) and e_bef < 2.0 * max(e_aft, 0.25 * rms_thr):
                    sg_["en_start"] = round(float(sg_["en_start"] + q_e), 4)
                    sg_["jp_start"] = round(float(sg_["jp_start"] + q_e * r_), 4)
                    sg_["trim_s"] = True
                    d_en = sg_["en_end"] - sg_["en_start"]
        # 先頭: 英語が無音のあいだ進める(日本語に音があるときだけ。最大3秒)
        t_ = sg_["en_start"]
        while t_ - sg_["en_start"] < 3.0 and sg_["en_end"] - t_ > 0.5 and float(np.sqrt((esl(t_, 0.1) ** 2).mean())) < QT * rms_thr:
            t_ += 0.1
        if t_ - sg_["en_start"] >= 0.3:
            j0 = sg_["jp_start"]
            j1 = j0 + (t_ - sg_["en_start"]) * r_
            if jrms(j0, j1) >= 0.25 * jthr:
                sg_["en_start"], sg_["jp_start"] = round(float(t_), 4), round(float(j1), 4)
                sg_["trim_s"] = True
        # いちばん後ろの区間: 日本語の放送は、エンディングを途中で終わらせて、少し間をおいて次の番組や CM に移ることがある。
        #   終わりの15秒以内に、日本語の無音が3秒以上続き(そのあいだ英語側には音がある)、そのあとにまた日本語の音があるなら、
        #   その音は別の番組のものなので、無音の頭まで詰める
        last = not any(x["en_start"] >= sg_["en_end"] - 1e-6 for x in segs if x is not sg_)
        if last and d_en > 30.0:
            u, q_s, q_e, found = max(d_en - 15.0, 0.0), None, None, None
            while u < d_en - 0.05:
                if jrms(sg_["jp_start"] + u * r_, sg_["jp_start"] + (u + 0.1) * r_) < 0.5 * jthr:
                    if q_s is None:
                        q_s = u
                    q_e = u + 0.1
                else:
                    if q_s is not None and q_e - q_s >= 3.0:
                        found = (q_s, q_e)
                        break
                    q_s, q_e = None, None
                u += 0.1
            if found and float(np.sqrt((esl(sg_["en_start"] + found[0], found[1] - found[0]) ** 2).mean())) >= rms_thr:
                sg_["en_end"] = round(float(sg_["en_start"] + found[0] + 0.1), 4)
                if sg_["jp_end"] is not None:
                    sg_["jp_end"] = round(float(sg_["jp_start"] + (found[0] + 0.1) * r_), 4)
                sg_["trim_e"] = True
                d_en = sg_["en_end"] - sg_["en_start"]
        # CM(日本語にだけある所)の直前: 末尾から4秒以内に英語の無音(0.4秒以上)があって、そこに日本語の音があるなら、無音の頭まで詰める
        #   (CMに入る前のジングルなどが、英語の暗転・無音に重なるのを防ぐ)
        if _cm_after(sg_):
            run_s, n_q = None, 0
            t_ = max(sg_["en_start"] + 0.5, sg_["en_end"] - 4.0)
            while t_ < sg_["en_end"] - 0.05:
                if float(np.sqrt((esl(t_, 0.1) ** 2).mean())) < QT * rms_thr:
                    if run_s is None:
                        run_s = t_
                    n_q += 1
                    if n_q >= 4:
                        break
                else:
                    run_s, n_q = None, 0
                t_ += 0.1
            if run_s is not None and n_q >= 4:
                je = sg_["jp_end"] if sg_["jp_end"] is not None else sg_["jp_start"] + (sg_["en_end"] - sg_["en_start"])
                j1 = je - (sg_["en_end"] - run_s) * r_
                if jrms(j1, j1 + 0.4 * r_) >= 0.25 * jthr or jrms(j1, je) >= 0.5 * jthr:
                    sg_["en_end"] = round(float(run_s), 4)
                    sg_["trim_e"] = True
                    if sg_["jp_end"] is not None:
                        sg_["jp_end"] = round(float(j1), 4)
        # 末尾
        t_ = sg_["en_end"]
        while sg_["en_end"] - t_ < 3.0 and t_ - sg_["en_start"] > 0.5 and float(np.sqrt((esl(t_ - 0.1, 0.1) ** 2).mean())) < QT * rms_thr:
            t_ -= 0.1
        if sg_["en_end"] - t_ >= min_tail - 1e-6:
            je = sg_["jp_end"] if sg_["jp_end"] is not None else sg_["jp_start"] + (sg_["en_end"] - sg_["en_start"])
            j1 = je - (sg_["en_end"] - t_) * r_
            if jrms(j1, je) >= 0.25 * jthr:
                sg_["en_end"] = round(float(t_), 4)
                sg_["trim_e"] = True
                if sg_["jp_end"] is not None:
                    sg_["jp_end"] = round(float(j1), 4)


def auto_align(en, jp, progress=lambda f, m: None, stretch_gaps=True):
    """英語版(en)の各時刻に対応する日本語録画(jp)の時刻を自動で見つけ、区間リストを返す。

    戻り値: (segs, info)
      segs: [{"en_start","en_end","jp_start","jp_end"(等速ならNone),"fit","note","lag","conf","flag"}]
      info: {"unused_jp": [(a,b)...], "ok": bool, "msg": str}
    """
    def dec(m):  # 4kHzに間引き(解析用)
        x = m.x
        n = len(x) // 2 * 2
        return x[:n].reshape(-1, 2).mean(1).astype(np.float64)
    fs = SR / 2
    ex, jx = dec(en), dec(jp)
    eo, jo = en.a_origin, jp.a_origin
    j_dur = len(jx) / fs
    t0e = max(eo, 0.0)           # 英語側の解析開始(映像の先頭)
    e_end = eo + len(ex) / fs    # 英語側の終端
    e_dur = e_end - t0e

    def esl(t, L):  # 英語側の切り出し (時刻→サンプル)
        i = int(round((t - eo) * fs))
        n = int(round(L * fs))
        out = np.zeros(n)
        a, b = max(i, 0), min(i + n, len(ex))
        if b > a:
            out[a - i: b - i] = ex[a:b]
        return out

    def jsl(t, L):
        i = int(round((t - jo) * fs))
        n = int(round(L * fs))
        out = np.zeros(n)
        a, b = max(i, 0), min(i + n, len(jx))
        if b > a:
            out[a - i: b - i] = jx[a:b]
        return out

    # ---- 英語側の「音がある所」の目安
    hop_rms = int(fs)
    nr = len(ex) // hop_rms
    rms_all = np.sqrt((ex[: nr * hop_rms].reshape(nr, hop_rms) ** 2).mean(1)) if nr else np.array([0.0])
    rms_thr = max(0.1 * float(np.percentile(rms_all, 75)), 1e-4)

    def loud(a):
        return float(np.sqrt((a ** 2).mean())) >= rms_thr

    # ---- 1) 全体から「ありそうなオフセット(日本語時刻-英語時刻)」を集める
    progress(0.02, "全体の音を照合しています…")
    W = 8.0
    n = int(W * fs)
    K = int(min(28, max(6, e_dur / 25)))
    N = 1 << int(np.ceil(np.log2(len(jx) + n)))
    FJ = np.fft.rfft(jx, N)
    ej = np.concatenate([[0], np.cumsum(jx ** 2)])
    _f = np.fft.rfftfreq(N, 1 / fs)
    fmask = (_f > 250) & (_f < fs * 0.48)
    cand = []
    starts = np.linspace(t0e, max(e_end - W, t0e), K)
    for q, t in enumerate(starts):
        a = esl(t, W)
        if not loud(a):
            continue
        a0 = a - a.mean()
        c = np.fft.irfft(FJ * np.conj(np.fft.rfft(a0, N)), N)[: len(jx) - n + 1]
        loc = np.sqrt(np.maximum(ej[n:] - ej[:-n], 0) + 1e-9) * np.sqrt((a0 ** 2).sum())
        nc = c / loc
        Gp = FJ * np.conj(np.fft.rfft(a0, N))
        Gp = Gp / (np.abs(Gp) + 1e-9) * fmask
        pc = np.fft.irfft(Gp, N)[: len(jx) - n + 1]
        for arr in (nc, pc):
            mu, sd = arr.mean(), arr.std() + 1e-9
            for _ in range(2):
                k = int(arr.argmax())
                z = (arr[k] - mu) / sd
                if z >= 8:
                    cand.append(((jo + k / fs) - t, z))
                lo, hi = max(0, k - int(fs)), min(len(arr), k + int(fs))
                arr = arr.copy()
                arr[lo:hi] = mu
        progress(0.02 + 0.28 * (q + 1) / K, "全体の音を照合しています…")
    del FJ
    if j_dur < 0.7 * e_dur:
        # 日本語のほうが短い(英語版が1本にまとまっていて、日本語はCM1本分など): 日本語側から窓を取り、英語版全体から探す
        Wj = float(min(W, max(2.0, j_dur * 0.8)))
        nj = int(Wj * fs)
        Ne = 1 << int(np.ceil(np.log2(len(ex) + nj)))
        FE = np.fft.rfft(ex, Ne)
        ee = np.concatenate([[0], np.cumsum(ex ** 2)])
        _f2 = np.fft.rfftfreq(Ne, 1 / fs)
        fmask2 = (_f2 > 250) & (_f2 < fs * 0.48)
        nrj = len(jx) // hop_rms
        rj = np.sqrt((jx[: nrj * hop_rms].reshape(nrj, hop_rms) ** 2).mean(1)) if nrj else np.array([0.0])
        thr_j = max(0.1 * float(np.percentile(rj, 75)), 1e-4)
        Kj = int(min(28, max(4, j_dur / 12)))
        weak = []
        for q, t in enumerate(np.linspace(jo, max(jo + j_dur - Wj, jo), Kj)):
            a = jsl(t, Wj)
            if float(np.sqrt((a ** 2).mean())) < thr_j:
                continue
            a0 = a - a.mean()
            G = FE * np.conj(np.fft.rfft(a0, Ne))
            c = np.fft.irfft(G, Ne)[: len(ex) - nj + 1]
            loc = np.sqrt(np.maximum(ee[nj:] - ee[:-nj], 0) + 1e-9) * np.sqrt((a0 ** 2).sum())
            nc = c / loc
            Gp = G / (np.abs(G) + 1e-9) * fmask2
            pc = np.fft.irfft(Gp, Ne)[: len(ex) - nj + 1]
            for arr in (nc, pc):
                mu, sd = arr.mean(), arr.std() + 1e-9
                for _ in range(2):
                    k = int(arr.argmax())
                    z = (arr[k] - mu) / sd
                    if z >= 8:
                        cand.append((t - (eo + k / fs), z))  # 日本語時刻 - 英語時刻
                    elif z >= 5.0:
                        weak.append((t - (eo + k / fs), z, q))  # 弱い候補: 別の窓でも同じ位置が出たときだけ採用
                    lo, hi = max(0, k - int(fs)), min(len(arr), k + int(fs))
                    arr = arr.copy()
                    arr[lo:hi] = mu
            progress(0.30 * (q + 1) / Kj, "日本語の音を英語版全体から探しています…")
        del FE
        weak.sort()
        grp = []
        for item in weak:
            if grp and item[0] - grp[-1][-1][0] <= 0.15:
                grp[-1].append(item)
            else:
                grp.append([item])
        for g_ in grp:
            if len({w_[2] for w_ in g_}) >= 2 and max(w_[1] for w_ in g_) >= 5.5:
                cand.append((float(np.median([w_[0] for w_ in g_])), max(w_[1] for w_ in g_)))
    if not cand:
        return [], {"ok": False, "unused_jp": [],
                    "msg": "音が一致する部分が見つかりませんでした。別の音声番号を試すか、「手動調整」タブをお使いください。"}
    cand.sort()
    clusters, cur = [], [cand[0]]
    for o, z in cand[1:]:
        if o - cur[-1][0] <= 0.15:
            cur.append((o, z))
        else:
            clusters.append(cur)
            cur = [(o, z)]
    clusters.append(cur)
    offs = [float(np.median([o for o, _ in c])) for c in clusters]
    offs_z = [max(z_ for _, z_ in c) for c in clusters]  # 各候補の、音の一致の強さ

    # ---- 2) 英語側を窓で区切り、各窓がどのオフセットに合うか判定
    #      (短い録画や効果音の少ない録画で判定できないときは、窓を短く・基準をゆるめて再挑戦する)
    def attempt(WL, HOP, RAD, ZM, MINRUN):
        # ---- 2) 英語側を窓で区切り、各窓がどのオフセットに合うか判定
        wts = np.arange(t0e, max(e_end - WL, t0e) + 1e-9, HOP)
        lab = np.full(len(wts), -1)
        off_i = np.zeros(len(wts))
        z_i = np.zeros(len(wts))
        for wi, t in enumerate(wts):
            a = esl(t, WL)
            if not loud(a):
                lab[wi] = -2
                continue
            a0 = a - a.mean()
            best = (-1, 0.0, 0.0)
            for ci, o in enumerate(offs):
                b = jsl(t + o - RAD, WL + 2 * RAD)
                if np.abs(b).max() < 1e-6:
                    continue
                k, z = _best_peak(a0, b, fs)
                if z > best[2]:
                    best = (ci, o - RAD + k / fs, z)
            if best[2] >= ZM:
                lab[wi], off_i[wi], z_i[wi] = best[0], best[1], best[2]
            if wi % 20 == 0:
                progress(0.30 + 0.45 * wi / len(wts), "区間を判定しています…")

        # 測れたオフセットが近いもの(0.15秒以内)は、候補が別でも同じ相手として扱う (山の取り違えで区間が細切れになるのを防ぐ)
        li = [i for i in range(len(wts)) if lab[i] >= 0]
        if li:
            li.sort(key=lambda i: off_i[i])
            cid = 0
            lab[li[0]] = cid
            for a_, b_ in zip(li, li[1:]):
                if off_i[b_] - off_i[a_] > 0.15:
                    cid += 1
                lab[b_] = cid
        # ---- 3) 平滑化: 短すぎる孤立区間を除き、同じ相手に挟まれた空白を埋める
        def runs_of(l):
            r, s = [], 0
            for i in range(1, len(l) + 1):
                if i == len(l) or l[i] != l[s]:
                    r.append((l[s], s, i - 1))
                    s = i
            return r
        for lb, s, e in runs_of(list(lab)):
            if lb >= 0 and e - s + 1 < MINRUN:
                lab[s:e + 1] = -1
        # 日本語側の時刻が前後に逆戻りする組み合わせは、実際にはありえない(=偽の一致)。根拠の弱いほうを捨てる。
        def _runs_pos():
            return [(lb, s_, e_) for lb, s_, e_ in runs_of(list(lab)) if lb >= 0]

        def _span(r):
            lb, s_, e_ = r
            m_ = lab[s_:e_ + 1] == lb
            o_ = float(np.median(off_i[s_:e_ + 1][m_]))
            return wts[s_] + WL / 2 + o_, wts[e_] + WL / 2 + o_, float(z_i[s_:e_ + 1][m_].sum())  # 窓の中心で比べる
        changed = True
        while changed:
            changed = False
            runs_ = _runs_pos()
            for i_ in range(len(runs_) - 1):
                a_, b_ = _span(runs_[i_]), _span(runs_[i_ + 1])
                # 窓の中心で比べているので、境目をまたぐ窓のぶん、見かけの逆戻りが窓の長さ近くまで出る。
                # 英語側だけの場面(日本語版でカットされた場面)の前後は、日本語がちょうど続くので、これに当たりやすい。
                # どちらもしっかりした区間(3窓以上)なら、窓の長さまでの逆戻りは偽の一致とみなさない(重なりは 6.5 で引き直す)
                solid = min(runs_[i_][2] - runs_[i_][1], runs_[i_ + 1][2] - runs_[i_ + 1][1]) + 1 >= 3
                if b_[0] < a_[1] - (max(1.0, WL) if solid else 1.0):
                    weak = runs_[i_] if a_[2] < b_[2] else runs_[i_ + 1]
                    lab[weak[1]:weak[2] + 1] = np.where(lab[weak[1]:weak[2] + 1] == weak[0], -1, lab[weak[1]:weak[2] + 1])
                    changed = True
                    break
        # 3.5) 弱い一致の区間の延長: ナレーション付きの英語と音楽だけの日本語のように音の一致度が低い場面でも、
        #      隣の区間と「同じ位置」にピークが出続けるなら、同じ相手として延ばす(偽の一致で途切れるのを防ぐ)
        def supports(wi, o):
            a_ = esl(wts[wi], WL)
            if not loud(a_):
                return None   # 無音の窓は判断しない(通過させる)
            b_ = jsl(wts[wi] + o - RAD, WL + 2 * RAD)
            if np.abs(b_).max() < 1e-6:
                return False
            k_, z_ = _best_peak(a_ - a_.mean(), b_, fs)
            return abs(o - RAD + k_ / fs - o) <= 0.06 and z_ >= 3.5

        def weak_run(wi):
            if lab[wi] < 0:
                return True
            s_ = wi
            while s_ > 0 and lab[s_ - 1] == lab[wi]:
                s_ -= 1
            e_ = wi
            while e_ + 1 < len(lab) and lab[e_ + 1] == lab[wi]:
                e_ += 1
            return e_ - s_ + 1 <= 2

        for lb0, s0, e0 in sorted(_runs_pos(), key=lambda r: r[1] - r[2]):   # 長い区間から
            if not (lab[s0] == lb0 and lab[e0] == lb0):
                continue
            m0 = lab[s0:e0 + 1] == lb0
            if m0.sum() < 3:
                continue
            o0 = float(np.median(off_i[s0:e0 + 1][m0]))
            for step, edge in ((1, e0), (-1, s0)):
                wi, last, fails = edge + step, edge, 0
                while 0 <= wi < len(wts) and fails < 2:
                    if lab[wi] >= 0 and not weak_run(wi) and lab[wi] != lb0:
                        break
                    sp = supports(wi, o0)
                    if sp is None:
                        wi += step
                        continue
                    if sp:
                        last, fails = wi, 0
                    else:
                        fails += 1
                    wi += step
                for wj in range(edge + step, last + step, step):
                    if lab[wj] != -2 and (lab[wj] < 0 or weak_run(wj)):
                        lab[wj], off_i[wj] = lb0, o0
                        z_i[wj] = max(z_i[wj], ZM)
        inferred = np.zeros(len(wts), bool)
        rr = runs_of(list(lab))
        for i in range(1, len(rr) - 1):
            lb, s, e = rr[i]
            if lb < 0 and rr[i - 1][0] >= 0 and rr[i - 1][0] == rr[i + 1][0]:
                lab[s:e + 1] = rr[i - 1][0]
                inferred[s:e + 1] = True
                off_i[s:e + 1] = np.median(off_i[rr[i - 1][1]:rr[i - 1][2] + 1])
        rr = [r for r in runs_of(list(lab)) if r[0] >= 0]

        return WL, wts, lab, off_i, z_i, inferred, rr

    tries = [(5.0, 2.0, 0.5, 7.0, 2)]
    if min(e_dur, j_dur) < 60:
        tries += [(3.0, 1.0, 0.5, 6.0, 2), (2.0, 0.5, 0.5, 5.5, 3)]
    for WL, HOP, RAD, ZM, MINRUN in tries:
        WL, wts, lab, off_i, z_i, inferred, rr = attempt(WL, HOP, RAD, ZM, MINRUN)
        if rr:
            break
    if not rr:
        return [], {"ok": False, "unused_jp": [],
                    "msg": "区間を判定できませんでした。BGMや効果音が少ない作品は「手動調整」タブをお使いください。"}
    relaxed = (WL, ZM) != (5.0, 7.0)

    # ---- 3.5) 少しずつ変化するオフセット(速度差)で別々の区間に割れたものを1つに戻す
    def merge_runs(rr):
        again = True
        while again:
            again = False
            for i in range(len(rr) - 1):
                (l0, s0, e0), (_, s1, e1) = rr[i], rr[i + 1]
                if s1 - e0 > 5:
                    continue
                idx = [j for j in list(range(s0, e0 + 1)) + list(range(s1, e1 + 1)) if not inferred[j] and z_i[j] >= ZM]
                if len(idx) < 4:
                    continue
                tc, oo = wts[idx] + WL / 2, off_i[idx]
                if abs(np.median(oo[:max(len(idx) // 2, 1)]) - np.median(oo[len(idx) // 2:])) > 1.0:
                    continue
                A = np.polyfit(tc, oo, 1)
                if abs(A[0]) < 0.02 and np.median(np.abs(np.polyval(A, tc) - oo)) < 0.03:
                    rr[i:i + 2] = [(l0, s0, e1)]
                    again = True
                    break
        return rr
    rr = merge_runs(rr)

    # ---- 4) 各区間のオフセット(一定 or わずかな速度差)を推定
    def fit_run(lb, s, e):
        idx = [i for i in range(s, e + 1) if not inferred[i] and z_i[i] >= ZM]
        if not idx:
            idx = list(range(s, e + 1))
        tc = wts[idx] + WL / 2
        oo = off_i[idx]
        med = float(np.median(oo))
        slope, conf = 0.0, float(np.median(z_i[idx]))
        if len(idx) >= 6 and tc[-1] - tc[0] >= 15:
            A = np.polyfit(tc, oo, 1)
            res = np.abs(np.polyval(A, tc) - oo)
            if abs(A[0]) > 2e-4 and np.median(res) < 0.05:
                return A[1], A[0], conf
        return med, slope, conf
    fits = [fit_run(*r) for r in rr]

    # ---- 5) 区間の境界を精密に決める
    def score(a, jt, rad=0.1):
        b = jsl(jt - rad, len(a) / fs + 2 * rad)
        if np.abs(b).max() < 1e-6:
            return 0.0
        return float(_nc_local(a - a.mean(), b).max())

    def boundary(offA, offB, t0, t1, wlen, hop):
        ts = np.arange(t0, t1 - wlen + 1e-9, hop)
        if len(ts) < 2:
            return (t0 + t1) / 2, False
        d = []
        for t in ts:
            a = esl(t, wlen)
            d.append(score(a, t + offA) - score(a, t + offB) if loud(a) else 0.0)
        d = np.array(d)
        pre = np.concatenate([[0], np.cumsum(d)])
        V = 2 * pre - d.sum()
        k = int(V.argmax())
        c = ts + wlen / 2
        if k == 0:
            b = c[0]
        elif k == len(ts):
            b = c[-1]
        else:
            b = (c[k - 1] + c[k]) / 2
        return float(b), bool(abs(V[k]) >= 0.3 * np.abs(d).sum() and np.abs(d).sum() > 0.2)

    def off_at(f, t):
        return f[0] + f[1] * t

    bounds = []  # 各ペアの境界 (時刻, 確か?)
    for i in range(len(rr) - 1):
        (_, _, e0), (_, s1, _) = rr[i], rr[i + 1]
        t0 = wts[e0] + WL / 2 - 1.0
        t1 = wts[s1] + WL / 2 + 1.0
        t0, t1 = max(t0, t0e), min(t1, e_end)
        fa, fb = fits[i], fits[i + 1]
        mid = (t0 + t1) / 2
        b1, sure1 = boundary(off_at(fa, mid), off_at(fb, mid), t0 - 1.0, t1 + 1.0, 1.0, 0.1)
        b2, sure2 = boundary(off_at(fa, b1), off_at(fb, b1), b1 - 0.8, b1 + 0.8, 0.4, 0.02)
        bounds.append((b2, sure1 or sure2))
        progress(0.75 + 0.2 * (i + 1) / max(len(rr) - 1, 1), "境界を調整しています…")

    # ---- 5.5) 一定のずれとみなした区間でも、細かい窓で測り直して「速度のずれ」を見つける (短い録画でも効く)
    def refine_drift(en_s, en_e, f):
        """f=(切片, 傾き, 一致度)。区間内を2秒窓で測り、日本語録画との時刻の差が直線的に変化していれば、その直線を返す。"""
        if en_e - en_s < 3.0:
            return f
        wl, rad = 2.0, 0.3
        pts_t, pts_o = [], []
        for t in np.arange(en_s, en_e - wl + 1e-9, 0.5):
            a = esl(t, wl)
            if not loud(a):
                continue
            a0 = a - a.mean()
            o_exp = off_at(f, t + wl / 2)
            b = jsl(t + o_exp - rad, wl + 2 * rad)
            if np.abs(b).max() < 1e-6:
                continue
            k, z = _best_peak(a0, b, fs)
            if z >= 6:
                pts_t.append(t + wl / 2)
                pts_o.append(o_exp - rad + k / fs)
        if len(pts_t) < 5 or pts_t[-1] - pts_t[0] < 0.5 * (en_e - en_s):
            return f
        tt, oo = np.array(pts_t), np.array(pts_o)
        keep = np.ones(len(tt), bool)
        A = None
        for _ in range(3):  # 外れ値を除いて引き直す
            if keep.sum() < 5:
                return f
            A = np.polyfit(tt[keep], oo[keep], 1)
            res = np.abs(np.polyval(A, tt) - oo)
            keep = res < max(0.01, 2.5 * float(np.median(res[keep])))
        if keep.sum() < 5 or tt[keep][-1] - tt[keep][0] < 0.5 * (en_e - en_s):
            return f
        res = np.abs(np.polyval(A, tt[keep]) - oo[keep])
        const_res = np.abs(float(np.median(oo[keep])) - oo[keep])
        # 傾きが小さい or 一定のずれと変わらない精度なら採用しない (誤検出で歪ませない)
        if abs(A[0]) < 2e-4 or abs(A[0]) > 0.03 or np.median(res) > 0.015 or np.median(res) > 0.7 * np.median(const_res):
            return f
        return (float(A[1]), float(A[0]), f[2])

    # ---- 6) 区間リストを組み立てる
    segs = []
    for i, ((lb, s, e), f) in enumerate(zip(rr, fits)):
        en_s = t0e if i == 0 else bounds[i - 1][0]
        en_e = e_end if i == len(rr) - 1 else bounds[i][0]
        if abs(f[1]) <= 2e-4:
            f = refine_drift(en_s, en_e, f)
        jp_s = en_s + off_at(f, en_s)
        jp_e = en_e + off_at(f, en_e)
        # 日本語録画の範囲外にはみ出す分は詰める
        jmin, jmax = jo, jo + j_dur
        if jp_s < jmin:
            d = jmin - jp_s
            en_s += d
            jp_s += d
        if jp_e > jmax:
            en_e -= (jp_e - jmax)
            jp_e = jmax
        if en_e - en_s < 0.2:
            continue
        const = abs(f[1]) <= 2e-4
        reasons = []
        if f[2] < 10:
            reasons.append("一致度が低め")
        if i > 0 and not bounds[i - 1][1]:
            reasons.append("開始位置が不確か")
        if i < len(rr) - 1 and not bounds[i][1]:
            reasons.append("終了位置が不確か")
        if inferred[s:e + 1].any():
            reasons.append("声だけの場面を推定")
        if relaxed:
            reasons.append("短い録画のため、ゆるい基準で判定")
        segs.append({"en_start": round(float(en_s), 4), "en_end": round(float(en_e), 4), "jp_start": round(float(jp_s), 4),
                     "jp_end": None if const else round(float(jp_e), 4), "fit": "stretch", "note": "自動",
                     "lag": "", "conf": float(f[2]), "flag": "・".join(reasons)})
    # ---- 6.5) 日本語が「英語版の一部をカットしたもの」のとき、境目を日本語側の時間で引き直す
    #      (英語側の区間は隙間なくつながる前提で作るので、カットがあると日本語側が重なってしまう。
    #       重なった範囲の中で「どこで切り替わるか」を日本語の音で決め、英語側にカットの隙間を作る)
    nrj2 = len(jx) // hop_rms
    rj2 = np.sqrt((jx[: nrj2 * hop_rms].reshape(nrj2, hop_rms) ** 2).mean(1)) if nrj2 else np.array([0.0])
    jthr = max(0.1 * float(np.percentile(rj2, 75)), 1e-4)

    def jscore(a, jt, o, rad=0.1):
        b = esl(jt - o - rad, len(a) / fs + 2 * rad)
        if np.abs(b).max() < 1e-6:
            return 0.0
        return float(_phat_local(a - a.mean(), b, fs).max())  # 位相相関のほうが、一致と不一致の差がはっきり出る

    def boundary_jp(oA, oB, j0, j1, wl, hop):
        ts = np.arange(j0, j1 - wl + 1e-9, hop)
        if len(ts) < 2:
            return (j0 + j1) / 2, False
        d = []
        for t in ts:
            a = jsl(t, wl)
            d.append(jscore(a, t, oA) - jscore(a, t, oB) if float(np.sqrt((a ** 2).mean())) >= jthr else 0.0)
        d = np.array(d)
        pre = np.concatenate([[0], np.cumsum(d)])
        V = 2 * pre - d.sum()
        k = int(V.argmax())
        c = ts + wl / 2
        b = c[0] if k == 0 else c[-1] if k == len(ts) else (c[k - 1] + c[k]) / 2
        return float(b), bool(abs(V[k]) >= 0.3 * np.abs(d).sum() and np.abs(d).sum() > 0.06)

    for i in range(len(segs) - 1):
        A, B = segs[i], segs[i + 1]
        if A["jp_end"] is not None or B["jp_end"] is not None:
            continue
        oA, oB = A["jp_start"] - A["en_start"], B["jp_start"] - B["en_start"]
        jsB, jeA = B["jp_start"], A["jp_start"] + (A["en_end"] - A["en_start"])
        if oA - oB < 0.5 or jeA - jsB < 0.5:
            continue  # カットではない
        b1, _ = boundary_jp(oA, oB, jsB - 1.0, jeA + 1.0, 1.0, 0.1)
        b2, sure = boundary_jp(oA, oB, b1 - 0.8, b1 + 0.8, 0.4, 0.02)
        jb = min(max(b2, jsB), jeA)
        A["en_end"] = round(float(jb - oA), 4)
        B["en_start"] = round(float(jb - oB), 4)
        B["jp_start"] = round(float(jb), 4)
        if not sure:
            for z_ in (A, B):
                z_["flag"] = ("・".join(x for x in (z_["flag"], "カットの位置が不確か") if x))
        progress(0.97, "カットの位置を調整しています…")
    segs = [s_ for s_ in segs if s_["en_end"] - s_["en_start"] >= 0.2]

    # ---- 6.8) 日本語のほうが短いとき: 同じBGMを使う別の場所と取り違えていないか、画面の似かたで確かめる
    if j_dur < 0.7 * e_dur and segs and _has_video(en) and _has_video(jp) and len(offs) > 1:
        progress(0.98, "画面の似かたで、取り違えがないか確かめています…")
        for sg_ in segs:
            if sg_["jp_end"] is not None:
                continue
            dur_ = sg_["en_end"] - sg_["en_start"]
            own = sg_["jp_start"] - sg_["en_start"]
            try:
                r_ = _pick_offset_by_video(en, jp, sg_["jp_start"], dur_, offs, offs_z, own, e_dur)
            except Exception:  # noqa: BLE001
                r_ = None
            if not r_:
                continue
            bo, bv, ov, allr = r_
            if abs(bo - own) > 0.3 and bv >= ov + 0.12 and bv >= 0.35:
                ns = sg_["jp_start"] - bo
                if ns >= 0 and ns + dur_ <= e_dur + 0.05:
                    sg_["en_start"], sg_["en_end"] = round(float(ns), 4), round(float(ns + dur_), 4)
                    sg_["flag"] = "・".join(x for x in (sg_["flag"], "画面の似かたで、音が似た別の場所から選び直しました") if x)
                    continue
            others = [o_ for o_, v_ in allr if abs(o_ - own) > 0.3 and v_ >= ov - 0.08 and v_ >= 0.3]
            if others:
                where = "、".join(_fmt_t(sg_["jp_start"] - o_) for o_ in others[:2])
                sg_["flag"] = "・".join(x for x in (sg_["flag"], f"似た場所が他にもあります(英語版 {where})") if x)

    _recheck_wide(segs, esl, jsl, fs, rms_thr)
    _bridge_same_scene(segs)
    _trim_to_en_silence(segs, esl, jsl, rms_thr, jthr)
    _splice_at_quiet(segs, jsl, jthr, esl=esl, en_thr=rms_thr)
    if stretch_gaps:       # 音+映像のときは、2つの結果を合わせたあとで行う
        _stretch_small_gaps(segs, jsl, jthr)

    unused = []
    prev_end = jo
    for s in segs:
        js = s["jp_start"]
        je = s["jp_end"] if s["jp_end"] is not None else s["jp_start"] + (s["en_end"] - s["en_start"])
        if js - prev_end > 5.0:
            unused.append((prev_end, js))
        prev_end = max(prev_end, je)
    if jo + j_dur - prev_end > 5.0:
        unused.append((prev_end, jo + j_dur))
    progress(1.0, "完了")
    return segs, {"ok": True, "unused_jp": unused, "msg": ""}


# ------------------------------------------------------------------ 映像で合わせる(かんたん用)
def _content_box(path):
    """画面の中身がある範囲(上下左右の黒帯を除いた範囲)を調べる。戻り値: (幅, 高さ, x, y) / 分からなければ None。"""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                           capture_output=True, **NOWIN)
        d = float(r.stdout.decode(errors="ignore").strip() or 0)
    except Exception:  # noqa: BLE001
        d = 0.0
    box = None
    for f in (0.12, 0.3, 0.5, 0.7, 0.88):
        r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", f"{d * f:.2f}", "-t", "3", "-i", path, "-an", "-sn",
                            "-vf", "cropdetect=24:2:0", "-f", "null", "-"], capture_output=True, **NOWIN)
        for w, h, x, y in re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", r.stderr.decode(errors="ignore")):
            w, h, x, y = int(w), int(h), int(x), int(y)
            if w < 16 or h < 16:
                continue
            box = [x, y, x + w, y + h] if box is None else [min(box[0], x), min(box[1], y), max(box[2], x + w), max(box[3], y + h)]
    if box is None:
        return None
    return box[2] - box[0], box[3] - box[1], box[0], box[1]


def _thumbs_box(path, fps, box, ss=0.0, dur=None):
    """_thumbs_fps と同じだが、黒帯を除いた範囲(box)だけを見る。"""
    W, H = 48, 36
    cr = f"crop={box[0]}:{box[1]}:{box[2]}:{box[3]}," if box else ""
    vf, out = f"fps={fps},{cr}scale={W}:{H},format=gray", ["-f", "rawvideo", "-"]
    r = None
    if dur is None:      # 全体を読むときは、使えればGPUで速くする
        r = subprocess.run(video_read_cmd(path, ss, dur, vf, out, pre=["-hwaccel", "auto"]), capture_output=True, **NOWIN)
    if r is None or r.returncode != 0 or len(r.stdout) < W * H:     # GPUで読めなかった・途中で止まったときは、ふつうに読み直す
        r = subprocess.run(video_read_cmd(path, ss, dur, vf, out), capture_output=True, **NOWIN)
    n = len(r.stdout) // (W * H)
    a = np.frombuffer(r.stdout[: n * W * H], np.uint8).reshape(n, W * H).astype(np.float32)
    sd = a.std(1)
    ok = sd >= 4.0
    return (a - a.mean(1, keepdims=True)) / np.where(ok, sd, 1.0)[:, None], ok


def _fit_offsets(samples):
    """[(英語版の時刻, 時間差)] から、時間差を「一定」または「少しずつ変わる(直線)」として求める。
    戻り値: (a, b, 合った数)  時間差 = a + b×時刻 / 決められなければ None。"""
    if not samples:
        return None
    t = np.array([s[0] for s in samples], float)
    o = np.array([s[1] for s in samples], float)
    med = float(np.median(o))
    inl = np.abs(o - med) <= 0.05
    if inl.sum() >= 2 and inl.mean() >= 0.6:
        return float(o[inl].mean()), 0.0, int(inl.sum())
    sl = [(o[j] - o[i]) / (t[j] - t[i]) for i in range(len(t)) for j in range(i + 1, len(t)) if t[j] - t[i] > 5.0]
    if len(sl) >= 3:
        b = float(np.median(sl))
        a = float(np.median(o - b * t))
        inl = np.abs(o - a - b * t) <= 0.05
        if inl.sum() >= 3 and inl.mean() >= 0.6 and abs(b) < 0.03:
            return a, b, int(inl.sum())
    return None


def _offset_groups(smp, zs, WL, merge=True):
    """音で測った [(英語版の時刻, 時間差)] を、時間差がそろっている(またはゆっくり動く)ひと続きごとに分ける。
    1つだけ外れた値は捨て、2つ続けて新しい値になったら、そこから別のまとまりにする。
    戻り値: [{"t_first","t_last","a","b","n","z"}]  時間差 = a + b×時刻"""
    groups, cur, pend = [], None, None
    for i, (t, o) in enumerate(smp):
        if cur is not None and abs(o - float(np.median([smp[k][1] for k in cur[-3:]]))) <= 0.05:
            cur.append(i)
            pend = None
        elif pend is not None and abs(o - smp[pend][1]) <= 0.05:
            cur = [pend, i]
            groups.append(cur)
            pend = None
        else:
            pend = i
    def line(g):
        t = np.array([smp[k][0] for k in g])
        o = np.array([smp[k][1] for k in g])
        b = 0.0
        if t[-1] - t[0] > 20.0 and float(o.max() - o.min()) > 0.04:
            sl = [(o[j] - o[i]) / (t[j] - t[i]) for i in range(len(t)) for j in range(i + 1, min(i + 12, len(t))) if t[j] - t[i] > 5.0]
            if sl:
                b = float(np.median(sl))
        a = float(np.median(o - b * t))
        return a, b, float(np.abs(o - a - b * t).max())
    # 少しずつ動いているだけ(速さがわずかに違う)なら、ひと続きに戻す
    mg = []
    for g in groups:
        if mg and merge:
            a, b, r = line(mg[-1] + g)
            if r <= 0.06 and abs(b) < 0.03:
                mg[-1] = mg[-1] + g
                continue
        mg.append(list(g))
    out = []
    for g in mg:
        a, b, _r = line(g)
        out.append({"t_first": float(smp[g[0]][0]), "t_last": float(smp[g[-1]][0]), "a": a, "b": b, "n": len(g),
                    "z": float(np.median([zs[k] for k in g]))})
    return out


def video_align(en, jp, progress=lambda f, m: None, ctx=None, stretch_gaps=True):
    """auto_align の映像版。画面の似かたで、英語版の各時刻に当たる日本語録画の時刻を見つける(音が違いすぎて合わないとき用)。
    大まかな位置は画面で決め、細かい位置は音で合わせ直す(音で決められない所は画面で1コマ単位に合わせる)。
    戻り値は auto_align と同じ (segs, info)。"""
    if not (_has_video(en) and _has_video(jp)):
        return [], {"ok": False, "unused_jp": [], "msg": "映像で合わせるには、英語版と日本語の録画の両方に映像が必要です。"}

    def dec(m):
        x = m.x
        n = len(x) // 2 * 2
        return x[:n].reshape(-1, 2).mean(1).astype(np.float64)
    fs = SR / 2
    ex, jx = dec(en), dec(jp)
    eo, jo = en.a_origin, jp.a_origin
    j_dur = len(jx) / fs

    def _sl(x, o0, t, L):
        i = int(round((t - o0) * fs))
        n = int(round(L * fs))
        out = np.zeros(n)
        a, b = max(i, 0), min(i + n, len(x))
        if b > a:
            out[a - i: b - i] = x[a:b]
        return out

    def esl(t, L):
        return _sl(ex, eo, t, L)

    def jsl(t, L):
        return _sl(jx, jo, t, L)

    def _thr(x):
        h = int(fs)
        n = len(x) // h
        r = np.sqrt((x[: n * h].reshape(n, h) ** 2).mean(1)) if n else np.array([0.0])
        return max(0.1 * float(np.percentile(r, 75)), 1e-4)
    rms_thr, jthr = _thr(ex), _thr(jx)

    # ---- 1) 両方の画面を小さくして読む(黒帯は除く)
    progress(0.02, "画面を読み込んでいます(英語版)…")
    F = 2 if max(en.end, jp.end) <= 45 * 60 else 1
    be, bj = _content_box(en.path), _content_box(jp.path)
    EX, eok = _thumbs_box(en.path, F, be)
    progress(0.30, "画面を読み込んでいます(日本語の録画)…")
    JX, jok = _thumbs_box(jp.path, F, bj)
    Te, Tj = len(EX), len(JX)
    if Te < 6 * F or Tj < 6 * F:
        return [], {"ok": False, "unused_jp": [], "msg": "映像を読み込めませんでした。"}
    progress(0.58, "画面を見比べています…")
    S = EX @ JX.T / EX.shape[1]
    S[~eok, :] = 0.0
    S[:, ~jok] = 0.0
    if ctx is not None:
        ctx.update({"S": S, "F": F, "eok": eok, "jok": jok, "trim": (esl, jsl, rms_thr, jthr), "fs": fs})

    # ---- 2) ありそうな時間差(コマ数)を集める
    votes = {}
    top = np.argsort(-S, axis=1)[:, :2]
    for i in range(Te):
        for j in top[i]:
            if S[i, j] >= 0.5:
                votes[int(j) - i] = votes.get(int(j) - i, 0) + 1
    sm = {d: votes.get(d - 1, 0) + c + votes.get(d + 1, 0) for d, c in votes.items()}
    good = sorted((d for d, c in sm.items() if c >= max(3, 2 * F)), key=lambda d: -sm[d])[:80]
    ds = sorted({d + k for d in good for k in (-1, 0, 1)})
    if not ds:
        return [], {"ok": False, "unused_jp": [], "msg": "画面の似ている所が見つかりませんでした。別の作品か、画面の作りが大きく違うようです。"}
    K = len(ds)
    # 各時間差での似かた(前後1秒でならす)
    EM = np.zeros((K, Te), np.float32)
    ii = np.arange(Te)
    ker = np.ones(2 * F + 1) / (2 * F + 1)
    for k, d in enumerate(ds):
        jj = ii + d
        okk = (jj >= 0) & (jj < Tj)
        v = np.zeros(Te, np.float32)
        v[okk] = S[ii[okk], jj[okk]]
        use = np.zeros(Te, np.float32)
        use[okk] = (eok[ii[okk]] & jok[jj[okk]]).astype(np.float32)
        den = np.convolve(use, ker, "same")       # 暗い画面などは数えずに平均する
        EM[k] = np.where(use > 0, np.convolve(v, ker, "same") / np.maximum(den, 1e-6), 0.0)
    NONE = 0.45
    em_none = np.where(eok, NONE, 0.0).astype(np.float32)
    adj = [[k2 for k2 in (k - 1, k + 1) if 0 <= k2 < K and abs(ds[k2] - ds[k]) == 1] for k in range(K)]
    C_ADJ, C_JMP, C_NONE = 0.6, 3.0 * F / 2 + 1.5, 1.5
    dp = np.concatenate([EM[:, 0], [em_none[0]]]).astype(np.float64)
    bk = np.zeros((Te, K + 1), np.int32)
    for i in range(1, Te):
        bst = int(dp[:K].argmax())
        nd = np.empty(K + 1)
        for k in range(K):
            c, p = dp[k], k
            for k2 in adj[k]:
                if dp[k2] - C_ADJ > c:
                    c, p = dp[k2] - C_ADJ, k2
            if dp[bst] - C_JMP > c:
                c, p = dp[bst] - C_JMP, bst
            if dp[K] - C_NONE > c:
                c, p = dp[K] - C_NONE, K
            nd[k] = c + EM[k, i]
            bk[i, k] = p
        c, p = dp[K], K
        if dp[bst] - C_NONE > c:
            c, p = dp[bst] - C_NONE, bst
        nd[K] = c + em_none[i]
        bk[i, K] = p
        dp = nd
        if i % 500 == 0:
            progress(0.58 + 0.12 * i / Te, "画面を見比べています…")
    st = np.zeros(Te, np.int32)
    st[-1] = int(dp.argmax())
    for i in range(Te - 1, 0, -1):
        st[i - 1] = bk[i, st[i]]

    # ---- 3) ひと続きの区間にまとめる(時間差が1コマずつ動くのは、わずかな速さの違いとして同じ区間にする)
    chains = []
    for i in range(Te):
        k = int(st[i])
        if k == K:
            continue
        if chains and chains[-1]["i1"] == i - 1 and abs(ds[k] - chains[-1]["d1"]) <= 1:
            chains[-1]["i1"], chains[-1]["d1"] = i, ds[k]
            chains[-1]["dd"].append(ds[k])
        else:
            chains.append({"i0": i, "i1": i, "d1": ds[k], "dd": [ds[k]]})
    chains = [c for c in chains if c["i1"] - c["i0"] + 1 >= 3 * F]
    if not chains:
        return [], {"ok": False, "unused_jp": [], "msg": "画面の合う所が見つかりませんでした。"}

    def raw(i, d):
        j = i + d
        return float(S[i, j]) if 0 <= j < Tj else 0.0
    def dark_run(a, b):   # a〜b のコマに、暗い画面が2秒以上続く所(場面の大きな切れ目)があるか
        n_ = 0
        for i_ in range(max(a, 0), min(b, Te)):
            n_ = 0 if eok[i_] else n_ + 1
            if n_ >= 2 * F:
                return True
        return False
    # 端を、ならす前の似かたで決め直す: 合っていない・暗いコマは端から外し、少し先(6秒以内)にまた合うコマがあればそこまで延ばす
    for c in chains:
        while c["i1"] - c["i0"] > 2 * F and raw(c["i1"], c["dd"][-1]) < 0.4:
            c["i1"] -= 1
            c["dd"].pop()
        while c["i1"] - c["i0"] > 2 * F and raw(c["i0"], c["dd"][0]) < 0.4:
            c["i0"] += 1
            c["dd"].pop(0)
    for q, c in enumerate(chains):
        lim = chains[q + 1]["i0"] if q + 1 < len(chains) else Te
        i, last = c["i1"] + 1, c["i1"]
        while i < lim and i - last <= 6 * F:
            if raw(i, c["dd"][-1]) >= 0.55 and not dark_run(last + 1, i):
                last = i
            i += 1
        c["dd"] += [c["dd"][-1]] * (last - c["i1"])
        c["i1"] = last
        lim = chains[q - 1]["i1"] if q else -1
        i, last = c["i0"] - 1, c["i0"]
        while i > lim and last - i <= 6 * F:
            if raw(i, c["dd"][0]) >= 0.55 and not dark_run(i + 1, last):
                last = i
            i -= 1
        c["dd"] = [c["dd"][0]] * (c["i0"] - last) + c["dd"]
        c["i0"] = last
    # 暗い画面や止め絵ばかりで、はっきり合ったコマが少ない(3秒ぶん未満)区間は信用しない
    chains = [c for c in chains
              if sum(1 for k_, i_ in enumerate(range(c["i0"], c["i1"] + 1)) if eok[i_] and raw(i_, c["dd"][k_]) >= 0.5) >= 3 * F]
    if not chains:
        return [], {"ok": False, "unused_jp": [], "msg": "画面の合う所が見つかりませんでした。"}
    # 同じ時間差で、間が短い(6秒以内)区間はつなぐ(日本語版だけ題名の画面が違う、など)
    mg = [chains[0]]
    for c in chains[1:]:
        p_ = mg[-1]
        if abs(c["dd"][0] - p_["dd"][-1]) <= 1 and c["i0"] - p_["i1"] <= 6 * F and not dark_run(p_["i1"] + 1, c["i0"]):
            p_["dd"] += [p_["dd"][-1]] * (c["i0"] - p_["i1"] - 1) + c["dd"]
            p_["i1"] = c["i1"]
        else:
            mg.append(c)
    chains = mg
    # 間が暗い画面だけ(場面の切れ目)なら、真ん中で分け合う(音の出入りは、あとで英語の無音に合わせて詰める)
    for p_, c in zip(chains, chains[1:]):
        g0, g1 = p_["i1"] + 1, c["i0"]
        if g1 > g0 and g1 - g0 <= 4 * F and not eok[g0:g1].any():
            mid = (g0 + g1) // 2
            p_["dd"] += [p_["dd"][-1]] * (mid - g0)
            p_["i1"] = mid - 1
            c["dd"] = [c["dd"][0]] * (g1 - mid) + c["dd"]
            c["i0"] = mid
    # 最後の区間のあとが暗い画面だけなら、英語版の終わりまで延ばす(先頭も同じ)
    c = chains[-1]
    if c["i1"] + 1 < Te and Te - c["i1"] - 1 <= 6 * F and not eok[c["i1"] + 1:].any():
        c["dd"] += [c["dd"][-1]] * (Te - 1 - c["i1"])
        c["i1"] = Te - 1
    c = chains[0]
    if 0 < c["i0"] <= 6 * F:     # 始まりは、ロゴや題名の画面が違っていても音はつながっていることが多いので、頭まで延ばす
        c["dd"] = [c["dd"][0]] * c["i0"] + c["dd"]
        c["i0"] = 0

    # ---- 4) 細かい位置を決める(まず音。音で決められなければ画面で1コマ単位)
    WL, RAD = 5.0, 0.9
    segs = []
    for q, c in enumerate(chains):
        progress(0.72 + 0.26 * q / len(chains), "細かい位置を合わせています…")
        e0, e1 = c["i0"] / F, min((c["i1"] + 1) / F, en.end)
        dd = c["dd"]

        def coarse(t, c=c, dd=dd):
            return dd[int(min(max(round(t * F) - c["i0"], 0), len(dd) - 1))] / F
        n_w = int(min(500, max(2, (e1 - e0) // 3)))
        smp, zs = [], []
        for t in np.linspace(e0, max(e0, e1 - WL), n_w):
            a = esl(t, WL)
            if float(np.sqrt((a ** 2).mean())) < rms_thr:
                continue
            o = coarse(t + WL / 2)
            b = jsl(t + o - RAD, WL + 2 * RAD)
            if np.abs(b).max() < 1e-6:
                continue
            k_, z_ = _best_peak(a - a.mean(), b, fs)
            lag = -RAD + k_ / fs
            if z_ >= 6.0 and abs(lag) < RAD - 0.05:
                smp.append((float(t), o + lag))
                zs.append(z_)
        def emit(x0, x1, fit, flag):
            a_, b_, n_ = fit
            o0, o1 = a_ + b_ * x0, a_ + b_ * x1
            const = abs(o1 - o0) < 0.04
            if const:
                o0 = o1 = a_ + b_ * (x0 + x1) / 2
            js = x0 + o0
            if js < jo:                       # 日本語の録画が始まる前には当てない
                x0, js = x0 + (jo - js), jo
            segs.append({"en_start": round(float(x0), 4), "en_end": round(float(x1), 4), "jp_start": round(float(js), 4),
                         "jp_end": None if const else round(float(x1 + o1), 4), "fit": "stretch", "note": "自動(映像)",
                         "lag": "", "conf": float(n_), "flag": flag})

        def ncc(t, o):
            a = esl(t, 1.0)
            b = jsl(t + o - 0.02, 1.04)
            a = a - a.mean()
            na = float(np.linalg.norm(a))
            if na < rms_thr * np.sqrt(len(a)):
                return None
            cc = np.correlate(b, a, "valid")
            e2 = np.convolve(b ** 2, np.ones(len(a)), "valid")
            return float((cc / (na * np.sqrt(np.maximum(e2, 1e-12)))).max())

        def switch_point(g1, g2):   # 時間差が変わる所を、音がどちらの時間差に合うかで決める
            ts = np.arange(g1["t_last"], max(g1["t_last"] + 0.25, g2["t_first"] + WL - 1.0), 0.25)
            pf = []
            for t in ts:
                c1, c2 = ncc(t, g1["a"] + g1["b"] * t), ncc(t, g2["a"] + g2["b"] * t)
                pf.append(0.0 if c1 is None or c2 is None else c1 - c2)
            pf = np.array(pf)
            if not len(pf) or np.abs(pf).max() < 0.05:
                return float((g1["t_last"] + WL / 2 + g2["t_first"] + WL / 2) / 2)
            sc = [pf[:k].sum() - pf[k:].sum() for k in range(len(pf) + 1)]
            k = int(np.argmax(sc))
            return float(ts[k] if k < len(ts) else ts[-1] + 0.25)

        groups = _offset_groups(smp, zs, WL)
        if groups:      # 音で細かい位置が決まった(途中で時間差が変わる所は、そこで区切る)
            bnd = [e0] + [min(max(switch_point(g1, g2), e0), e1) for g1, g2 in zip(groups, groups[1:])] + [e1]
            for g, x0, x1 in zip(groups, bnd, bnd[1:]):
                if x1 - x0 >= 0.5:
                    emit(x0, x1, (g["a"], g["b"], g["n"]), "一致度が低め" if g["z"] < 9.0 else "")
            continue
        fit, flag = None, ""
        if len(smp) == 1 and zs[0] >= 12.0:
            fit = (smp[0][1], 0.0, 1)
        if fit is None:
            # 画面で合わせる: 動きのある所を選んで、日本語側を細かく(1/30秒)見る
            idx = np.arange(c["i0"], c["i1"])
            mv = np.array([1.0 - float(EX[i] @ EX[i + 1]) / EX.shape[1] if eok[i] and eok[i + 1] else 0.0 for i in idx])
            pick = []
            for i in idx[np.argsort(-mv)]:
                if mv[i - c["i0"]] < 0.05 or len(pick) >= 10:
                    break
                if all(abs(i - p) >= 2 * F for p in pick):
                    pick.append(int(i))
            vs = []
            for i in pick:
                t = (i + 0.5) / F          # コマの切り替わる所の近く
                o = coarse(t)
                x, xo = _thumbs_box(en.path, 30, be, max(0.0, t + en.voff), 0.02)
                if len(x) < 1 or not xo[0]:
                    continue
                ssj = t + o - RAD + jp.voff
                if ssj < 0:
                    continue
                Y, yo = _thumbs_box(jp.path, 30, bj, ssj, 2 * RAD)
                if len(Y) < 10:
                    continue
                sc = Y @ x[0] / len(x[0])
                sc[~yo] = 0.0
                mx = float(sc.max())
                if mx < 0.6:
                    continue
                w = np.nonzero(sc >= mx - 0.015)[0]
                if w.max() - w.min() > 6:    # 同じ画面が長く続く所は使えない
                    continue
                vs.append((float(t), o - RAD + float(w.mean()) / 30.0))
            if vs:
                ov = float(np.median([v[1] for v in vs]))
                near = [o_ for (_t, o_) in smp if abs(o_ - ov) <= 0.1]
                if near:      # 画面で決めた位置の近くに、弱いながら音の一致がある → 音の位置を使う
                    fit = (float(np.median(near)), 0.0, len(near))
                    flag = "一致度が低め"
                else:
                    fit = (ov, 0.0, len(vs))
                    flag = "映像で合わせました(音では確かめられず)"
            else:
                fit = (float(np.median(dd)) / F, 0.0, 0)
                flag = "映像でおおまかに合わせただけです(手動で直してください)"
        emit(e0, e1, fit, flag)
    segs = [s for s in segs if s["en_end"] - s["en_start"] >= 1.0]
    # 日本語側が前の区間と重ならないようにする
    for p, s in zip(segs, segs[1:]):
        pe = p["jp_end"] if p["jp_end"] is not None else p["jp_start"] + (p["en_end"] - p["en_start"])
        if s["jp_start"] < pe and s["jp_start"] > p["jp_start"]:
            cut = pe - s["jp_start"]
            if cut < p["en_end"] - p["en_start"] - 1.0:
                p["en_end"] = round(p["en_end"] - cut, 4)
                if p["jp_end"] is not None:
                    p["jp_end"] = round(p["jp_end"] - cut, 4)
    _trim_to_en_silence(segs, esl, jsl, rms_thr, jthr, min_tail=0.1)
    _splice_at_quiet(segs, jsl, jthr, esl=esl, en_thr=rms_thr)
    if stretch_gaps:       # 音+映像のときは、2つの結果を合わせたあとで行う
        _stretch_small_gaps(segs, jsl, jthr)
    unused = []
    prev_end = jo
    for s in segs:
        js = s["jp_start"]
        je = s["jp_end"] if s["jp_end"] is not None else s["jp_start"] + (s["en_end"] - s["en_start"])
        if js - prev_end > 5.0:
            unused.append((prev_end, js))
        prev_end = max(prev_end, je)
    if jo + j_dur - prev_end > 5.0:
        unused.append((prev_end, jo + j_dur))
    progress(1.0, "完了")
    return segs, {"ok": True, "unused_jp": unused, "msg": ""}


def _bridge_same_scene(segs, max_gap=60.0, tol=0.15):
    """となり合う区間の間が、英語側と日本語側で同じ長さだけ空いている所をつなぐ(note が "A"=音 / "V"=映像 の段階で呼ぶ)。
    間の長さが同じ = CM やカットではなく、同じ場面が続いている。音で測れなかっただけ(声だけの場面など)なので、空けたままにすると
    そこが無音になる。音で決めた区間(時間差が一定)のほうを延ばし、映像だけで決めた短い区間は、それに置きかえる。"""
    def je(g):
        return g["jp_end"] if g["jp_end"] is not None else g["jp_start"] + (g["en_end"] - g["en_start"])

    def mark(g):
        if "声だけの場面を推定" not in g.get("flag", ""):
            g["flag"] = "・".join(x for x in (g.get("flag", ""), "声だけの場面を推定") if x)
    out = []
    for g in segs:
        p = out[-1] if out else None
        if p is not None:
            g_en, g_jp = g["en_start"] - p["en_end"], g["jp_start"] - je(p)
            if 0.5 <= g_en <= max_gap and abs(g_en - g_jp) <= tol:
                if g["jp_end"] is None and (p["jp_end"] is not None or p.get("note") == "V"):
                    # 後ろが音で決めた区間 → 後ろを手前へ延ばす。前が映像だけの区間なら、それごと置きかえる
                    lim = je(out[-2]) if len(out) >= 2 else None
                    to = p["en_start"] if p.get("note") == "V" else p["en_end"]
                    if to == p["en_start"] and lim is not None and g["jp_start"] - (g["en_start"] - to) < lim - 1e-3:
                        to = p["en_end"]
                    if to == p["en_start"]:
                        out.pop()
                    g = dict(g, jp_start=round(g["jp_start"] - (g["en_start"] - to), 4), en_start=to)
                    g.pop("trim_s", None)
                    mark(g)
                elif p["jp_end"] is None:
                    p["en_end"] = g["en_start"]          # 前が音で決めた区間 → 前を先へ延ばす
                    p.pop("trim_e", None)
                    mark(p)
        out.append(g)
    segs[:] = out


def combined_align(en, jp, progress=lambda f, m: None):
    """音(auto_align)と映像(video_align)の両方で合わせ、場所ごとに確かなほうを採る。
    ・両方が同じ答え → 音の結果(細かい位置が正確)   ・片方しか見つけていない → その結果
    ・答えが違う → 画面がはっきり合っているほう(差が小さければ音)。違っていた所は「要確認」にする。"""
    A, ia = auto_align(en, jp, lambda f, m: progress(0.35 * f, "(1/2 音) " + m), stretch_gaps=False)
    ctx = {}
    V, iv = video_align(en, jp, lambda f, m: progress(0.35 + 0.6 * f, "(2/2 映像) " + m), ctx, stretch_gaps=False)
    if not iv["ok"] or not V:
        if ia["ok"] and A:
            for s in A:
                s["flag"] = "・".join(x for x in (s["flag"], "映像では確かめられず") if x)
        return A, ia
    if not ia["ok"] or not A:
        return V, iv
    S, F, eok, jok = ctx["S"], ctx["F"], ctx["eok"], ctx["jok"]

    def fn(s):    # 区間 → 時間差の式 (基準の時刻, そこでの時間差, 傾き)
        d = s["en_end"] - s["en_start"]
        r = 0.0 if s["jp_end"] is None or d <= 0 else (s["jp_end"] - s["jp_start"]) / d - 1.0
        return s["en_start"], s["jp_start"] - s["en_start"], r

    def off(f, t):
        return f[1] + f[2] * (t - f[0])

    def vscore(a, b, f):
        sc = []
        for i in range(int(np.ceil(a * F)), int(b * F) + 1):
            j = int(round(i + off(f, i / F) * F))
            if 0 <= i < S.shape[0] and 0 <= j < S.shape[1] and eok[i] and jok[j]:
                sc.append(float(S[i, j]))
        return float(np.mean(sc)) if len(sc) >= 2 else None

    ex_ = en.x.astype(np.float64)
    h_ = int(SR)
    n_ = len(ex_) // h_
    r_ = np.sqrt((ex_[: n_ * h_].reshape(n_, h_) ** 2).mean(1)) if n_ else np.array([0.0])
    q_thr = max(0.1 * float(np.percentile(r_, 75)), 1e-4)

    def en_quiet(a, b):    # 英語版のこの範囲が、ほぼ無音か(0.5秒ごとに見て、音のある所が2割未満)
        i0, i1 = int((a - en.a_origin) * SR), int((b - en.a_origin) * SR)
        x = ex_[max(i0, 0): max(i1, 0)]
        w = int(SR / 2)
        k = len(x) // w
        if k == 0:
            return True
        rr = np.sqrt((x[: k * w].reshape(k, w) ** 2).mean(1))
        return float((rr >= q_thr).mean()) < 0.2

    def cover(L, t):
        for q, s in enumerate(L):
            if s["en_start"] - 1e-6 <= t < s["en_end"] - 1e-6:
                return q
        return None
    cuts = sorted({round(x, 4) for s in A + V for x in (s["en_start"], s["en_end"])})
    pieces = []
    for a, b in zip(cuts, cuts[1:]):
        if b - a < 1e-3:
            continue
        mid = (a + b) / 2
        qa, qv = cover(A, mid), cover(V, mid)
        if qa is None and qv is None:
            continue
        fa = fn(A[qa]) if qa is not None else None
        fv = fn(V[qv]) if qv is not None else None
        if fv is None:
            v = vscore(a, b, fa)
            pieces.append({"a": a, "b": b, "f": fa, "id": ("A", qa), "flag": "映像が合いません" if (v is not None and v < 0.3 and b - a >= 2.0) else ""})
        elif fa is None:
            # 音では見つからなかった所。英語版が無音(日本語の音を入れる必要がない)か、画面がはっきり合っていなければ使わない
            v = vscore(a, b, fv)
            if en_quiet(a, b) or v is None or v < 0.5:
                continue
            pieces.append({"a": a, "b": b, "f": fv, "id": ("V", qv), "flag": "音では見つからず、映像で合わせました"})
        elif abs(off(fa, mid) - off(fv, mid)) <= 0.12:
            v = vscore(a, b, fa)
            pieces.append({"a": a, "b": b, "f": fa, "id": ("A", qa), "flag": "", "ok": v is not None and v >= 0.55})
        else:
            va, vv = vscore(a, b, fa), vscore(a, b, fv)
            if vv is not None and (va is None or vv - va >= 0.15):
                pieces.append({"a": a, "b": b, "f": fv, "id": ("V", qv), "flag": "音と映像で違う結果(映像を採用)"})
            else:
                pieces.append({"a": a, "b": b, "f": fa, "id": ("A", qa), "flag": "音と映像で違う結果(音を採用)" if b - a >= 1.0 else ""})
    # 映像だけの所が、隣の音の区間とほぼ同じ時間差なら、音の区間の続きとして扱う(つなぎ目で音が飛ばないように)
    for _ in range(2):
        for p, q in list(zip(pieces, pieces[1:])) + list(zip(pieces[1:], pieces))[::-1]:
            if p["id"][0] == "A" and q["id"][0] == "V" and (abs(p["b"] - q["a"]) < 1e-3 or abs(q["b"] - p["a"]) < 1e-3):
                t = q["a"] if abs(p["b"] - q["a"]) < 1e-3 else q["b"]
                if abs(off(p["f"], t) - off(q["f"], t)) <= 0.12:
                    sa = A[p["id"][1]]
                    if (q["a"] >= sa["en_end"] - 1e-3 and sa.get("trim_e")) or (q["b"] <= sa["en_start"] + 1e-3 and sa.get("trim_s")):
                        q["id"] = ("X", 0)     # 音の方式が、英語の無音に合わせてわざと詰めた所 → 使わない
                        continue
                    q["f"], q["id"] = p["f"], p["id"]
                    if q["flag"].startswith("音では見つからず"):
                        q["flag"] = ""
    pieces = [p for p in pieces if p["id"][0] != "X"]
    segs = []
    for p in pieces:
        src = (A if p["id"][0] == "A" else V)[p["id"][1]]
        if segs and segs[-1]["_id"] == p["id"] and abs(segs[-1]["en_end"] - p["a"]) < 1e-3:
            g = segs[-1]
            g["en_end"] = p["b"]
            g["_flags"].append(p["flag"])
            g["_ok"] += (p["b"] - p["a"]) if p.get("ok") else 0.0
        else:
            segs.append({"en_start": p["a"], "en_end": p["b"], "_id": p["id"], "_f": p["f"], "_flags": [src["flag"], p["flag"]],
                         "_ok": (p["b"] - p["a"]) if p.get("ok") else 0.0,
                         "fit": "stretch", "note": p["id"][0], "lag": "", "conf": src.get("conf", 0.0)})
    out = []
    for g in segs:
        if g["en_end"] - g["en_start"] < 0.5:      # ごく短い切れ端は使わない
            continue
        src = (A if g["_id"][0] == "A" else V)[g["_id"][1]]
        f = g.pop("_f")
        g["jp_start"] = round(g["en_start"] + off(f, g["en_start"]), 4)
        g["jp_end"] = None if abs(f[2]) < 1e-9 else round(g["en_end"] + off(f, g["en_end"]), 4)
        fl = []
        for x in g.pop("_flags"):
            for y in x.split("・"):
                if y and y not in fl:
                    fl.append(y)
        if g.pop("_ok") >= 0.8 * (g["en_end"] - g["en_start"]):   # 映像でも同じ場所だと確かめられた → 音の一致が低いだけなら要確認にしない
            fl = [y for y in fl if y != "一致度が低め"]
        g["flag"] = "・".join(fl)
        if src.get("trim_s") and abs(g["en_start"] - src["en_start"]) < 1e-3:
            g["trim_s"] = True
        if src.get("trim_e") and abs(g["en_end"] - src["en_end"]) < 1e-3:
            g["trim_e"] = True
        g.pop("_id")
        out.append(g)
    # 日本語側が前の区間と重ならないようにする(映像だけで決めた区間のほうを削る。音で決めた区間は削らない)
    keep = []
    for s in out:
        if keep:
            p = keep[-1]
            pe = p["jp_end"] if p["jp_end"] is not None else p["jp_start"] + (p["en_end"] - p["en_start"])
            if p["jp_start"] < s["jp_start"] < pe:
                cut = pe - s["jp_start"]
                if s["note"] == "V" or p["note"] != "V":
                    if s["note"] == "V":
                        if s["en_end"] - s["en_start"] - cut < 1.0:
                            continue                      # 削ると残らない → 使わない
                        s["en_start"] = round(s["en_start"] + cut, 4)
                        s["jp_start"] = round(s["jp_start"] + cut, 4)
                    elif cut < p["en_end"] - p["en_start"] - 1.0:
                        p["en_end"] = round(p["en_end"] - cut, 4)
                        if p["jp_end"] is not None:
                            p["jp_end"] = round(p["jp_end"] - cut, 4)
                else:                                     # 前が映像だけ・後ろが音 → 前を削る
                    if p["en_end"] - p["en_start"] - cut < 1.0:
                        keep.pop()
                    else:
                        p["en_end"] = round(p["en_end"] - cut, 4)
                        if p["jp_end"] is not None:
                            p["jp_end"] = round(p["jp_end"] - cut, 4)
        keep.append(s)
    out = keep
    _bridge_same_scene(out)
    for s in out:
        s["note"] = "自動(音+映像)"
    # 区間の中で時間差が少しだけ変わる所(0.1秒ほどのずれ)を測り直して、そこで分ける
    _recheck_wide(out, ctx["trim"][0], ctx["trim"][1], ctx["fs"], ctx["trim"][2])
    _refine_offsets(out, ctx["trim"][0], ctx["trim"][1], ctx["fs"], ctx["trim"][2])
    _bridge_same_scene(out)      # 時間差を直した結果、前の区間とちょうどつながるようになった所
    _refine_edges(out, ctx["trim"][0], ctx["trim"][1], ctx["fs"], ctx["trim"][2])
    # 区間の組み合わせが変わったので、端が英語の無音に掛かる所(CM前のジングルなど)をもう一度詰める
    _trim_to_en_silence(out, *ctx["trim"])
    _splice_at_quiet(out, ctx["trim"][1], ctx["trim"][3], esl=ctx["trim"][0], en_thr=ctx["trim"][2])
    _stretch_small_gaps(out, ctx["trim"][1], ctx["trim"][3])
    jo, j_end = jp.a_origin, jp.end
    unused, prev_end = [], jo
    for s in out:
        je = s["jp_end"] if s["jp_end"] is not None else s["jp_start"] + (s["en_end"] - s["en_start"])
        if s["jp_start"] - prev_end > 5.0:
            unused.append((prev_end, s["jp_start"]))
        prev_end = max(prev_end, je)
    if j_end - prev_end > 5.0:
        unused.append((prev_end, j_end))
    progress(1.0, "完了")
    return out, {"ok": True, "unused_jp": unused, "msg": ""}


# ------------------------------------------------------------------ 指定 → 区間の計算

def pick_gaps(blacks, sil):
    """黒画面のうち、CMの切れ目とみなすものを選ぶ。
    無音をともなう黒画面は切れ目。無音がなくても0.4秒以上の黒画面は切れ目とする。
    ただし、ほとんどの切れ目に無音がある映像(切れ目を無音にして編集してある)では、
    音が続いたままの短い(1秒未満の)黒画面は、CMの途中の場面転換なので切れ目にしない。"""
    sg, ng = [], []
    for b0, b1 in blacks:
        if any(s0 < b1 + 0.3 and s1 > b0 - 0.3 for s0, s1 in sil):
            sg.append((b0, b1))
        elif b1 - b0 >= 0.4:
            ng.append((b0, b1))
    if len(sg) >= 3 and len(sg) >= 0.8 * (len(sg) + len(ng)):
        ng = [g for g in ng if g[1] - g[0] >= 1.0]
    return sorted(sg + ng)


def split_commercials(path, min_len=4.0):
    """英語版の長い映像を、黒い画面+無音を目印にCM(など)1本ずつに切り分ける。[(開始, 終了)] を返す。"""
    r = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-vf", "blackdetect=d=0.08:pix_th=0.1",
         "-af", "silencedetect=n=-50dB:d=0.15", "-f", "null", "-"],
        capture_output=True, text=True, errors="replace", **NOWIN)
    txt = r.stderr
    blacks = [(float(a), float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", txt)]
    sil, cur = [], None
    for m in re.finditer(r"silence_(start|end): (-?[\d.]+)", txt):
        if m.group(1) == "start":
            cur = float(m.group(2))
        elif cur is not None:
            sil.append((cur, float(m.group(2))))
            cur = None
    if cur is not None:
        sil.append((cur, 1e9))
    dur = 0.0
    m = re.findall(r"Duration: (\d+):(\d+):([\d.]+)", txt)
    if m:
        h, mi, se = m[0]
        dur = int(h) * 3600 + int(mi) * 60 + float(se)
    gaps = pick_gaps(blacks, sil)
    out, t = [], 0.0
    for b0, b1 in gaps:
        if b0 - t >= min_len:
            out.append((t, b0))
        t = max(t, b1)
    if dur - t >= min_len:
        out.append((t, dur))
    return out


def round5(sec):
    """秒数を5秒刻みに四捨五入 (28→30, 12→10, 13→15)。最小5。"""
    return max(5, int(sec / 5.0 + 0.5) * 5)


FIND_ALGO = 22     # 探索の判定方式の世代(変えると、古い探索記録は使わずにやりなおす)
ZZ_PASS = 14.0   # 窓(約10秒)ごとの照合で「一致」とみなす突出度。本物は16以上、誤検出は9以下だった
ZZ_SOLO = 25.0   # 前半/後半の片方しか合わない短いCMは、その窓がこれ以上はっきりしているときだけ採用(誤検出は18以下、本物は39)
ZZ_LAG = 0.15    # 窓の一致位置が全体の位置からずれてよい秒数


def _verify_hit(c, jx, i0, fs):
    """見つけた場所 i0 で、CMを窓(10秒以下は前半/後半、それより長ければ約10秒ずつ)に分けて、窓ごとに音が合うか確かめる。
    戻り値: {"zz": 一番強い窓の突出度, "np": 合った窓の数, "n": 窓の数, "pass": 採用してよいか, "strong": 全体がよく合うか}"""
    L = len(c) / fs
    n = 2 if L <= 10.5 else max(2, int(round(L / 10.0)))
    edges = [int(round(len(c) * q / n)) for q in range(n + 1)]
    npass, zmax = 0, 0.0
    for w in range(n):
        a = c[edges[w]: edges[w + 1]]
        lo = i0 + edges[w] - int(3 * fs)
        b = jx[max(lo, 0): i0 + edges[w + 1] + int(3 * fs)]
        if len(a) < fs or len(b) <= len(a):
            continue
        cc2 = _phat_local(a, b, fs)
        j = int(cc2.argmax())
        zz = float((cc2[j] - cc2.mean()) / (cc2.std() + 1e-9))
        if abs((max(lo, 0) + j) - (i0 + edges[w])) / fs > ZZ_LAG:
            continue
        zmax = max(zmax, zz)
        if zz >= ZZ_PASS:
            npass += 1
    need = 1 if n <= 2 else 2
    ok = npass >= need and not (n <= 2 and npass == 1 and zmax < ZZ_SOLO)
    return {"zz": round(zmax, 1), "np": npass, "n": n, "pass": ok,
            "strong": ok and npass >= max(need, (n + 1) // 2),
            # 音だけでは決めきれない(片方の窓だけ弱く合う)。映像が合えば採用するための候補
            "weak": (not ok) and n <= 2 and npass == 1 and zmax >= ZZ_PASS}


def find_in_recording(cms, jp, progress=lambda f: None, thr=6.5, dropped=None, loose=False, skip=()):
    """cms: [(音声 float32(SR), ...)]。録画(jp, Media)の中から各CMの音と一致する場所を全部探す。
    まずCM全体の相関で候補を広めに拾い(thr)、そのあと窓ごとの照合(_verify_hit)で本物だけを残す。
    戻り値: [[{"t": 録画の時刻(秒), "z": 突出度, "ok": 全体がよく合うか, "zz": 窓の最大, "np": 合った窓, "n": 窓の数}, ...] (cms と同じ順)]"""
    fs = SR / 2

    def dec(x):
        n = len(x) // 2 * 2
        return x[:n].reshape(-1, 2).mean(1).astype(np.float64)
    jx = jp.x.astype(np.float64) if getattr(jp, "sr", SR) == fs else dec(jp.x)
    cx = [dec(c) for c in cms]
    Lmax = max(len(c) for c in cx)
    jx = np.concatenate([jx, np.zeros(Lmax)])  # 録画の最後で切れているCMも探せるように
    N = 1 << int(np.ceil(np.log2(max(Lmax * 2, 1 << 19))))
    hop = N - Lmax
    f = np.fft.rfftfreq(N, 1 / fs)
    band = (f > 250) & (f < fs * 0.48)
    Fc = [None if k in skip else np.conj(np.fft.rfft(c - c.mean(), N)).astype(np.complex64) for k, c in enumerate(cx)]
    res = [[] for _ in cx]
    nchunk = max(1, int(np.ceil(max(len(jx) - Lmax, 1) / hop)))
    for ci in range(nchunk):
        s0 = ci * hop
        seg = jx[s0: s0 + N]
        if len(seg) < 2 * fs:
            break
        Fj = np.fft.rfft(seg - seg.mean(), N)
        for k, c in enumerate(cx):
            if k in skip:
                continue
            L = len(c)
            valid = len(seg) - L + 1
            if valid < 1:
                continue
            G = Fj * Fc[k]
            G = G / (np.abs(G) + 1e-9) * band
            cc = np.fft.irfft(G, N)[:valid]
            mu, sd = float(cc.mean()), float(cc.std()) + 1e-9
            w = cc.copy()
            for _ in range(12):
                i = int(w.argmax())
                z = (w[i] - mu) / sd
                if z < thr:
                    break
                res[k].append({"t": jp.a_origin + (s0 + i) / fs, "z": float(z)})
                w[max(0, i - L): i + L] = -1e9
        progress((ci + 1) / nchunk)
    # 重なった窓で同じ場所が二重に出た分をまとめ、窓ごとの照合で本物だけを残す
    for k, lst in enumerate(res):
        lst.sort(key=lambda d: -d["z"])
        keep = []
        for d in lst:
            if all(abs(d["t"] - e["t"]) > 0.5 for e in keep):
                keep.append(d)
        c = cx[k]
        out = []
        for d in keep:
            if loose:   # 短縮版の探索: 窓ごとの照合は省き、映像で確かめる前提で、ある程度はっきりした山を全部残す
                if d["z"] >= 8.0:
                    d["ok"], d["zz"], d["np"], d["n"], d["weak"] = False, None, None, None, True
                    out.append(d)
                continue
            i0 = int(round((d["t"] - jp.a_origin) * fs))
            v = _verify_hit(c, jx, i0, fs)
            if not v["pass"] and v.get("weak") and d["z"] >= 10:
                d["ok"] = False
                d["zz"], d["np"], d["n"] = v["zz"], v["np"], v["n"]
                d["weak"] = True
                out.append(d)
                continue
            if not v["pass"]:
                if dropped is not None and d["z"] >= 14:  # 後で原因を調べられるように、強く出たのに落としたものを記録する
                    dropped.append({"k": k, "t": round(d["t"], 2), "z": round(d["z"], 1), "zz": v["zz"], "np": v["np"], "n": v["n"]})
                continue
            d["ok"] = v["strong"]
            d["zz"], d["np"], d["n"] = v["zz"], v["np"], v["n"]
            out.append(d)
        out.sort(key=lambda d: d["t"])
        res[k] = out
    return res


VSCAN_SIM = 0.7     # 映像だけで探すとき、画面が「似ている」とみなす基準
VSCAN_WIN = 3.0     # 時間差がこの秒数の範囲に入るものを同じ並びとみなす
SHORT_MIN_L = 35.0   # この秒数以上の長いCMだけ、短縮版・途中で切れた版も探す
EDGE_SIM = 0.5       # 端を伸ばすとき、1コマの画面が「同じ」とみなす似かた


def make_pieces(cl, skip=()):
    """長いCMを約10秒ずつに分けた [(CMの番号, 開始, 終了), …]。短縮版・途中で切れた版を、部分ごとに探すため。"""
    out = []
    for k, (a, b) in enumerate(cl):
        L = b - a
        if L < SHORT_MIN_L or k in skip:
            continue
        n = max(3, int(round(L / 10.0)))
        for q in range(n):
            out.append((k, a + L * q / n, a + L * (q + 1) / n))
    return out


def _same_frame(en, jp, e, j, cache):
    """英語版の e 秒と録画の j 秒の画面が同じか。"""
    if j < 0:
        return False
    ke, kj = ("e", round(e, 2)), ("j", round(j, 2))
    if ke not in cache:
        cache[ke] = _thumb(en, e)
    if kj not in cache:
        cache[kj] = _thumb(jp, j)
    x, y = cache[ke], cache[kj]
    if x is None and y is None:
        return True      # どちらも真っ暗
    if x is None or y is None:
        return False
    return _pair_sim(x, y) >= EDGE_SIM


def _trim_edge_frames(en, jp, r, sides=(0, 1), win=0.5, fps=29.97):
    """区間 r(x0,x1,o)の先頭と末尾を、1コマ単位で整える。端の数コマだけ、直前・直後の別の場面が混ざっていたら、その分だけ削る。"""
    try:
        for side in sides:
            t_en = r["x0"] if side == 0 else r["x1"] - win
            if r["x1"] - r["x0"] < 4 * win:
                return
            EX, eok = _thumbs_fps(en.path, fps, t_en + en.voff, win)
            JX, jok = _thumbs_fps(jp.path, fps, t_en + r["o"] + jp.voff, win)
            n = min(len(EX), len(JX))
            if n < 6:
                continue
            sm = np.where(eok[:n] & jok[:n], (EX[:n] * JX[:n]).sum(1) / EX.shape[1], 0.0)
            if side == 1:
                sm = sm[::-1]
            k = 0
            while k < n - 3 and not (sm[k] >= 0.6 and sm[k + 1] >= 0.5 and sm[k + 2] >= 0.5):
                k += 1
            if k == 0 or k >= n - 3 or sm[:k].max() >= 0.6:
                continue    # 先頭から合っている/合う所が見つからない/途中に合うコマがある(暗転など)は触らない
            d = k / fps
            if side == 0:
                r["x0"] += d
            else:
                r["x1"] -= d
    except Exception:  # noqa: BLE001
        pass


def _edge_fit(en, jp, e, off, dirn, inner, outer, cache):
    """区間の端 e を、画面が合う範囲ぴったりに合わせる。dirn=-1 は先頭の端、+1 は終わりの端。
    端の内側 0.1 秒の画面が合っていれば、outer(英語版の時刻)に向かって合い続ける所まで広げ、
    合っていなければ inner に向かって合う所まで縮める。1秒刻みで進み、最後は0.25秒刻みで詰める。
    off = 録画の時刻 − 英語版の時刻。合う所がなければ None。"""
    def ok(x):
        pr = x - dirn * 0.1
        return _same_frame(en, jp, pr, pr + off, cache)
    if ok(e):
        cur = e
        while (outer - cur) * dirn > 1e-6:
            nxt = cur + dirn * min(1.0, abs(outer - cur))
            if ok(nxt):
                cur = nxt
                continue
            for s_ in (0.75, 0.5, 0.25):
                if s_ < abs(nxt - cur) and ok(cur + dirn * s_):
                    cur += dirn * s_
                    break
            break
        return cur
    cur = e
    while (inner - cur) * -dirn > 1e-6:
        nxt = cur - dirn * min(1.0, abs(inner - cur))
        if ok(nxt):
            for s_ in (0.25, 0.5, 0.75):   # 合わなかった位置と合った位置の間を詰める
                if s_ < abs(nxt - cur) and ok(cur - dirn * s_):
                    return cur - dirn * s_
            return nxt
        cur = nxt
    return None


def _discover_runs(en, jp, a_cm, b_cm, runs, jend, ecache):
    """音で見つかった区間のまわりの録画を、映像だけで調べて、英語版の残りの部分に合う区間を探す。
    英語版を1秒ごと、録画を0.5秒ごとに見比べて似た所を拾い、時間差がそろうものを区間にする。"""
    cov = sorted((r["x0"], r["x1"]) for r in runs)
    gaps, cur = [], a_cm
    for x0, x1 in cov:
        if x0 - cur >= 3.0:
            gaps.append((cur, x0))
        cur = max(cur, x1)
    if b_cm - cur >= 3.0:
        gaps.append((cur, b_cm))
    if not gaps:
        return []
    L = b_cm - a_cm
    lo = max(jp.a_origin, min(r["x0"] + r["o"] for r in runs) - L - 5)
    hi = min(jend, max(r["x1"] + r["o"] for r in runs) + L + 5)
    jt = []
    for jj in np.arange(lo, hi, 0.5):
        th = _thumb(jp, float(jj))
        if th is not None:
            jt.append((float(jj), th))
    if len(jt) < 5:
        return []
    out = []
    for g0, g1 in gaps:
        pts = []
        for e in np.arange(g0 + 0.5, g1, 1.0):
            x = _thumb(en, float(e))
            if x is None:
                continue
            best = max(((_pair_sim(x, th), jj) for jj, th in jt), key=lambda z_: z_[0])
            if best[0] >= 0.8:
                pts.append((float(e), best[1] - float(e)))
        cl_, cur_ = [], []
        for e, o in pts:
            if cur_ and abs(o - cur_[-1][1]) <= 0.8 and e - cur_[-1][0] <= 3.0:
                cur_.append((e, o))
            else:
                if len(cur_) >= 3:
                    cl_.append(cur_)
                cur_ = [(e, o)]
        if len(cur_) >= 3:
            cl_.append(cur_)
        for c_ in cl_:
            o0 = float(np.median([o for _e, o in c_]))
            probes = [e for e, _o in c_][:: max(1, len(c_) // 3)][:3]

            def score(o):
                sc = []
                for e in probes:
                    x, y = _thumb(en, e), _thumb(jp, e + o)
                    if x is not None and y is not None:
                        sc.append(_pair_sim(x, y))
                return float(np.mean(sc)) if sc else -1.0
            bo = max((o0 + d_ for d_ in np.arange(-0.6, 0.61, 0.1)), key=score)
            bo = max((bo + d_ for d_ in np.arange(-0.1, 0.101, 1 / 30)), key=score)
            out.append({"o": float(bo), "e0": c_[0][0] - 0.5, "e1": c_[-1][0] + 0.5, "n": 1, "z": 0.0, "vid": True})
    return out


def scan_jp_thumbs(path, stop=None):
    """録画全体を、1秒に1コマ(キーフレームだけを読むので速い)の小さな白黒画像にして返す。
    戻り値: (正規化した画像 (N, 1728) float32, 使える画像か (N,) bool)。止められたら None。"""
    W, H = 48, 36
    # キーフレームが約3秒以内ごとにある録画だけ、キーフレームだけ読んで速くする(間隔が長いと、1秒ごとの画面が取れない)
    fast = False
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-skip_frame", "nokey", "-select_streams", "v:0", "-read_intervals", "0%120",
                            "-show_entries", "frame=pts_time", "-of", "csv=p=0", path], capture_output=True, timeout=120, **NOWIN)
        fast = len([x for x in r.stdout.decode(errors="ignore").split() if x.strip()]) >= 40
    except Exception:  # noqa: BLE001
        pass
    pre_ = ["-skip_frame", "nokey"] if fast else ["-hwaccel", "auto"]
    p = subprocess.Popen(["ffmpeg", "-v", "error", *pre_, "-i", path, "-an", "-sn",
                          "-vf", f"fps=1,scale={W}:{H},format=gray", "-f", "rawvideo", "-"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **NOWIN)
    chunks = []
    try:
        while True:
            b = p.stdout.read(W * H * 600)
            if not b:
                break
            chunks.append(b)
            if stop is not None and stop.is_set():
                p.kill()
                return None
    finally:
        p.stdout.close()
        p.wait()
    raw = b"".join(chunks)
    n = len(raw) // (W * H)
    if n < 10:
        return None
    a = np.frombuffer(raw[: n * W * H], np.uint8).reshape(n, W * H).astype(np.float32)
    sd = a.std(1)
    ok = sd >= 4.0
    X = (a - a.mean(1, keepdims=True)) / np.where(ok, sd, 1.0)[:, None]
    return X, ok, fast


def en_probes(en, cl, skip=()):
    """長いCMごとに、3秒おきの画面(小さな白黒画像)を取っておく。戻り値: {CM番号: [(英語版の時刻, 画像), …]}"""
    out = {}
    for k, (a, b) in enumerate(cl):
        if b - a < SHORT_MIN_L or k in skip:
            continue
        pr = []
        for e in np.arange(a + 1.5, b - 1.0, 3.0):
            x = _thumb(en, float(e))
            if x is not None:
                pr.append((float(e), x.reshape(-1)))
        if len(pr) >= 5:
            out[k] = pr
    return out


def video_scan_hits(en, jp, probes, th, max_anchor=8, diag=None):
    """録画の画面を1秒ごとに見て、英語版の長いCMの画面とよく似た所が、時間差そろって並んでいる場所を探す(音が合わない版用)。
    戻り値: {CM番号: [{"t","e","l","z"}, …]}  t=録画の時刻、e=英語版の開始、l=長さ"""
    X, ok = th[0], th[1]
    idx = np.where(ok)[0]
    if diag is not None:
        diag.update({"frames": int(len(ok)), "valid": int(ok.sum()), "fast": bool(th[2]) if len(th) > 2 else None})
    if len(idx) < 10:
        return {}
    J = X[idx]
    jsec = idx.astype(np.float64)
    res = {}
    allc = []
    for k, pr in probes.items():
        P = np.stack([x for _e, x in pr])
        S = P @ J.T / P.shape[1]
        pairs = []
        for i in range(S.shape[0]):
            for jj in np.nonzero(S[i] >= VSCAN_SIM)[0]:
                pairs.append((jsec[jj] - pr[i][0], i, float(S[i, jj])))
        if len(pairs) < 4:
            continue
        pairs.sort()
        os_ = np.array([q[0] for q in pairs])
        used = np.zeros(len(pairs), bool)
        cl_ = []
        for a_ in range(len(pairs)):
            if used[a_]:
                continue
            b_ = int(np.searchsorted(os_, os_[a_] + VSCAN_WIN))
            grp = [q for q, u in zip(pairs[a_:b_], used[a_:b_]) if not u]
            ids = {q[1] for q in grp}
            if diag is not None and len(ids) >= 2:
                dl = diag.setdefault("best", [])
                dl.append([int(k), len(ids), round(float(os_[a_]), 1), round(min(pr[i][0] for i in ids), 1), round(max(pr[i][0] for i in ids), 1)])
            if len(ids) >= 4:
                es = [pr[i][0] for i in ids]
                if max(es) - min(es) >= 9.0:
                    cl_.append((len(ids), grp, min(es), max(es)))
                    used[a_:b_] = True
        cl_.sort(key=lambda c: -c[0])
        for n_, grp, e0, e1 in cl_[:3]:
            best = {}
            for o, i, sm in grp:
                if i not in best or sm > best[i][1]:
                    best[i] = (o, sm)
            o0 = float(np.median([v[0] for v in best.values()]))
            allc.append((n_, k, o0, e0, e1, float(np.mean([v[1] for v in best.values()]))))
    allc.sort(key=lambda c: -c[0])
    for n_, k, o0, e0, e1, sm in allc[:max_anchor]:
        pe = [e for e, _x in probes[k]][:: max(1, n_ // 3)][:3]

        def score(o, pe=pe):
            sc = []
            for e in pe:
                x, y = _thumb(en, e), _thumb(jp, e + o)
                if x is not None and y is not None:
                    sc.append(_pair_sim(x, y))
            return float(np.mean(sc)) if sc else -1.0
        bo = max((o0 + d_ for d_ in np.arange(-1.0, 1.01, 0.25)), key=score)
        bo = max((bo + d_ for d_ in np.arange(-0.25, 0.251, 0.05)), key=score)
        res.setdefault(k, []).append({"t": e0 - 1.5 + bo, "e": e0 - 1.5, "l": e1 - e0 + 3.0, "z": 12.0, "vid": True})
    return res


def _thumbs_fps(path, fps, ss=0.0, dur=None):
    """動画の ss 秒から dur 秒分(省略すると最後まで)を、1秒に fps コマの小さな白黒画像にして返す。
    戻り値: (正規化した画像 (N,1728), 使えるか (N,))"""
    W, H = 48, 36
    r = subprocess.run(video_read_cmd(path, ss, dur, f"fps={fps},scale={W}:{H},format=gray", ["-f", "rawvideo", "-"]),
                       capture_output=True, **NOWIN)
    n = len(r.stdout) // (W * H)
    a = np.frombuffer(r.stdout[: n * W * H], np.uint8).reshape(n, W * H).astype(np.float32)
    sd = a.std(1)
    ok = sd >= 4.0
    return (a - a.mean(1, keepdims=True)) / np.where(ok, sd, 1.0)[:, None], ok


def fine_map_runs(en_path, jp_path, fps=8, jump_cost=0.35, min_sim=0.6, en_win=(0.0, None), jp_win=(0.0, None)):
    """日本語版(jp_path)の画面を細かく、英語版(en_path)のどこに当たるか1コマずつ調べ、連続する区間にまとめる。
    英語版を細かく編集し直した版(2〜4秒ごとに英語版の別の場所へ飛ぶもの)用。英語版では前に戻らない前提。
    en_win / jp_win = (開始秒, 長さ) で範囲を絞れる。戻り値の時刻は、それぞれ範囲の先頭が0の相対時刻。
    戻り値: [{"jp0","jp1","en0","en1","sim","good"}, …]"""
    EX, eok = _thumbs_fps(en_path, fps, *en_win)
    JX, jok = _thumbs_fps(jp_path, fps, *jp_win)
    S = JX @ EX.T / EX.shape[1]
    S[~jok, :] = 0.0
    S[:, ~eok] = 0.0
    J, E = S.shape
    NEG = -1e9
    dp = np.full((J, E), NEG, np.float32)
    bk = np.zeros((J, E), np.int32)      # 前のコマの英語版位置
    dp[0] = S[0]
    for j in range(1, J):
        prev = dp[j - 1]
        cont = np.full(E, NEG, np.float32)
        cont[1:] = prev[:-1]
        pm = np.maximum.accumulate(prev)        # e より手前のどこかから飛んでくる
        am = np.zeros(E, np.int32)
        best = 0
        for e in range(E):
            if prev[e] > prev[best]:
                best = e
            am[e] = best
        jmp = np.full(E, NEG, np.float32)
        jmp[1:] = pm[:-1] - jump_cost
        stay = prev - 0.05                  # 英語版の同じコマに留まる(日本語版だけの場面や、範囲の外のコマ用)
        best_prev = np.concatenate([[0], am[:-1]])
        cand = np.stack([cont, jmp, stay])
        pick = cand.argmax(0)
        dp[j] = S[j] + cand.max(0)
        bk[j] = np.where(pick == 0, np.arange(E) - 1, np.where(pick == 1, best_prev, np.arange(E)))
    e = int(dp[-1].argmax())
    path = [0] * J
    for j in range(J - 1, -1, -1):
        path[j] = e
        e = int(bk[j][e]) if j > 0 else e
    runs = []
    for j in range(J):
        e_ = path[j]
        sm = float(S[j, e_])
        stayed = j > 0 and e_ == path[j - 1]      # 英語版が進まないコマ=英語版に対応する場面がない
        if stayed:
            sm = min(sm, 0.0)
        if runs and e_ == runs[-1]["e_last"] + 1 and (sm >= min_sim) == runs[-1]["good"]:
            r = runs[-1]
            r["j_last"], r["e_last"] = j, e_
            r["sims"].append(sm)
        else:
            runs.append({"j0": j, "j_last": j, "e0": e_, "e_last": e_, "sims": [sm], "good": sm >= min_sim})
    out = []
    for r in runs:
        out.append({"jp0": r["j0"] / fps, "jp1": (r["j_last"] + 1) / fps, "en0": r["e0"] / fps, "en1": (r["e_last"] + 1) / fps,
                    "sim": float(np.mean(r["sims"])), "good": r["good"]})
    # 前後の似かたの低い区間(CMの外の場面)は、先に外す。同じ時間差でつながっていても、外側のコマは取り込まない
    # 前後の似かたの低い所の合計が0.6秒未満なら(暗転や音だけの出入り)残す。それ以上は、CMの外の場面として外す
    for _ in range(2):
        n_ = 0
        while n_ < len(out) and not out[n_]["good"]:
            n_ += 1
        if n_ and (n_ >= len(out) or out[n_ - 1]["jp1"] - out[0]["jp0"] >= 0.6):
            del out[:n_]
        out.reverse()
        for r in out:
            r["jp0"], r["jp1"], r["en0"], r["en1"] = -r["jp1"], -r["jp0"], -r["en1"], -r["en0"]
    # 時間差(英語版の時刻 − 日本語版の時刻)が同じ区間は、間に似かたの低いコマ(フラッシュなど)が挟まっていてもひとつにする
    merged = []
    for r in out:
        if merged and abs((r["en0"] - r["jp0"]) - (merged[-1]["en0"] - merged[-1]["jp0"])) <= 0.15:
            m_ = merged[-1]
            n0, n1 = m_["jp1"] - m_["jp0"], r["jp1"] - r["jp0"]
            m_["sim"] = (m_["sim"] * n0 + r["sim"] * n1) / (n0 + n1)
            m_["jp1"], m_["en1"] = r["jp1"], r["en1"]
            m_["good"] = m_["sim"] >= min_sim
        else:
            merged.append(dict(r))
    # 短い(0.4秒未満)似かたの低い区間は、前の区間の続きとして吸収する(日本語の音声は途切れさせない)
    res = []
    for r in merged:
        if res and not r["good"] and r["jp1"] - r["jp0"] < 0.4:
            m_ = res[-1]
            m_["jp1"] = r["jp1"]
            m_["en1"] = m_["en0"] + (m_["jp1"] - m_["jp0"])
        else:
            res.append(r)
    return res


def refine_fine_cuts(en, jp, runs, fps=29.97):
    """fine_map_runs の区間のつなぎ目を、1コマ単位に合わせ直す。前後の区間それぞれの対応(時間差)で画面を見比べ、
    前の区間の画面が続く最後のコマと、次の区間の画面が始まる最初のコマの間を、つなぎ目にする。
    en, jp は path と voff を持つもの(時刻は動画の先頭=0 の絶対時刻の runs を渡す)。"""
    step = 1.0 / fps
    for a, b in zip(runs, runs[1:]):
        tb = a["jp1"]
        oa, ob = a["en0"] - a["jp0"], b["en0"] - b["jp0"]
        cache = {}

        def sim(t, o):
            key = (round(t, 4), round(o, 4))
            if key not in cache:
                x, y = _thumb(jp, t), _thumb(en, t + o)
                cache[key] = -0.2 if (x is None or y is None) else _pair_sim(x, y)
            return cache[key]
        best, bt = -1e9, tb
        for c in [tb + k * step for k in range(-8, 9)]:   # c より前は a の対応、c 以降は b の対応
            sc = sum(sim(t, oa) for t in (c - 2 * step, c - step)) + sum(sim(t, ob) for t in (c, c + step))
            if sc > best:
                best, bt = sc, c
        a["jp1"], a["en1"] = bt, bt + oa
        b["jp0"], b["en0"] = bt, bt + ob
    return runs


def _fine_version_once(en, jp, a_cm, b_cm, j0, j1, margin=6.0, diag=None):
    """録画の j0〜j1 付近にある、英語版CM(a_cm〜b_cm)を細かく編集し直した版を調べる。
    日本語版の画面を英語版へ1コマずつ当てて、合う範囲が全体の85%以上なら、その区間の並びを返す。
    戻り値: None または {"runs":[[英開始,英終了,録画開始],…], "jp0","jp1","v"}"""
    js = max(jp.a_origin, j0 - margin)
    je = j1 + margin
    runs = fine_map_runs(en.path, jp.path, en_win=(a_cm + en.voff, b_cm - a_cm), jp_win=(js + jp.voff, je - js))
    for r in runs:   # 範囲の先頭が0の相対時刻 → 動画の先頭=0 の絶対時刻
        r["en0"] += a_cm
        r["en1"] += a_cm
        r["jp0"] += js
        r["jp1"] += js
    # 英語版のCMの終わりより先(次のCMなど)に当たった所は、CMの外なので切り落とす(終わりの余裕は0.6秒)
    lim = b_cm + 0.6
    cut = []
    for r in runs:
        if r["en0"] >= lim - 0.2:
            continue
        if r["en1"] > lim:
            r["jp1"] -= r["en1"] - lim
            r["en1"] = lim
        cut.append(r)
    runs = cut
    if diag is not None:
        diag["win"] = [round(js, 1), round(je, 1)]
        diag["raw"] = [[round(r["en0"], 1), round(r["en1"], 1), round(r["jp0"], 1), round(r["jp1"], 1), round(r["sim"], 2), int(r["good"])] for r in runs][:30]
    while runs and not runs[0]["good"]:
        runs.pop(0)
    while runs and not runs[-1]["good"]:
        runs.pop()
    if len(runs) < 2:
        if diag is not None:
            diag["why"] = "runs<2"
        return None
    tot = runs[-1]["jp1"] - runs[0]["jp0"]
    good = sum(r["jp1"] - r["jp0"] for r in runs if r["good"])
    if tot < 8.0 or good < 0.85 * tot:
        if diag is not None:
            diag["why"] = "good %.1f/%.1f" % (good, tot)
        return None
    sim = sum(r["sim"] * (r["jp1"] - r["jp0"]) for r in runs if r["good"]) / good
    if sim < 0.85:
        if diag is not None:
            diag["why"] = "sim %.2f" % sim
        return None
    runs = refine_fine_cuts(en, jp, runs)
    runs = [r for r in runs if r["jp1"] - r["jp0"] >= 0.1]
    if len(runs) < 2 or any(b["en0"] < a["en1"] - 0.05 for a, b in zip(runs, runs[1:])):
        if diag is not None:
            diag["why"] = "overlap"
        return None   # 英語版の時刻が前に戻る/重なるものは対象外
    return {"runs": [[round(r["en0"], 4), round(r["en1"], 4), round(r["jp0"], 4)] for r in runs],
            "jp0": runs[0]["jp0"], "jp1": runs[-1]["jp1"], "v": round(sim, 2)}


def fine_version(en, jp, a_cm, b_cm, j0, j1, margin=6.0, diag=None):
    """_fine_version_once を呼ぶ。見つかった範囲が英語版CMの頭や終わりに届かない(=日本語版の前後にまだ続きがあるかもしれない)ときは、
    日本語版の調べる範囲をCMの長さぶんまで広げて、もう一度調べる。"""
    r = _fine_version_once(en, jp, a_cm, b_cm, j0, j1, margin, diag)
    wide = min(70.0, b_cm - a_cm)
    if wide <= margin + 1.0:
        return r
    need = r is None
    if r is not None:
        need = r["runs"][0][0] - a_cm > 1.5 or b_cm - r["runs"][-1][1] > 1.5
    if need:
        d2 = {} if diag is not None else None
        r2 = _fine_version_once(en, jp, a_cm, b_cm, j0, j1, wide, d2)
        if r2 is not None and (r is None or (r2["jp1"] - r2["jp0"]) > (r["jp1"] - r["jp0"]) + 0.3):
            return r2
    return r


def find_short_versions(en, jp, cl, pieces, phits, vcache, keep, dropped, cap=40, plog=None, extra=None):
    """長いCMの短縮版・途中で切れた版を探す。pieces(CMを約10秒ずつに分けたもの)の各部分を録画から探した結果 phits のうち、
    画面も合うものを、録画と英語版の時間差(オフセット)が同じ部分ごとにまとめて区間にし、画面の合う範囲に両端をぴったり合わせる。
    区間が順番どおりに並び、合計2か所以上で合っていれば1つの短縮版とみなす。
    戻り値: keep に足す項目 [{"k","t","z","ok","L","v","short","out_len","runs":[[英開始,英終了,録画開始],…]}, …]"""
    cand = []
    for pi, hl in enumerate(phits):
        for h in hl:
            cand.append((pi, h))
    cand.sort(key=lambda x: -x[1]["z"])
    hits = {}
    jend = jp.a_origin + len(jp.x) / jp.sr
    for pi, h in cand[:cap]:
        k, a, b = pieces[pi]
        try:
            vf = []
            v = video_similarity(en, a, b - a, jp, h["t"], vcache, detail=vf)
        except Exception:  # noqa: BLE001
            v, vf = None, []
        if plog is not None:
            plog.append({"k": k, "e": round(a, 1), "t": round(h["t"], 2), "z": round(h["z"], 1), "v": v, "vf": vf})
        # 部分だけ合う(一部が日本語版でカットされた)ことがあるので、平均が低くても、画面がはっきり一致する所が2か所以上あれば候補にする
        if v is None or not (vid_good({"v": v, "z": h["z"]}) or sum(1 for f_ in vf if f_ >= 0.8) >= 2):
            continue
        hits.setdefault(k, []).append({"t": h["t"], "e": a, "l": b - a, "z": h["z"]})
    for k, hl_ in (extra or {}).items():   # 映像だけで見つけた場所(音が合わない版)。音で見つかったCMには使わない(時間差の誤差が混ざるため。残りの部分は後で映像で探す)
        if k not in hits:
            hits[k] = list(hl_)
    out = []
    ecache = {}
    for k, hl in hits.items():
        a_cm, b_cm = cl[k]
        groups = []
        for h in sorted(hl, key=lambda x: x["e"]):
            o = h["t"] - h["e"]
            for g in groups:
                if abs(o - g["o"]) <= 0.4:
                    g["h"].append(h)
                    g["o"] = float(np.median([x["t"] - x["e"] for x in g["h"]]))
                    break
            else:
                groups.append({"o": o, "h": [h]})
        runs = [{"o": g["o"], "e0": min(x["e"] for x in g["h"]), "e1": max(x["e"] + x["l"] for x in g["h"]),
                 "n": len(g["h"]), "z": max(x["z"] for x in g["h"])} for g in groups]
        runs.sort(key=lambda r: r["e0"])
        for i, r in enumerate(runs):
            lo = runs[i - 1]["e1"] if i else a_cm
            hi = runs[i + 1]["e0"] if i + 1 < len(runs) else b_cm
            lo = max(min(lo, r["e0"]), jp.a_origin - r["o"], a_cm)
            hi = min(max(hi, r["e1"]), jend - r["o"], b_cm)
            r["x0"] = _edge_fit(en, jp, r["e0"], r["o"], -1, r["e1"], lo, ecache)
            r["x1"] = _edge_fit(en, jp, r["e1"], r["o"], +1, r["e0"], hi, ecache)
        runs = [r for r in runs if r["x0"] is not None and r["x1"] is not None and r["x1"] - r["x0"] >= 2.0]
        if runs and (b_cm - a_cm) - sum(r["x1"] - r["x0"] for r in runs) >= 3.0:
            try:
                extra = _discover_runs(en, jp, a_cm, b_cm, runs, jend, ecache)
            except Exception:  # noqa: BLE001
                extra = []
            for r in extra:
                r["x0"] = _edge_fit(en, jp, r["e0"], r["o"], -1, r["e1"], max(a_cm, jp.a_origin - r["o"]), ecache)
                r["x1"] = _edge_fit(en, jp, r["e1"], r["o"], +1, r["e0"], min(b_cm, jend - r["o"]), ecache)
                z_ = max(x_["z"] for x_ in runs)
                r["z"] = z_
                if r["x0"] is not None and r["x1"] is not None and r["x1"] - r["x0"] >= 2.0:
                    runs.append(r)
            runs.sort(key=lambda r: r["x0"])
            # 重なる区間は、音で見つけたほうを優先する
            fixed = []
            for r in runs:
                if fixed and r["x0"] < fixed[-1]["x1"] - 0.5 and r.get("vid"):
                    continue
                if fixed and fixed[-1].get("vid") and r["x0"] < fixed[-1]["x1"] - 0.5:
                    fixed.pop()
                fixed.append(r)
            runs = fixed
        # 区間が重なるときは、根拠の多い(音や映像の一致が多い・長い)ほうを残し、弱いほうの重なる分を削る
        runs.sort(key=lambda r: r["x0"])
        i_ = 0
        while i_ + 1 < len(runs):
            r, r2 = runs[i_], runs[i_ + 1]
            if r["x1"] > r2["x0"] + 1e-6:
                if (r["n"], r["x1"] - r["x0"]) >= (r2["n"], r2["x1"] - r2["x0"]):
                    r2["x0"] = max(r2["x0"], r["x1"])
                else:
                    r["x1"] = min(r["x1"], r2["x0"])
                if r2["x1"] - r2["x0"] < 2.0:
                    runs.pop(i_ + 1)
                    continue
                if r["x1"] - r["x0"] < 2.0:
                    runs.pop(i_)
                    continue
            i_ += 1
        # 録画で順番どおりに、ほぼ続けて並ぶ区間を1つの短縮版にまとめる
        chains = []
        for r in runs:
            for ch in chains:
                last = ch[-1]
                gap = (r["x0"] + r["o"]) - (last["x1"] + last["o"])
                if -0.7 <= gap <= 3.0:
                    ch.append(r)
                    break
            else:
                chains.append([r])
        for ch in chains:
            # 録画のうえで前の区間の終わりより手前から始まる(同じ所を2回使う)と、繰り返しに聞こえる。重ならないように直す
            for r1, r2 in zip(ch, ch[1:]):
                gap = (r2["x0"] + r2["o"]) - (r1["x1"] + r1["o"])
                if gap < 0:
                    if r2.get("vid"):
                        r2["o"] -= gap          # 映像だけで見つけた側は時間差の誤差があり得るので、そちらを直す
                    elif r1["x1"] + gap - r1["x0"] >= 2.0:
                        r1["x1"] += gap
            tot = sum(r["x1"] - r["x0"] for r in ch)
            if tot < 8.0 or (sum(r["n"] for r in ch) < 2 and tot < 15.0):
                continue
            _trim_edge_frames(en, jp, ch[0], (0, 1) if len(ch) == 1 else (0,))
            if len(ch) > 1:
                _trim_edge_frames(en, jp, ch[-1], (1,))
            tot = sum(r["x1"] - r["x0"] for r in ch)
            j0, j1 = ch[0]["x0"] + ch[0]["o"], ch[-1]["x1"] + ch[-1]["o"]
            # 同じ場所を、CM全体の一致がすでに押さえていれば、それを優先する
            ov = [e_ for e_ in keep if (e_.get("v") is None or e_["v"] >= VID_MIN)
                  and min(j1, e_["t"] + e_["L"]) - max(j0, e_["t"]) > 0.5 * min(j1 - j0, e_["L"])]
            ws = vs = 0.0
            for r in ch:
                try:
                    v = video_similarity(en, r["x0"], r["x1"] - r["x0"], jp, r["x0"] + r["o"], vcache)
                except Exception:  # noqa: BLE001
                    v = None
                if v is not None:
                    ws += r["x1"] - r["x0"]
                    vs += v * (r["x1"] - r["x0"])
            vm = round(vs / ws, 2) if ws >= 0.6 * tot else None
            z = max(r["z"] for r in ch)
            if vm is None or not vid_good({"v": vm, "z": z}):
                if not ov:   # 細かく編集し直された版(2〜4秒ごとに英語版の別の場所へ飛ぶもの)かもしれない。1コマずつ当てて調べる
                    fd_ = {}
                    try:
                        fv = fine_version(en, jp, a_cm, b_cm, j0, j1, diag=fd_)
                    except Exception as ex_:  # noqa: BLE001
                        fv = None
                        fd_["why"] = "例外 %s" % ex_
                    if fv is not None and not any(abs(o_["t"] - fv["jp0"]) < 3.0 and o_["k"] == k for o_ in out):
                        out.append({"k": k, "t": fv["jp0"], "z": z, "ok": True, "L": fv["jp1"] - fv["jp0"], "zz": None, "np": None, "n": None,
                                    "v": fv["v"], "vf": [], "short": True, "fine": True, "out_len": fv["jp1"] - fv["jp0"],
                                    "runs": fv["runs"], "jp_span": [fv["jp0"], fv["jp1"]], "voff": jp.voff})
                        continue
                if dropped is not None:
                    dropped.append({"k": k, "t": round(j0, 2), "z": round(z, 1), "v": vm, "short": True,
                                    "fine_diag": dict(fd_, span=[round(j0, 1), round(j1, 1)]) if not ov else "ov"})
                continue
            short = tot < 0.95 * (b_cm - a_cm)
            if short and not ov:   # 見つかった区間の前後にも、細かく編集された続きがあるか調べる(あれば、そちらのほうが長く正確)
                try:
                    fv = fine_version(en, jp, a_cm, b_cm, j0, j1)
                except Exception:  # noqa: BLE001
                    fv = None
                if fv is not None and (fv["jp1"] - fv["jp0"]) > (j1 - j0) + 2.0:
                    out.append({"k": k, "t": fv["jp0"], "z": z, "ok": True, "L": fv["jp1"] - fv["jp0"], "zz": None, "np": None, "n": None,
                                "v": fv["v"], "vf": [], "short": True, "fine": True, "out_len": fv["jp1"] - fv["jp0"],
                                "runs": fv["runs"], "jp_span": [fv["jp0"], fv["jp1"]], "voff": jp.voff})
                    continue
            if ov:
                # 一部の画面だけ合わないCM全体の一致(終わりが途中で切れた版など)は、画面の合う範囲だけの短縮版に置きかえる
                if not (short and all((not e_.get("runs")) and e_.get("vf") and min(e_["vf"]) < 0.4 and vm >= e_["v"] + 0.1 for e_ in ov)):
                    continue
                for e_ in ov:
                    keep.remove(e_)
            out.append({"k": k, "t": j0, "z": z, "ok": True, "L": j1 - j0, "zz": None, "np": None, "n": None,
                        "v": vm, "vf": [], "short": short, "out_len": tot,
                        "runs": [[round(r["x0"], 4), round(r["x1"], 4), round(r["x0"] + r["o"], 4)] for r in ch]})
    return out


def build_from_items(items, en_rng, jp_rng, speed=1.0):
    """指定(同じ場面/CM/暗転・長さ違い/カット)から、エンジン用の区間リストを組み立てる。

    考え方: 英語側から「カット(英語にしかない所)」を、日本語側から「CM(日本語にしかない所)」を
    取り除いた軸の上で、「同じ場面」の点を直線でつなぐ。そのあと取り除いた所を元に戻して区間にする。
    戻り値: (segs, extra, warns)  extra = 英語の音声をそのまま使う区間
    speed: 版による速さの違い(日本語の時間 ÷ 英語の時間。PAL版のとき 1 以外)。「同じ場面」の点の外側は、この割合で延ばす。
    """
    pts = [(i["en"], i["jp"]) for i in items if i["k"] == "pt"]
    dims = [i for i in items if i["k"] == "dim"]
    for d in dims:
        pts += [(d["en0"], d["jp0"]), (d["en1"], d["jp1"])]
    cms = sorted((min(i["jp0"], i["jp1"]), max(i["jp0"], i["jp1"])) for i in items if i["k"] == "cm")
    cuts = sorted((min(i["en0"], i["en1"]), max(i["en0"], i["en1"]), i.get("audio", "silence"))
                  for i in items if i["k"] == "cut")
    warns = []
    if not pts:
        return [], [], ["「同じ場面」を1つ以上登録してください"]
    cut_r = [(a, b) for a, b, _ in cuts]

    def rm_before(x, ranges):
        tot = 0.0
        for a, b in ranges:
            if x >= b:
                tot += b - a
            elif x > a:
                tot += x - a
        return tot

    to_enp = lambda t: t - rm_before(t, cut_r)   # noqa: E731
    to_jpp = lambda x: x - rm_before(x, cms)     # noqa: E731

    # --- 「同じ場面」の点を、取り除いたあとの軸に変換して並べる
    knots = []
    for en, jp in sorted(pts):
        u, q = to_enp(en), to_jpp(jp)
        if knots and abs(u - knots[-1][0]) < 1e-6:
            if abs(q - knots[-1][1]) > 0.02:
                warns.append(f"英語 {en:.2f}秒 の「同じ場面」が重複しています")
            continue
        if knots and q < knots[-1][1] - 1e-3:
            warns.append(f"英語 {en:.2f}秒 の「同じ場面」は、日本語側の順番が前後しているため使いません")
            continue
        knots.append((u, q))
    L = 1e7
    ext = [(knots[0][0] - L, knots[0][1] - L * speed)] + knots + [(knots[-1][0] + L, knots[-1][1] + L * speed)]

    def qmap(u):
        for (ua, qa), (ub, qb) in zip(ext, ext[1:]):
            if u <= ub:
                return qa + (qb - qa) * (u - ua) / (ub - ua)
        return ext[-1][1]

    def qinv(q):
        for (ua, qa), (ub, qb) in zip(ext, ext[1:]):
            if qb > qa and qa <= q <= qb:
                return ua + (q - qa) * (ub - ua) / (qb - qa)
        return None

    t0e, t1e = en_rng
    U0, U1 = to_enp(t0e), to_enp(t1e)
    bps = {U0, U1}
    for u, _ in knots:
        if U0 < u < U1:
            bps.add(u)
    for a, _b in cut_r:
        ap = to_enp(a)
        if U0 < ap < U1:
            bps.add(ap)
    for c, _d in cms:
        u = qinv(to_jpp(c))
        if u is not None and U0 < u < U1:
            bps.add(u)
    bl = sorted(bps)
    cut_pts = [(to_enp(a), b - a) for a, b in cut_r]
    cm_pts = [(to_jpp(c), d - c) for c, d in cms]

    segs = []
    for u0, u1 in zip(bl, bl[1:]):
        if u1 - u0 < 1e-4:
            continue
        q0, q1 = qmap(u0), qmap(u1)
        t0 = u0 + sum(ln for ap, ln in cut_pts if ap <= u0 + 1e-9)
        t1 = u1 + sum(ln for ap, ln in cut_pts if ap < u1 - 1e-9)
        x0 = q0 + sum(ln for cp, ln in cm_pts if cp <= q0 + 1e-9)
        x1 = q1 + sum(ln for cp, ln in cm_pts if cp < q1 - 1e-9)
        fit, in_dim = "stretch", False
        for d in dims:
            if d["en0"] - 1e-3 <= t0 and t1 <= d["en1"] + 1e-3:
                fit, in_dim = d.get("fit", "stretch"), True
        ratio = (x1 - x0) / (t1 - t0)
        if not in_dim and abs(ratio / speed - 1) > 0.02:
            warns.append(f"英語 {t0:.1f}〜{t1:.1f}秒: 音の速さが {ratio:.3f} 倍になります。"
                         "「同じ場面」の位置がずれている可能性があります。暗転などの長さ違いなら「暗転・長さ違い」で指定してください")
        # 日本語録画の範囲外にはみ出す分は詰める
        if x0 < jp_rng[0]:
            d0 = jp_rng[0] - x0
            t0 += d0 / ratio
            x0 += d0
        if x1 > jp_rng[1]:
            t1 -= (x1 - jp_rng[1]) / ratio
            x1 = jp_rng[1]
        # 映像の先頭(0秒)より前には、音を置けない。英語版の音が映像より少し早く始まる素材で、0秒より前の切れ端ができると、
        # 合成のときにそのぶん全体が後ろへずれてしまう
        if t0 < 0.0:
            d0 = min(-t0, t1 - t0)
            t0 += d0
            x0 += d0 * ratio
        if t1 - t0 < 0.05:
            continue
        segs.append({"en_start": t0, "en_end": t1, "jp_start": x0,
                     "jp_end": None if abs((x1 - x0) - (t1 - t0)) <= 0.002 else x1,
                     "fit": fit, "note": ""})
    # 連続していて同じ速さの区間は1つにまとめる(点を増やしても区間が細切れにならないように)
    merged = []
    for s in segs:
        if merged:
            p = merged[-1]
            pe = p["jp_end"] if p["jp_end"] is not None else p["jp_start"] + (p["en_end"] - p["en_start"])
            pr = (pe - p["jp_start"]) / (p["en_end"] - p["en_start"])
            se = s["jp_end"] if s["jp_end"] is not None else s["jp_start"] + (s["en_end"] - s["en_start"])
            sr = (se - s["jp_start"]) / (s["en_end"] - s["en_start"])
            if (abs(p["en_end"] - s["en_start"]) < 1e-3 and abs(pe - s["jp_start"]) < 1e-3
                    and abs(pr - sr) < 1e-4 and p["fit"] == s["fit"]):
                p["en_end"] = s["en_end"]
                ne = se
                p["jp_end"] = None if abs((ne - p["jp_start"]) - (p["en_end"] - p["en_start"])) <= 0.002 else ne
                continue
        merged.append(dict(s))
    extra = [{"type": "english", "en_start": max(a, t0e), "en_end": min(b, t1e)}
             for a, b, au in cuts if au == "english" and min(b, t1e) > max(a, t0e)]
    return merged, extra, warns


def items_from_segs(segs, en_end=None):
    """区間リスト(自動検出の結果など) → 指定(同じ場面/CM/カット) に変換。
    en_end: 英語版の長さ。先頭・末尾を英語の無音に合わせて詰めた区間は、その外側を「カット(無音)」として残す。"""
    items, prev = [], None
    ss = sorted(segs, key=lambda s: s["en_start"])
    if ss and ss[0].get("trim_s") and ss[0]["en_start"] > 0.05:
        items.append({"k": "cut", "en0": 0.0, "en1": ss[0]["en_start"], "audio": "silence"})
    if ss and ss[-1].get("trim_e") and en_end is not None and en_end - ss[-1]["en_end"] > 0.05:
        tail = {"k": "cut", "en0": ss[-1]["en_end"], "en1": float(en_end), "audio": "silence"}
    else:
        tail = None
    for s in ss:
        ed = s["en_end"] - s["en_start"]
        je = s["jp_end"] if s["jp_end"] is not None else s["jp_start"] + ed
        items.append({"k": "pt", "en": s["en_start"], "jp": s["jp_start"], "note": ""})
        if s["jp_end"] is not None and abs((je - s["jp_start"]) - ed) > 0.002:
            items.append({"k": "pt", "en": s["en_end"], "jp": je, "note": ""})
        if prev:
            pen, pje = prev
            # ごく小さな食い違い(0.005秒以上)も、そのまま「間」や「飛ばす所」として残す。
            # (残さないと、前の区間を少し伸び縮みさせてつじつまを合わせることになり、区間の中で音が少しずつずれる)
            if s["en_start"] - pen > 0.005:
                items.append({"k": "cut", "en0": pen, "en1": s["en_start"], "audio": "silence"})
            if s["jp_start"] - pje > 0.005:
                items.append({"k": "cm", "jp0": pje, "jp1": s["jp_start"]})
        prev = (s["en_end"], je)
    if tail:
        items.append(tail)
    return items


# ------------------------------------------------------------------ ツールチップ (マウスを乗せると説明が出る)


class Tooltip:
    DELAY = 500

    def __init__(self, widget, text):
        self.w, self.text, self.tip, self.job = widget, text, None, None
        widget.bind("<Enter>", self._enter, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _enter(self, e=None):
        self._hide()
        self.job = self.w.after(self.DELAY, self._show)

    def _show(self):
        self.job = None
        try:
            x = self.w.winfo_pointerx() + 14
            y = self.w.winfo_pointery() + 18
            t = tk.Toplevel(self.w)
            t.wm_overrideredirect(True)
            tk.Label(t, text=self.text() if callable(self.text) else self.text, justify="left", bg="#fffbe6",
                     fg="#333", relief="solid", borderwidth=1, padx=8, pady=5, wraplength=360,
                     font=("", 9)).pack()
            t.update_idletasks()
            sw, sh = t.winfo_screenwidth(), t.winfo_screenheight()
            x = max(0, min(x, sw - t.winfo_reqwidth() - 8))
            y = y if y + t.winfo_reqheight() < sh - 8 else self.w.winfo_pointery() - t.winfo_reqheight() - 8
            t.wm_geometry(f"+{x}+{y}")
            self.tip = t
        except Exception:
            self.tip = None

    def _hide(self, e=None):
        if self.job:
            try:
                self.w.after_cancel(self.job)
            except Exception:
                pass
            self.job = None
        if self.tip:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


# ボタン等の表示文字 → 説明
TIPS = {
    "参照": "ファイルを選ぶ画面を開きます。",
    "読み込む": "選んだ2つのファイルを読み込んで、波形と画面を表示します。",
    "設定を開く": "前に保存した作業(同じ場面・CMなどの指定)を開きます。",
    "設定を保存": "いまの作業を保存します。あとで「設定を開く」で続きから再開できます。",
    "全体 (Home)": "波形を全体が見える大きさに戻します。(Home キー)",
    "縮小 ↓": "波形を縮小して、広い範囲を見ます。(↓ キー / ホイール)",
    "拡大 ↑": "波形を拡大して、細かく見ます。(↑ キー / ホイール)",
    "▶ 再生": "カーソルの位置から、約20秒の音を再生します。もう一度押すと止まります。(Space)",
    "A 音で探して合わせる": "上(英語)のカーソル付近の音を、下(日本語)から探して、自動でカーソルを合わせます。",
    "P 前後2秒を試聴": "出来上がりの音(合成したときに入る日本語の音)を、上(英語)のカーソルの前後2秒だけ再生します。線を動かしたあとや、つなぎ目を、合成せずに耳で確かめられます。(P)",
    "S この2つは『同じ場面』": "上下のカーソルの位置は同じ場面(同じフレーム)、と登録します。音合わせの基準になります。(S キー)",
    "登録するとき、音で微調整する": "登録した位置のわずかなずれを、音の照合で自動的に直します。通常はオンのままで構いません。",
    "CM": "波形で選んだ下(日本語)の範囲を『CM』として、使わない部分にします。",
    "暗転・長さ違い": "上下で選んだ範囲は同じ場面だが長さが違うとき(暗転など)に使います。速さを変える・無音で埋める・切る、から選べます。",
    "カット": "波形で選んだ上(英語)の範囲は、日本語版でカットされている部分として登録します。",
    "選択を解除": "波形で選んだ範囲を取り消します。(Esc キー)",
    "編集": "選んだ行の内容を変更します。(行をダブルクリックでも可)",
    "削除": "選んだ行を削除します。(Delete キー。Ctrl を押しながら複数選べます)",
    "全部削除": "一覧の指定をすべて消します。(Ctrl+Z で戻せます)",
    "変更": "保存先のファイル名と場所を変えます。",
    "中止": "いま動いている処理を止めます。書きかけのファイルは消します(前に作った動画は、そのまま残ります)。",
    "合成スタート": "日本語の音声を合わせて、1本の mkv に書き出します。映像は再エンコードしません。",
    "自動で合わせる": "2つの音を照合して、対応する場所を自動で探します。長い動画は数分かかります。",
    "▶ 英語版を聞く": "選んだ区間の先頭付近を、英語版の音で再生します。",
    "▶ 日本語を聞く": "選んだ区間の先頭付近を、日本語の録画の音で再生します。聞き比べて確かめます。",
    "手動で直す →": "手動調整のタブを開きます。自動でうまくいかない区間を直せます。",
    "フォルダを開く": "出来上がったファイルのあるフォルダを開きます。",
    "追加...": "日本語のファイルを選んで一覧に足します(複数まとめて選べます)。",
    "外す": "一覧で選んだファイルを外します(ファイルそのものは消えません)。",
    "全部外す": "一覧を空にします。",
    "CMを切り分ける": "英語版の映像を、黒い画面と無音を目印にCM1本ずつに分けて一覧にします。",
    "探してスタート": "日本語の録画を1本ずつ調べ、英語版の各CMと同じ音の場所を全部探して、日本語音声つきで書き出します。",
    "切り出しスタート": "一覧のファイルを1本ずつ自動で合わせ、一致した部分だけを英語版から切り出して書き出します。",
}


def attach_tips(root, extra=()):
    """root 以下のボタン等に TIPS の説明を付ける。extra は (部品, 説明) の追加分。"""
    def walk(w):
        for c in w.winfo_children():
            try:
                t = c.cget("text")
            except Exception:
                t = None
            if isinstance(t, str) and t in TIPS and c.winfo_class() in ("TButton", "TCheckbutton", "Button"):
                Tooltip(c, TIPS[t])
            walk(c)
    walk(root)
    for w, text in extra:
        Tooltip(w, text)


# ------------------------------------------------------------------ 波形トラック


class Track(tk.Canvas):
    KIND_STYLE = {"cm": ("#bfc3ca", "CM (使わない)", "#444"),
                  "cut": ("#ffd8a8", "カット (日本語版にない)", "#8a5300"),
                  "dim": ("#e6d9ff", "暗転・長さ違い", "#5b3aa8")}

    def __init__(self, master, app, key, title, **kw):
        super().__init__(master, height=78, bg="#fbfbfd", highlightthickness=1,
                         highlightbackground="#bbb", takefocus=True, **kw)
        self.app, self.key, self.title = app, key, title
        self.media = None
        self.vs, self.vspan = 0.0, 60.0
        self.cursor = 0.0
        self.bands = []    # [(開始, 終了, 区間番号)]  色つきの帯
        self.levels = []   # [(開始, 終了, 段階 0〜2)]  自動合わせの合い具合(帯の下の細い色。手で直すと消える)
        self.marks = []    # [(開始, 終了, 種類)]      CM / カット / 暗転
        self.pts = []      # [(時刻, ラベル)]          「同じ場面」の点
        self.sel = None    # 強調する区間番号
        self.selr = None   # ドラッグで選んだ範囲 (開始, 終了)
        self._press = None
        self._pan = None
        self._grab = None  # つまんで動かしている最中の情報 (つまみ, 押した所のx, 動いたか)
        self.drag_note = None  # 動かしている最中に、つまみの横に出す文字 (時刻, 文字)
        self.hover = None      # マウスが乗っている「つまめる線」 (つまみ, 時刻)
        self.bind("<Leave>", lambda e: self._set_hover(None))
        self.bind("<Motion>", self.on_hover)
        self.bind("<Double-Button-1>", self.on_double)
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<ButtonPress-1>", self.on_press)
        self.bind("<B1-Motion>", self.on_motion)
        self.bind("<ButtonRelease-1>", self.on_release)
        self.bind("<MouseWheel>", self.on_wheel)
        self.bind("<Button-4>", lambda e: self.on_wheel(e, 1))
        self.bind("<Button-5>", lambda e: self.on_wheel(e, -1))
        self.bind("<ButtonPress-3>", self.pan_start)
        self.bind("<B3-Motion>", self.pan_move)
        self.bind("<ButtonRelease-3>", self.pan_end)
        self.sbar = None   # 下に付ける横スクロールバー(App が作って渡す)

    def x_of(self, t):
        return (t - self.vs) / self.vspan * self.winfo_width()

    def t_of(self, x):
        return self.vs + x / max(self.winfo_width(), 1) * self.vspan

    # --- マウス: クリック=カーソル / ドラッグ=範囲選択 / ホイール=拡大縮小 / 右ドラッグ=横移動
    def _handle_at(self, x):
        """x の近く(5ピクセル以内)にある、つまんで動かせる境目。なければ None。"""
        best = self._handle_t_at(x)
        return best[0] if best else None

    def _handle_t_at(self, x):
        """_handle_at と同じものを (つまみ, 時刻) で返す。"""
        best = None
        for t, h in self.app.drag_handles(self.key):
            d = abs(self.x_of(t) - x)
            if d <= 5 and (best is None or (h[0] == "pt", -d) > (best[1][0] == "pt", -best[0])):
                best = (d, h, t)
        return (best[1], best[2]) if best else None

    def _set_hover(self, ht):
        if ht != self.hover:
            self.hover = ht
            if not self._grab:
                self.redraw(fast=True)       # 波形は描き直さず、線だけ

    def on_hover(self, e):
        if self._grab or self._press:
            return
        ht = self._handle_t_at(e.x) if e.y < self.winfo_height() - 22 else None
        h = ht[0] if ht else None
        self._set_hover(ht)
        want = "sb_h_double_arrow" if h else ""
        if self["cursor"] != want:
            self.config(cursor=want)
            if h:
                self.app.say(self.app.drag_hint(h))

    def on_double(self, e):
        h = self._handle_at(e.x)
        if h:
            self._press = self._grab = None
            self.app.select_item(h[1])
            self.app.edit_item()

    def on_press(self, e):
        self.focus_set()
        self.app.set_active(self.key)
        h = self._handle_at(e.x) if e.y < self.winfo_height() - 22 else None
        if h:
            self._grab = [h, e.x, False]
            self.hover = None
            self.app.drag_begin(h)
            return
        self._press = (e.x, False)

    def on_motion(self, e):
        if self._grab:
            h, x0, _moved = self._grab
            if abs(e.x - x0) < 3 and not self._grab[2]:
                return
            self._grab[2] = True
            self.app.drag_move(self.key, h, self.t_of(e.x) - self.t_of(x0), not (e.state & 0x1))   # Shift なし = こちら側だけ
            return
        if not self._press:
            return
        x0, dragging = self._press
        if not dragging and abs(e.x - x0) < 4:
            return
        self._press = (x0, True)
        a, b = sorted((self.t_of(x0), self.t_of(e.x)))
        self.selr = (a, b)
        self.redraw()

    def on_release(self, e):
        if self._grab:
            h, _x0, moved = self._grab
            self._grab = None
            self.app.drag_end(self.key, h, moved)
            return
        if not self._press:
            return
        _x0, dragging = self._press
        self._press = None
        if dragging:
            self.app.on_range(self.key)
        else:
            self.app.set_cursor(self.key, self.t_of(e.x))

    def on_wheel(self, e, direction=None):
        d = direction if direction is not None else (1 if e.delta > 0 else -1)
        if e.state & 0x1:  # Shift: 横移動
            self.vs += -d * self.vspan * 0.2
            self.redraw()
        else:
            self.app.zoom(self.key, 0.75 if d > 0 else 1.0 / 0.75, self.t_of(e.x))

    def zoom_by(self, f, anchor):
        new = min(max(self.vspan * f, 0.05), 6 * 3600)
        self.vs = anchor - (anchor - self.vs) * new / self.vspan
        self.vspan = new

    def pan_start(self, e):
        self._pan = (e.x, self.vs, False)

    def pan_move(self, e):
        if self._pan:
            if not self._pan[2] and abs(e.x - self._pan[0]) < 4:
                return                       # ほとんど動いていないうちは、右クリック(メニュー)として扱う
            self._pan = (self._pan[0], self._pan[1], True)
            self.vs = self._pan[1] - (e.x - self._pan[0]) / self.winfo_width() * self.vspan
            self.redraw()

    def pan_end(self, e):
        pan, self._pan = self._pan, None
        if pan and not pan[2]:               # 動かさずに離した = 右クリック → その場所のメニュー
            self.focus_set()
            self.app.set_active(self.key)
            self.app.track_menu(self.key, self.t_of(e.x), self._handle_at(e.x), e.x_root, e.y_root)

    # --- 横スクロールバー
    def _range(self):
        m = self.media
        return (min(0.0, m.a_origin), max(m.end, 1.0)) if m else None

    def xview(self, *args):
        """スクロールバーからの操作。"""
        r = self._range()
        if not r or not args:
            return
        lo, hi = r
        if args[0] == "moveto":
            self.vs = lo + float(args[1]) * (hi - lo)
        elif args[0] == "scroll":
            self.vs += int(args[1]) * self.vspan * (0.9 if args[2] == "pages" else 0.1)
        self.vs = min(max(self.vs, lo - self.vspan * 0.5), hi - self.vspan * 0.5)
        self.redraw()

    def _sync_sbar(self):
        if not self.sbar:
            return
        r = self._range()
        if not r:
            self.sbar.set(0.0, 1.0)
            return
        lo, hi = r
        a = (self.vs - lo) / (hi - lo)
        b = (self.vs + self.vspan - lo) / (hi - lo)
        self.sbar.set(min(max(a, 0.0), 1.0), min(max(b, 0.0), 1.0))

    def ensure_visible(self, t):
        if t < self.vs + self.vspan * 0.05 or t > self.vs + self.vspan * 0.95:
            self.vs = t - self.vspan / 2

    @staticmethod
    def tick_label(t, step):
        sign = "-" if t < -1e-9 else ""
        t = round(abs(t), 2)
        h, m, sec = int(t // 3600), int(t % 3600 // 60), t % 60
        if step < 1:
            body = f"{m}:{sec:05.2f}" if not h else f"{h}:{m:02d}:{sec:05.2f}"
        else:
            body = f"{m}:{int(round(sec)):02d}" if not h else f"{h}:{m:02d}:{int(round(sec)):02d}"
        return sign + body

    def redraw(self, fast=False):
        """描き直す。fast=True: 表示範囲が前と同じなら、波形はそのまま残して、帯・線・文字だけ描き直す
        (境目をつまんで動かしている最中に使う。波形の計算と描画を省くので、動きがなめらかになる)。"""
        W, H = self.winfo_width(), self.winfo_height()
        key = (self.vs, self.vspan, W, H, id(self.media))
        keep = bool(fast and getattr(self, "_wave_ids", None) and getattr(self, "_wave_key", None) == key)
        if keep:
            wave = set(self._wave_ids)
            for i in self.find_all():
                if i not in wave:
                    self.delete(i)
        else:
            self.delete("all")
            self._wave_ids = []
        if W < 10:
            return
        body = H - 22  # 波形エリアの高さ (下は目盛り)
        mid = body / 2
        v1 = self.vs + self.vspan
        self._draw_under(W, body, v1)
        if keep:      # いま描いた下地を、残してある波形の下へ送る(描いた順は保つ)
            for i in self.find_all():
                if i not in wave:
                    self.tag_lower(i, self._wave_ids[0])
        else:
            before = set(self.find_all())
            self._draw_wave(W, H, body, mid, v1)
            self._wave_ids = [i for i in self.find_all() if i not in before]
            self._wave_key = key
        self._draw_over(W, H, body, v1)
        self._sync_sbar()

    def _draw_under(self, W, body, v1):
        # --- 区間の色帯 (波形の下地)
        for a, b, i in self.bands:
            xa, xb = self.x_of(a), self.x_of(b)
            if xb < 0 or xa > W:
                continue
            self.create_rectangle(max(xa, 0), 0, min(xb, W), body, fill=PASTEL[i % len(PASTEL)], outline="")
        # --- 自動合わせの合い具合 (帯のいちばん下の細い色: 緑=高い / 黄=不確か / 赤=低い)
        for a, b, lv in self.levels:
            xa, xb = self.x_of(a), self.x_of(b)
            if xb < 0 or xa > W:
                continue
            self.create_rectangle(max(xa, 0) + 1, body - (5 if lv == 0 else 8), min(xb, W) - 1, body, fill=LEVEL_COLOR[lv], outline="")
        # --- どの区間にも入らない部分 (灰色の斜線)
        if self.bands:
            cur, gaps = self.vs, []
            for a, b in sorted((a, b) for a, b, _ in self.bands):
                if a > cur:
                    gaps.append((cur, min(a, v1)))
                cur = max(cur, b)
                if cur >= v1:
                    break
            if cur < v1:
                gaps.append((cur, v1))
            for a, b in gaps:
                if b > a:
                    self.create_rectangle(max(self.x_of(a), 0), 0, min(self.x_of(b), W), body,
                                          fill="#cfd2d8", stipple="gray50", outline="")
        # --- CM / カット / 暗転 の指定
        for a, b, kind in self.marks:
            xa, xb = self.x_of(a), self.x_of(b)
            if xb < 0 or xa > W:
                continue
            col, label, tcol = self.KIND_STYLE[kind]
            x0, x1 = max(xa, 0), min(xb, W)
            self.create_rectangle(x0, 0, x1, body, fill=col, stipple="gray50", outline=tcol, dash=(3, 2))
            if x1 - x0 > 40:
                self.create_text((x0 + x1) / 2, body - 11, text=label, fill=tcol, font=("", 9, "bold"))
        # --- ドラッグで選んだ範囲
        if self.selr:
            xa, xb = self.x_of(self.selr[0]), self.x_of(self.selr[1])
            self.create_rectangle(xa, 0, xb, body, fill="#cfe3ff", outline="#2f6fd0", width=2)

    def _draw_wave(self, W, H, body, mid, v1):
        self.create_line(0, mid, W, mid, fill="#c9cfd8")
        # --- 波形
        m = self.media
        if m is None:
            self.create_text(W / 2, H / 2, text="(ファイルを読み込むとここに波形が出ます)", fill="#888")
        else:
            env = m.envelope(self.vs, v1, W)
            amp = (body - 6) / 2 * 0.95 / m.scale
            if env and env[0] == "env":
                _, cols, mn, mx = env
                top = np.column_stack([cols, mid - np.clip(mx * amp, -1e4, 1e4)])
                bot = np.column_stack([cols, mid - np.clip(mn * amp, -1e4, 1e4)])[::-1]
                self.create_polygon(np.vstack([top, bot]).ravel().tolist(), fill="#3b6ea5", outline="#3b6ea5")
            elif env:
                _, xs, ys = env
                self.create_line(np.column_stack([xs, mid - ys * amp]).ravel().tolist(), fill="#3b6ea5")

    def _draw_over(self, W, H, body, v1):
        # --- 区間の境界線・名前 (A, B, C…)
        for a, b, i in self.bands:
            xa, xb = self.x_of(a), self.x_of(b)
            if xb < 0 or xa > W:
                continue
            col = DARK[i % len(DARK)]
            w = 3 if i == self.sel else 1
            for x in (xa, xb):
                if 0 <= x <= W:
                    self.create_line(x, 0, x, body, fill=col, width=w)
            if i == self.sel:
                self.create_line(max(xa, 0), 1, min(xb, W), 1, fill=col, width=3)
                self.create_line(max(xa, 0), body - 1, min(xb, W), body - 1, fill=col, width=3)
            if xb - xa > 14:
                self.create_text(max(xa, 0) + 5, 11, text=seg_letter(i), anchor="w", fill=col, font=("", 12, "bold"))
        # --- 目盛り
        self.create_rectangle(0, body, W, H, fill="#eef0f4", outline="")
        step = next((s for s in (0.05, 0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)
                     if s * W / self.vspan >= 70), 3600)
        t = np.ceil(self.vs / step) * step
        while t < v1:
            x = self.x_of(t)
            self.create_line(x, body, x, body + 5, fill="#777")
            self.create_text(x + 2, body + 12, text=self.tick_label(t, step), anchor="w", fill="#666", font=("", 7))
            t += step
        # --- 「同じ場面」の点
        for t, label in self.pts:
            x = self.x_of(t)
            if -20 < x < W + 20:
                self.create_line(x, 0, x, body, fill="#1a9e57", width=2)
                self.create_rectangle(x, 0, x + 8 + 7 * len(label), 15, fill="#1a9e57", outline="")
                self.create_text(x + 4, 8, text=label, anchor="w", fill="white", font=("", 8, "bold"))
        if self.hover and not self._grab:      # マウスが乗っている「つまめる線」を太く
            x = self.x_of(self.hover[1])
            self.create_line(x, 0, x, body, fill="#ff8a00", width=4)
        x = self.x_of(self.cursor)
        self.create_line(x, 0, x, body, fill="#e0262d", width=1)
        if self.drag_note:
            xn = min(max(self.x_of(self.drag_note[0]) + 8, 4), max(W - 300, 4))
            tid = self.create_text(xn + 4, 30, text=self.drag_note[1], anchor="w", fill="#0b6b3a", font=("", 9, "bold"))
            bb = self.bbox(tid)
            if bb:      # 波形の上でも読めるように、白い下地を敷く
                self.tag_lower(self.create_rectangle(bb[0] - 4, bb[1] - 2, bb[2] + 4, bb[3] + 2, fill="white", outline="#0b6b3a"), tid)
        if self.selr:
            xa, xb = self.x_of(self.selr[0]), self.x_of(self.selr[1])
            self.create_text((xa + xb) / 2, 24, text=f"選択 {self.selr[1] - self.selr[0]:.2f}秒",
                             fill="#2f6fd0", font=("", 9, "bold"))
        self.create_text(W - 6, 11, text=self.title, anchor="e", fill="#333", font=("", 9, "bold"))


# ------------------------------------------------------------------ タスクバーの独立表示とアイコン

TASKBAR_APP_ID = "tatata17.syncdub"
APP_ICON_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAGWElEQVR42u2bWVcURxTH+QZ8BGL2nayKZCFGjVnFJW4sDuIyIIaoLOJuoiZvjjIsA2pGBUWNxqjgjqOJScwIDorvvCQa8zIf4eZW092n7y17qqetOUcn1Dm/U3X+fbvvrd/zTE7O2Bpbnlbe+zuKkVDeeztiJvCIkTDniuKcASRX08VDm5EkAo8hKCPkT8QTRTvzkQQCjzlJpDi9y3+wKx9JIpBFBDxdftyk5nwk2y5vgPcKeBGQQCBLSY6bFM5zv/yH4c0IZDkxVwFPTm5JIvA/IF++/JTWYgR08cfQX+BcOr+tgZAk4KkpbSEEdHGdCdD5bQ0kZAFT22MI6OL60N9UgKK+pP4kqd914AbonIcjCXj6o0gMAV1wAar6kvpTkgCd83BkAdM6QCfXbzEBivrSBiaga0D5jnOJfmnOWEQEPPNxJ/iBD2HlXIDqO6UNp0l9Mwrw29sjXMBu8AMd4q6dizMVMJo3dw2SvKyx18jFTgUM+u7tESrg2U/2gB/4EFbOBVh5c7csQOSSAKzz29sjTMCne8EP0hBmLgkw8+bum1TAmj4jFzsVcFPZwy33CBXw3Gc/QCqc68/bd5W5ODuXlYcPUgHlTWeMXOzOJep092ZwAVFIBW12T5mLMx1iNA8fTDABZ41c7FRAQntvBhXw/Of7IBW8mSrnQ1i5JGDtWSMXOxeguzeDCfgCwxRIzRS5NISZhw9RAQvXnjNysRMBWKe7N4MJmL4fUiE1U+TSEGYePjREBaw7b+RipwKGtPdmUAEvFB+AVJBmw/eUuTg7l5W39DAB688budidS9Tp7s3gArogFYH1F2xmruy1czrEP3YuznSI0byl5xbJxfes71MBt5Q93HIxn3NelztRAS/O6AY/8CGsnAuwcknAhotGLnYuwHpHPLOYtapP2dsjTMDMg+AHaQgzlwSYecvh27IAzCUBWOe3t0eogJdmHQI/OFcch7DyOBNg5VODJ6Fi4yWbgrJjRi7OztWKAvz29ggX0AN+qNjUbzO77pydx4fvMwGK72zsZwKGle9QAffTnZ0KeHn2YdBJ/A4VoKqv2HSZCjgy7OkdCyE/zRmZgC+PgE64gHjLPICj79rw+kWbuYA7oHsmBhXwypyjoBOVAF5fGDiBEmI205b3gu6ZGEzA3B9BJ/E7/1IBrUyA4v1FNSFS37alDjTPSAW8OvcY6GRO40Wo3HLVJt46n1xI9X5lzU4moB40z8gEzDsOmUQSoKivXPEAAYp3nPWin6KeCsif/xPowDnEDRzCym8wAarvLF6xi9S3f9Pgu7cLTMCCE6ADaQgzlwSYubiYM1/8VbORi10S4LO3C2MCiIDXSn4GHZAh2hbYuTg7n1l5+7eNJF9SGzZysRMBWKfq4Za7wASUnoR0kJopckmAmUsCvm4xcrFLAvT2pgJeLzsF6cCbqXI+hJVHtq5hAlqNXOzOXNRp7s0ElJ+GdJCaKXJpCDPnApaubDVysUsC9PamAt4o74V0oM1KlLk4O59ZeWRrExPQZuRipwKadPdmAhb2QTqQZu0lylycyRBmHtnGBKxqN3KxEwFYp7k3FfBm4Aykg/ODA9hAlQ+wIay8Y9taki9b3W7kYnfmok5zbyag4iykw7LVEZsFtfvsXBrCzKUhzLxjOxcQsb9PBGCdqodbLuZzzmvmVMBbi86BDugQpXYuzs5nVt6xfR0VUNdh5GKnAtbZ74hnFiW1+5W9XeACzoMO5CFGc1nAaM4FBOs6jVzssgB/vV2gAt6uvAA6IENESu1cnJ3PrHx6zVEI1nfaTAqeMnJxdtZ3frfed28XmIDFFxMIPCxVDbttSld22bkkQPGdIL4vCVC8IwlIWX+B/ox+/JJLMQQyxUCkjAyoqq9q2EMFfL/B0zsWpau6U9ZKvxIbv6Q/ikCmkAWkrq9qfJAAbfOMyAKW9gcmLL0MmWKQCVDVT67ug+rGvTYzao9rmwXvGpUETFh2OReBTDHYwQRksJcHHvwPkgnBWBSBTFBe1wPVTVGbTPXxwIjrz+ULgldyC6quJBHIWoJXilL+Y6Sg6moxAllKyNP/hiZW/xJAIMuIpvXPsYnLfw0gSQSygJCv/w4WLr+WV1hzLYbAY8oI3qHoof89WljzWz4SQhIIPOKMIFGkOCeT650Vvxc9YuTmjK3013/PaO/sco8vJgAAAABJRU5ErkJggg=="
)


def set_taskbar_identity():
    """pythonw.exe で動く他の .pyw とタスクバーで1つにまとめられないよう、専用IDを付ける(Windowsのみ)。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(TASKBAR_APP_ID)
    except Exception:  # noqa: BLE001
        pass


def set_window_taskbar_identity(win):
    """ウインドウ側にも同じIDを付ける(プロセスIDだけで分かれない環境への保険)。失敗しても無視。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()

        class GUID(ctypes.Structure):
            _fields_ = [("a", ctypes.c_ulong), ("b", ctypes.c_ushort), ("c", ctypes.c_ushort), ("d", ctypes.c_ubyte * 8)]

        class PKEY(ctypes.Structure):
            _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

        class PROPVARIANT(ctypes.Structure):
            _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                        ("r3", ctypes.c_ushort), ("p", ctypes.c_void_p), ("p2", ctypes.c_void_p)]

        def guid(txt):
            import uuid
            u = uuid.UUID(txt)
            g = GUID()
            g.a, g.b, g.c = u.time_low, u.time_mid, u.time_hi_version
            for i, v in enumerate(u.bytes[8:]):
                g.d[i] = v
            return g

        shell32, ole32 = ctypes.windll.shell32, ctypes.windll.ole32
        iid = guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")  # IID_IPropertyStore
        store = ctypes.c_void_p()
        hr = shell32.SHGetPropertyStoreForWindow(wintypes.HWND(hwnd), ctypes.byref(iid), ctypes.byref(store))
        if hr != 0 or not store.value:
            return
        vtbl = ctypes.cast(ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        key = PKEY(guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), 5)  # PKEY_AppUserModel_ID
        text = TASKBAR_APP_ID
        nbytes = (len(text) + 1) * 2
        ole32.CoTaskMemAlloc.restype = ctypes.c_void_p
        mem = ole32.CoTaskMemAlloc(nbytes)
        ctypes.memmove(mem, ctypes.create_unicode_buffer(text), nbytes)
        pv = PROPVARIANT()
        pv.vt, pv.p = 31, mem  # VT_LPWSTR
        proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PKEY), ctypes.POINTER(PROPVARIANT))
        proto(vtbl[6])(store, ctypes.byref(key), ctypes.byref(pv))               # SetValue
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtbl[7])(store)       # Commit
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(store)      # Release
        ole32.CoTaskMemFree(ctypes.c_void_p(mem))
    except Exception:  # noqa: BLE001
        pass


class RangeSelect:
    """Treeview の複数選択をエクスプローラーと同じ動きにする (起点を1つだけ持つ)。
    クリック/Ctrl+クリック=その行が起点 / Shift+クリック=起点からの範囲 / Ctrl+Shift+クリック=範囲を追加 /
    Shift+↑↓・PageUp/Down・Home/End=起点から広げる / ↑↓のみ=移動先が新しい起点 / Ctrl+A=全選択"""

    def __init__(self, tree):
        self.t, self.anchor = tree, None
        tree.configure(selectmode="extended")
        tree.bind("<Button-1>", self.click, add="+")
        tree.bind("<Control-a>", self.all)
        tree.bind("<Control-A>", self.all)
        for k in ("Up", "Down", "Prior", "Next", "Home", "End"):
            tree.bind(f"<Shift-{k}>", lambda e, k=k: self.shift_key(k))
            tree.bind(f"<KeyPress-{k}>", lambda e: self.after_move(), add="+")

    def rows(self):
        return list(self.t.get_children())

    def _anchor(self):
        rows = self.rows()
        if self.anchor in rows:
            return self.anchor
        sel = self.t.selection()
        self.anchor = self.t.focus() or (sel[0] if sel else (rows[0] if rows else None))
        return self.anchor

    def click(self, e):
        row = self.t.identify_row(e.y)
        if not row:
            return
        shift, ctrl = bool(e.state & 0x1), bool(e.state & 0x4)
        if shift:
            a, rows = self._anchor(), self.rows()
            if a in rows:
                i, j = sorted((rows.index(a), rows.index(row)))
                rng = rows[i:j + 1]
                self.t.selection_set(list(self.t.selection()) + rng if ctrl else rng)
                self.t.focus(row)
                return "break"
        self.anchor = row

    def shift_key(self, k):
        rows = self.rows()
        if not rows:
            return "break"
        a = self._anchor()
        cur = self.t.focus() if self.t.focus() in rows else a
        i = rows.index(cur)
        ni = {"Up": i - 1, "Down": i + 1, "Prior": i - 10, "Next": i + 10, "Home": 0, "End": len(rows) - 1}[k]
        ni = min(max(ni, 0), len(rows) - 1)
        lo, hi = sorted((rows.index(a), ni))
        self.t.selection_set(rows[lo:hi + 1])
        self.t.focus(rows[ni])
        self.t.see(rows[ni])
        return "break"

    def after_move(self):
        self.t.after_idle(lambda: setattr(self, "anchor", self.t.focus() or self.anchor))

    def all(self, _e=None):
        self.t.selection_set(self.rows())
        return "break"


# ------------------------------------------------------------------ アプリ


def audio_sync_info(path, sr=8000, rng=2.0):
    """書き出したファイルの日本語音声(1本目)と英語音声(2本目)を全体で突き合わせ、(ずれ秒, 山の強さ) を返す。
    ずれ: 負=日本語が早い。判定できなければ None。確認ウインドウの参考表示用。"""
    try:
        raws = []
        for i in (0, 1):
            r = _subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", f"0:a:{i}", "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                                capture_output=True, check=True, **NOWIN).stdout
            raws.append(np.frombuffer(r, dtype=np.int16).astype(np.float32))
        j, e = raws
        n = min(len(j), len(e), 90 * sr)
        if n < 3 * sr:
            return None
        a, b = e[:n], j[:n]
        if a.std() < 30 or b.std() < 30:
            return None
        R = int(rng * sr)
        m = 1 << int(np.ceil(np.log2(2 * n)))
        full = np.fft.irfft(np.fft.rfft(b, m) * np.conj(np.fft.rfft(a, m)), m)
        c = np.concatenate([full[m - R:], full[:R + 1]]) / np.sqrt(float((a * a).sum()) * float((b * b).sum()) + 1e-9)
        i = int(np.argmax(c))
        return ((i - R) / sr, float(c[i]))
    except Exception:  # noqa: BLE001
        return None


def _mmss(t):
    t = round(max(float(t), 0.0), 1)
    return f"{int(t // 60)}:{t % 60:04.1f}"


def output_check(path, sr=8000, cuts=(), ramps=(), alt=0.0):
    """書き出した動画の日本語音声(1本目)と英語音声(2本目)を比べて、おかしそうな所を探す(合成後の自動チェック用)。
    cuts: 区間の切れ目(出力の時刻)。ひと続きの区間の中では日本語の音は切れ目なくつながっているので、
          前後が合っているのに途中の1か所だけずれる、ということは起きない(測定の外れとして扱う)。
    戻り値: (問題の一覧 [文字列], 補足の一覧 [文字列])。比べられなければ (None, [理由])。"""
    try:
        raws = []
        for i in (0, 1):
            r = _subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", f"0:a:{i}", "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                                capture_output=True, **NOWIN)
            if r.returncode != 0 or len(r.stdout) < 2 * sr:
                return None, ["出力に音声が2本(日本語・英語)入っていないため、比べられませんでした。"]
            raws.append(np.frombuffer(r.stdout, dtype=np.int16))   # 長い動画でもメモリを食わないよう、16ビットのまま持つ(計算する所だけ変換)
    except Exception as ex:  # noqa: BLE001
        return None, [f"出力を読めませんでした: {ex}"]
    return check_tracks(raws[0], raws[1], sr, cuts, ramps=ramps, alt=alt)


SPEED_PAL = 25.0 / (24000.0 / 1001.0)      # PAL版の速さ(約 1.0427 倍)
SPEED_AUTO = "自動で判定する"
SPEED_MODES = {"": ("同じ速さ", 1.0), "en_pal": ("英語版が PAL版(約4%速い)", SPEED_PAL), "jp_pal": ("日本語の録画が PAL版(約4%速い)", 1.0 / SPEED_PAL)}


def stretch_ramps(segs, q=1.0):
    """伸び縮みさせてつないでいる区間の一覧 [(英語の開始, 終了, 長さの差)]。自動チェックで、その範囲のずれを数えないために使う。
    q: 版による速さの違い(日本語の時間 ÷ 英語の時間)。全体にかかっている分は、差に数えない。"""
    out = []
    for x in segs:
        if x.get("jp_start") is None or x.get("jp_end") is None:
            continue
        dl = abs((x["jp_end"] - x["jp_start"]) / q - (x["en_end"] - x["en_start"]))
        if dl > 0.01:
            out.append((float(x["en_start"]), float(x["en_end"]), dl))
    return out


def _speed_decide(E, J, rate):
    """E・J = 英語版・日本語の「できごとの並び」(平均0。1秒に rate コマ)。3通りの速さで照らし合わせて決める。
    戻り値 (キー, 点数)。キーは SPEED_MODES のもの("" = 同じ速さ)。はっきりしなければ None。
    40秒の窓(最大24個)を、日本語の全体の中から探し、一致の山の高さを見る。速さが 4% 違うと、40秒のあいだに 1.7秒ずれるので、
    山がつぶれる。声だけの場面・片方にしかない場面の窓は合わないので、よく合った3分の1の平均を点数にする。"""
    if E is None or J is None:
        return None, {}
    W = int(min(40 * rate, max(15 * rate, len(E) // 2)))
    if len(E) <= W or len(J) <= W:
        return None, {}
    starts = [int(f * (len(E) - W)) for f in np.linspace(0.03, 0.97, int(min(24, max(5, 2 * len(E) // W))))]
    wins = [E[a:a + W] for a in starts if float(np.abs(E[a:a + W]).sum()) > 1e-6]
    if len(wins) < 3:
        return None, {}
    score = {}
    for key, (_name, q) in SPEED_MODES.items():
        n = int(len(J) / q)                        # 日本語を、英語版と同じ速さの時間軸に直す
        Jq = np.interp(np.arange(n) * q, np.arange(len(J)), J)
        N = 1 << int(np.ceil(np.log2(len(Jq) + W)))
        FJ = np.fft.rfft(Jq, N)
        zs = []
        for w in wins:
            c = np.fft.irfft(FJ * np.conj(np.fft.rfft(w - w.mean(), N)), N)[: len(Jq)]
            zs.append(float((c.max() - c.mean()) / (c.std() + 1e-12)))
        zs.sort()
        score[key] = float(np.mean(zs[-max(2, len(zs) // 3):]))
    order = sorted(score, key=score.get, reverse=True)
    best, second = order[0], order[1]
    if best == "":
        return ("" if score[best] >= 8.0 and score[best] >= 1.5 * score[second] else None), score
    # 速さが違うと決めるのは、とくにはっきりしているときだけ(まちがって決めると、全体が合わなくなる)
    if score[best] >= 10.0 and score[best] >= 2.0 * score[second]:
        return best, score
    return None, score


def detect_speed(en, jp):
    """2本の速さの関係を、音から調べる(音の立ち上がりの並び。1秒に100コマ)。戻り値は _speed_decide と同じ。"""
    hop = SR // 100

    def onset(x):
        n = len(x) // hop
        if n < 2000:
            return None
        e = np.log1p(np.sqrt((x[: n * hop].reshape(n, hop).astype(np.float64) ** 2).mean(1)) * 200.0)
        d = np.maximum(np.diff(e), 0.0)
        return d - d.mean()
    return _speed_decide(onset(en.x), onset(jp.x), 100)


def detect_speed_video(en, jp):
    """2本の速さの関係を、映像から調べる(画面の変わり方の並び。1秒に10コマ)。会話ばかりで、音では決められないとき用。
    場面の切り替わりは、言葉や音が違っても同じ所に出る。動画を最後まで読むので、時間がかかる。戻り値は _speed_decide と同じ。"""
    F = 12

    def change(m):
        if not any(x.get("codec_type") == "video" for x in m.info.get("streams", [])):
            return None
        X, ok = _thumbs_box(m.path, F, None)       # 全体を読む(使えれば GPU で速くする)
        if len(X) < 20 * F:
            return None
        c = 1.0 - (X[1:] * X[:-1]).mean(1)         # となりのコマとの似かた(0 = 同じ絵、1 = まったく別の絵 = 場面の切り替わり)
        c[~(ok[1:] & ok[:-1])] = 0.0               # 真っ黒・単色の画面は使わない
        k = 2 * F + 1                              # 動きによるゆるやかな変化を引いて、切り替わりの「とがり」だけを残す
        pad = np.pad(c, k // 2, mode="edge")
        base = np.array([np.median(pad[i:i + k]) for i in range(len(c))])
        d = np.maximum(c - base, 0.0)
        d = np.convolve(d, [0.25, 0.5, 0.25], mode="same")      # 1コマのずれは許す
        return (d - d.mean()).astype(np.float64)
    return _speed_decide(change(en), change(jp), F)


def detect_speed_any(en, jp, progress=lambda f, m: None):
    """まず音で調べ、はっきりしなければ映像でも調べる。戻り値 (キー("" / "en_pal" / "jp_pal")またはNone, 何で決めたか)。"""
    k, _sc = detect_speed(en, jp)
    if k is not None:
        return k, "音"
    progress(0.0, "2本の速さが同じかどうかを、映像で調べています…(音では決められなかったため。少し時間がかかります)")
    try:
        k, _sc = detect_speed_video(en, jp)
    except Exception:  # noqa: BLE001  映像を読めないときは、決めない
        k = None
    return k, "映像"


def make_speed_proxy(path, astream, q, out, pan=""):
    """速さの違う版(PAL版)を合わせるための、作業用の小さな動画を作る。
    日本語の録画を、英語版と同じ速さに直したもの(時間が 1/q 倍。音は回転数を変える方式なので、高さも一緒に変わる)。
    これを日本語の録画のかわりに自動合わせにかけ、出てきた日本語の時刻を q 倍して、元の録画の時刻に戻す。"""
    has_v = any(x.get("codec_type") == "video" for x in probe(path).get("streams", []))
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", path]
    if has_v:
        cmd += ["-map", "0:v:0", "-vf", f"scale=320:-2,setpts=PTS/{q:.9f},fps=30000/1001",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p"]
    cmd += ["-map", f"0:a:{astream}", "-af", (pan + "," if pan else "") + f"aresample=48000,asetrate={48000 * q:.4f},aresample=16000", "-ac", "1",
            "-c:a", "pcm_s16le", "-sn", "-dn", out]
    subprocess.run(cmd, capture_output=True, check=True, stdin=subprocess.DEVNULL, **NOWIN)


def speed_view(m, q):
    """速さの違う版(PAL版)を合わせるための、「時間を 1/q 倍に読みかえた」Media の写しを作る(ファイルは作らない)。
    波形を q サンプルおきに読み直すだけ(回転数を変えるのと同じで、音の高さも一緒に変わる = make_speed_proxy の音声と同じもの)。
    写しの時刻 t は、元の録画の t×q 秒目。映像を読む所(_thumb)は、tscale を見て元の時刻に直す。
    音の特徴(立ち上がりなど)を作ってから伸び縮みさせるのではなく、波形の段階で読みかえる(特徴のほうを伸び縮みさせると、
    立ち上がりの鋭さが変わって、一致度の基準がずれる)。"""
    v = Media.__new__(Media)
    v.__dict__.update(m.__dict__)
    n = int((len(m.x) - 1) / q) if len(m.x) > 1 else 0
    x = np.empty(n, np.float32)
    step = 1 << 20
    for k0 in range(0, n, step):            # 少しずつ(約1分ぶん)。位置の配列で、メモリを食わないように
        pos = np.arange(k0, min(k0 + step, n), dtype=np.float64) * q
        i0 = int(pos[0])
        seg = m.x[i0: int(pos[-1]) + 2]
        x[k0: k0 + len(pos)] = np.interp(pos - i0, np.arange(len(seg)), seg)
    v.x = x
    v.a_origin = m.a_origin / q
    v.end = m.end / q
    v.tscale = float(q) * getattr(m, "tscale", 1.0)
    v.chunks = None
    k = len(x) // PYR
    blk = x[: k * PYR].reshape(k, PYR)
    v.mn, v.mx = (blk.min(axis=1), blk.max(axis=1)) if k else (np.zeros(0, np.float32), np.zeros(0, np.float32))
    return v


def align_speed(en, jp, by_video, q, progress=lambda f, m: None, cache=None):
    """速さの違う版どうしの自動合わせ。q = 日本語の時間 ÷ 英語の時間 (英語版が PAL版なら 1.0427、日本語の録画が PAL版なら 0.959)。
    戻り値は auto_align と同じ形。日本語の時刻は元の録画のもので、区間はすべて伸び縮み(jp_end あり)になる。
    音で合わせるときは、読みこんである波形を読みかえるだけ(speed_view)。映像も使うときだけ、作業用の動画を作る(make_speed_proxy)。"""
    import tempfile
    key = (jp.path, jp.astream, jp.ch, round(q, 6))
    px = (cache or {}).get(key)
    if not by_video:
        px = speed_view(jp, q)
    elif px is None or not os.path.exists(px.path):
        progress(0.01, "速さをそろえた作業用の動画を作っています…(1〜数分かかります)")
        fd, tmpf = tempfile.mkstemp(prefix="syncdub_speed_", suffix=".mkv")
        os.close(fd)
        try:
            make_speed_proxy(jp.path, jp.astream, q, tmpf, jp.pan)
            px = Media(tmpf)
        except BaseException:           # 失敗・中止したときは、作りかけを残さない
            rm_retry(tmpf)
            raise
        if cache is not None:
            for old in list(cache.values()):        # 前の作業用の動画は消す
                Path(old.path).unlink(missing_ok=True)
            cache.clear()
            cache[key] = px
    segs, info = (combined_align if by_video else auto_align)(en, px, lambda f, m: progress(0.1 + 0.9 * f, m))
    for sg in segs:
        d = sg["en_end"] - sg["en_start"]
        je = sg["jp_end"] if sg.get("jp_end") is not None else sg["jp_start"] + d
        sg["jp_start"], sg["jp_end"], sg["fit"] = round(sg["jp_start"] * q, 4), round(je * q, 4), "stretch"
    info["unused_jp"] = [(a * q, b * q) for a, b in (info.get("unused_jp") or [])]
    if cache is None and by_video:
        Path(px.path).unlink(missing_ok=True)
    return segs, info


def _flux_long(x, fs, pitch=1.0, block=60.0):
    """_flux と同じもの(帯域ごとの音の立ち上がり。1秒に200コマ)を、長い音でもメモリを食わないよう、block 秒ずつ作る。
    pitch: 音の高さをこの倍率だけ上げたものとして、帯域を数える(コマの時刻は変えない)。高さの違う2つの音を比べるとき、
           低いほうに「相手の高さ ÷ 自分の高さ」を入れると、同じ音が同じ帯域に入る。中身は、音を pitch 倍の速さで読みかえて
           (高さが上がる)、コマを切り出す間隔を 1/pitch に詰めているだけ。"""
    hop, n = fs / 200.0 / pitch, 128
    K = int((len(x) / pitch - n) // hop) + 1 if len(x) / pitch > n else 0
    if K < 2:
        return np.zeros((32, 0))
    step = int(block * 200)
    mags = []
    for k0 in range(0, K, step):
        st = np.round(np.arange(k0, min(k0 + step, K)) * hop).astype(np.int64)      # 読みかえた音の中での、各コマの開始位置
        L = int(st[-1] - st[0]) + n
        pos = (st[0] + np.arange(L)) * pitch
        i0, i1 = int(pos[0]), min(int(pos[-1]) + 2, len(x))
        seg = x[i0:i1].astype(np.float32)
        xr = seg[: L] if pitch == 1.0 else np.interp(pos - i0, np.arange(len(seg)), seg).astype(np.float32)
        if len(xr) < L:
            xr = np.pad(xr, (0, L - len(xr)))
        idx = (st - st[0])[:, None] + np.arange(n)[None, :]
        mg = np.abs(np.fft.rfft(xr[idx] * np.hanning(n).astype(np.float32), axis=1))[:, 1:65]
        mags.append(mg.reshape(len(mg), 32, 2).sum(2).astype(np.float32))
    mag = np.concatenate(mags)
    mag = np.log1p(mag / (float(np.median(mag)) * 4 + 1e-9))
    return np.maximum(np.diff(mag, axis=0), 0.0).T


FLUX_Z_GOOD = 8.0       # 立ち上がりで測るとき、「測れた」とする突出度。波形で測るときの「一致 0.25」に当たる(flux_lags は、この値を 0.25 に直して返す)


def flux_lags(j, e, sr, pitch=1.0):
    """check_tracks の「ずれ」を、波形ではなく音の立ち上がり(_flux)で測る版。6秒ごとに、日本語を前後3秒動かして、いちばん合う位置を見る。
    日本語と英語で音の高さが違うとき(英語版が PAL版で、日本語の高さを変えずに速さだけ合わせたとき)は、波形どうしでは合わない。
    立ち上がりの時刻は高さが違っても同じなので、こちらなら測れる。細かさは 1/200秒。
    pitch: 英語の音の高さ ÷ 日本語の音の高さ。高さをそろえてから帯域を数えるので、和音のようなはっきりした高さの音でも合う。
    戻り値は check_tracks の lags と同じ形 [(窓の開始, ずれ, 一致, ずれなしの近くの一致)]。一致は、突出度を「0.25 = 測れた」の物差しに直したもの。"""
    n = min(len(j), len(e))
    Fe = _flux_long(e[:n], sr, 1.0 / pitch if pitch < 1.0 else 1.0)        # 低いほうを、高いほうに合わせて読む(上げる方向だけ使う)
    Fj = _flux_long(j[:n], sr, pitch if pitch > 1.0 else 1.0)
    FPS = 200
    W, R, T = 6 * FPS, 3 * FPS, min(Fe.shape[1], Fj.shape[1])
    out = []
    for s0 in range(0, T - W, W):
        a = Fe[:, s0: s0 + W]
        a = a - a.mean(1, keepdims=True)
        na = float(np.linalg.norm(a))
        b0, b1 = max(0, s0 - R), min(T, s0 + W + R)
        b = Fj[:, b0:b1]
        b = b - b.mean(1, keepdims=True)
        if na < 1e-6 or float(np.linalg.norm(b)) < 1e-6:
            continue
        m = 1 << int(np.ceil(np.log2(W + b.shape[1])))
        cc = np.fft.irfft(np.fft.rfft(b, m, axis=1) * np.conj(np.fft.rfft(a, m, axis=1)), m, axis=1)[:, : b.shape[1] - W + 1].sum(0)
        e2 = np.concatenate([[0.0], np.cumsum((b ** 2).sum(0))])
        c = cc / (np.sqrt(np.maximum(e2[W:] - e2[:-W], 1e-9)) * na)
        sd = float(c.std()) + 1e-9
        z = (c - float(np.median(c))) / sd
        i = int(np.argmax(c))
        i0 = s0 - b0
        w0 = int(0.04 * FPS)
        near0 = float(z[max(i0 - w0, 0): i0 + w0 + 1].max()) if 0 <= i0 < len(z) else 0.0
        k = 0.25 / FLUX_Z_GOOD
        out.append((s0 / FPS, (i - i0) / FPS, min(float(z[i]) * k, 1.0), min(max(near0, 0.0) * k, 1.0)))
    return out


def check_tracks(j_all, e_all, sr, cuts=(), stats=None, ramps=(), alt=0.0):
    """output_check の中身。日本語と英語の音(16ビットの配列)を比べる。stats に辞書を渡すと、数字の結果も入れる。
    alt: 速さの違う版(PAL版)を合わせたときの、速さの比(日本語の時間 ÷ 英語の時間。0 = 同じ速さ)。
         日本語の高さを変えずに速さだけ合わせた出来上がりは、英語と音の高さが違うので、波形では測れない。
         波形で測れた所が少なければ、音の立ち上がりで測り直す(flux_lags。高さが比のぶん違う場合と、同じ場合の両方を試す)。"""
    j, e = j_all, e_all
    n = min(len(j), len(e))
    j, e = j[:n], e[:n]
    notes = [f"出力の長さ {_mmss(n / sr)} / 日本語と英語の音声の長さの差 {abs(len(j_all) - len(e_all)) / sr:.2f}秒"]
    issues = []
    # 1) 片方だけ音がある所
    h = sr // 4
    k = n // h
    def block_rms(x):     # 0.25秒ごとの音量。少しずつ(約2分ぶん)変換して計算する
        out = np.empty(k, np.float32)
        step = 4096
        for q in range(0, k, step):
            c = x[q * h: min(q + step, k) * h].astype(np.float32).reshape(-1, h)
            out[q: q + len(c)] = np.sqrt((c ** 2).mean(1))
        return out
    rj, re_ = block_rms(j), block_rms(e)
    pj = float(np.percentile(rj[rj > 1], 75)) if (rj > 1).any() else 0.0
    pe = float(np.percentile(re_[re_ > 1], 75)) if (re_ > 1).any() else 0.0
    if pj <= 0 or pe <= 0:
        return None, ["日本語か英語の音声が、ほぼ無音でした。"]

    def runs(mask, min_len):
        out, s0 = [], None
        for i, m in enumerate(list(mask) + [False]):
            if m and s0 is None:
                s0 = i
            elif not m and s0 is not None:
                if (i - s0) * h / sr >= min_len:
                    out.append((s0 * h / sr, i * h / sr))
                s0 = None
        return out
    for a, b in runs((re_ < 0.03 * pe) & (rj >= 0.15 * pj), 0.75):
        issues.append(f"{_mmss(a)}〜{_mmss(b)} ({b - a:.1f}秒): 英語は無音なのに、日本語の音が入っています")
    quiet_j = runs((rj < 0.03 * pj) & (re_ >= 0.15 * pe), 2.0)
    for a, b in quiet_j:
        issues.append(f"{_mmss(a)}〜{_mmss(b)} ({b - a:.1f}秒): 英語は音があるのに、日本語が無音です")
    # 1.5) 一瞬の途切れ: 日本語が鳴っている最中に、0.02〜2秒だけ完全な無音になる所(つなぎ目に無音が入った跡)
    hb = sr // 100
    kb = n // hb
    mxj = np.abs(j[: kb * hb].reshape(kb, hb)).max(1)
    src_gaps = []
    i = 0
    while i < kb:
        if mxj[i] > 12:
            i += 1
            continue
        i0 = i
        while i < kb and mxj[i] <= 12:
            i += 1
        ln = (i - i0) * hb / sr
        if not 0.02 <= ln < 2.0:
            continue
        a_, b_ = i0 * hb, i * hb
        w = int(0.2 * sr)

        def rms(x, p0, p1):
            x = x[max(p0, 0): min(p1, n)].astype(np.float32)
            return float(np.sqrt((x ** 2).mean())) if len(x) else 0.0
        if (rms(j, a_ - w, a_) >= 0.15 * pj and rms(j, b_, b_ + w) >= 0.15 * pj and rms(e, a_, b_) >= 0.1 * pe):
            if cuts and not any(a_ / sr - 0.3 <= c_ <= b_ / sr + 0.3 for c_ in cuts):
                # 区間のつなぎ目から離れている = 合成でできた途切れではなく、日本語の録画の元の音にある切れ目(台詞の息つぎなど)
                src_gaps.append(f"{_mmss(a_ / sr)}({ln:.2f}秒)")
                continue
            issues.append(f"{_mmss(a_ / sr)} あたり ({ln:.2f}秒): 日本語の音が、鳴っている最中に一瞬途切れています")
    # 2) ずれ: 6秒ごとに、日本語を前後3秒動かしていちばん合う位置を見る(BGM・効果音が同じ所でだけ分かる)
    W, R = 6 * sr, 3 * sr
    lags = []
    for s0 in range(0, n - W, W):
        a = e[s0: s0 + W].astype(np.float64)
        b0, b1 = max(0, s0 - R), min(n, s0 + W + R)
        b = j[b0:b1].astype(np.float64)
        if a.std() < 0.05 * pe or b.std() < 0.05 * pj:
            continue
        a = a - a.mean()
        m = 1 << int(np.ceil(np.log2(len(a) + len(b))))
        cc = np.fft.irfft(np.fft.rfft(b, m) * np.conj(np.fft.rfft(a, m)), m)[: len(b) - len(a) + 1]
        e2 = np.concatenate([[0.0], np.cumsum(b ** 2)])     # 窓の中の音の大きさ(足し上げの差で出す。たたみ込みで出すより、ずっと速い)
        en_ = np.sqrt(np.maximum(e2[len(a):] - e2[: -len(a)], 1e-9)) * float(np.linalg.norm(a))
        c = cc / en_
        i = int(np.argmax(c))
        i0 = s0 - b0
        # 「ずれなし」の近く(前後0.04秒)でいちばん合う値。震える音や細かく刻む音では、合う位置の候補が等間隔に並び、
        # 測定がとなりの山を選ぶことがある。ずれなしの山も同じくらい高ければ、ずれとは見なさない
        w0 = int(0.04 * sr)
        near0 = float(c[max(i0 - w0, 0): i0 + w0 + 1].max()) if 0 <= i0 < len(c) else 0.0
        lags.append((s0 / sr, (i - i0) / sr, float(c[i]), near0))
    if alt:
        ng = lambda L_: sum(1 for x in L_ if x[2] >= 0.25)  # noqa: E731
        if ng(lags) < 0.5 * max(len(lags), 1):              # 波形で半分も測れていないときだけ
            fl = max((flux_lags(j, e, sr, p) for p in (float(alt), 1.0)), key=ng)
        else:
            fl = []
        if ng(fl) > ng(lags):
            lags = fl
            notes.append("日本語と英語で音の高さが違うため、ずれは「音の立ち上がり」で測りました(細かさは 0.005秒。一致の数字は目安です)")
    if src_gaps:
        notes.append("日本語の録画の元の音にある短い無音(区間のつなぎ目ではないので、合成でできたものではありません): " + " ".join(src_gaps[:30]))
    good = [x for x in lags if x[2] >= 0.25]
    bad = [x for x in good if abs(x[1]) > 0.1 and x[3] < 0.7 * x[2]]
    amb = [x for x in good if abs(x[1]) > 0.1 and x[3] >= 0.7 * x[2]]
    # 1か所だけ外れていて、すぐ前とすぐ後(30秒以内)がどちらも合っている弱い一致(0.4未満)は、測定の外れとして扱う
    iso = []
    for x in list(bad):
        k = good.index(x)
        pv = good[k - 1] if k > 0 else None
        nx = good[k + 1] if k + 1 < len(good) else None
        if not (x[2] < 0.4 and pv and nx and abs(pv[1]) <= 0.05 and abs(nx[1]) <= 0.05):
            continue
        near = x[0] - pv[0] <= 30.0 and nx[0] - x[0] <= 30.0
        same_seg = bool(cuts) and not any(pv[0] < c_ < nx[0] + 6.0 for c_ in cuts)   # 前後の測定と同じ区間の中
        if near or same_seg:
            bad.remove(x)
            iso.append(x)
    # 音を伸び縮みさせてつないでいる範囲は、その途中で「長さの差」の分までずれるのが正しい。ずれとは数えない
    ramp = [x for x in bad if any(a - 6.0 < x[0] < b and abs(x[1]) <= dl + 0.1 for a, b, dl in ramps)]
    bad = [x for x in bad if x not in ramp]
    cur = None
    for t, lg, c, c0 in bad + [(None, None, None, None)]:
        if cur and t is not None and abs(t - cur[1] - 6.0) < 0.01 and abs(lg - cur[2]) <= 0.05:
            cur[1] = t
            continue
        if cur:
            issues.append(f"{_mmss(cur[0])}〜{_mmss(cur[1] + 6)}: 日本語の音が {abs(cur[2]):.2f}秒 {'遅れて' if cur[2] > 0 else '早く'}入っているようです (一致 {cur[3]:.2f})")
        cur = [t, t, lg, c] if t is not None else None
    if good:
        ok_n = sum(1 for x in good if abs(x[1]) <= 0.1) + len(amb) + len(ramp)
        if ramp:
            notes.append("音を少し伸び縮みさせてつないでいる所(その途中は少しずれます。ずれとは数えていません): "
                         + " ".join(f"{_mmss(x[0])}={x[1]:+.2f}" for x in ramp[:20]))
        if iso:
            notes.append("1か所だけ外れた測定(前後は合っているので、ずれとは数えていません): "
                         + " ".join(f"{_mmss(x[0])}={x[1]:+.2f}" for x in iso[:20]))
        if amb:
            notes.append("繰り返しのある音で測定があいまいな所(ずれとは数えていません): " + " ".join(_mmss(x[0]) for x in amb[:20]))
        notes.append(f"ずれを測れた所 {len(good)} か所のうち、合っていた所 {ok_n} か所 (測れなかった所 {len(lags) - len(good)} か所)")
        notes.append("測れた所のずれ(秒): " + " ".join(f"{_mmss(x[0])}={x[1]:+.2f}" for x in good[:80]))
    else:
        notes.append("ずれは測れませんでした(日本語と英語で、同じBGM・効果音がはっきり重なる所がない)")
    if stats is not None:
        skip = {id(x) for x in amb} | {id(x) for x in iso}
        real = [x for x in good if id(x) not in skip]
        stats.update({"n_meas": len(good), "n_ok": sum(1 for x in real if abs(x[1]) <= 0.1) + len(amb) + len(iso),
                      "max_abs": round(max((abs(x[1]) for x in real), default=0.0), 3),
                      "lags": [[round(x[0], 1), round(x[1], 3)] for x in real[:300]]})
    return issues, notes


# ------------------------------------------------------------------ 成功した結果の記録と、回帰チェック
RECORD_DIR = "syncdub_記録"     # このファイルと同じフォルダの中に作る(番組名が入るので、リポジトリには入れない)


def virtual_tracks(en, jp, segs, sr=None):
    """合成せずに、「この区間リストで合成したら日本語の音声はこうなる」という音を作る(回帰チェック用)。
    戻り値: (日本語, 英語) どちらも16ビット相当の配列。時刻0 = 英語版の映像の先頭。
    区間の境目のフェードは再現しない(位置と長さだけを見る)。"""
    sr = sr or SR
    n = int(round(en.end * sr))
    e = np.zeros(n, np.float32)
    i0 = int(round(en.a_origin * sr))
    a, b = max(i0, 0), min(i0 + len(en.x), n)
    if b > a:
        e[a:b] = en.x[a - i0: b - i0]
    j = np.zeros(n, np.float32)
    jo = int(round(jp.a_origin * sr))
    for sg in segs:
        if sg.get("jp_start") is None:
            continue
        d0, d1 = int(round(sg["en_start"] * sr)), min(int(round(sg["en_end"] * sr)), n)
        if d1 <= d0:
            continue
        s0 = sg["jp_start"] * sr - jo
        s1 = (sg["jp_end"] * sr - jo) if sg.get("jp_end") is not None else s0 + (d1 - d0)
        pos = np.linspace(s0, s1, d1 - d0, endpoint=False)
        ok = (pos >= 0) & (pos < len(jp.x) - 1)
        if not ok.any():
            continue
        if sg.get("jp_end") is None:
            idx = np.round(pos[ok]).astype(np.int64)
            j[d0:d1][ok] = jp.x[idx]
        else:
            p = pos[ok]               # 使う所だけを切り出して読みかえる(録画全体の位置の配列を、区間ごとに作らない)
            k0 = int(p[0])
            src = jp.x[k0: int(p[-1]) + 2]
            j[d0:d1][ok] = np.interp(p - k0, np.arange(len(src)), src)
    return (j * 32768).astype(np.int16), (e * 32768).astype(np.int16)


def segs_to_rows(segs):
    return [[round(float(s["en_start"]), 3), round(float(s["en_end"]), 3), round(float(s["jp_start"]), 3),
             None if s.get("jp_end") is None else round(float(s["jp_end"]), 3)] for s in segs if s.get("jp_start") is not None]


def measure_segs(en, jp, segs, q=1.0):
    """区間リストを、合成せずに測る。戻り値: {"issues": [...], "stats": {...}}
    q: 版による速さの違い(日本語の時間 ÷ 英語の時間。PAL版のとき 1 以外)。"""
    j, e = virtual_tracks(en, jp, segs)
    cuts = sorted({round(float(v), 3) for x in segs for v in (x["en_start"], x["en_end"])})
    stats = {}
    issues, _notes = check_tracks(j, e, SR, cuts, stats, ramps=stretch_ramps(segs, q), alt=q if q != 1.0 else 0.0)
    return {"issues": issues if issues is not None else ["(測れませんでした)"], "stats": stats}


def record_speed(rec):
    """記録したときの「速さの違い」のキー("" / "en_pal" / "jp_pal")。ベータ63 までの記録には項目がないので、合わせ方の文から読む。"""
    k = rec.get("speed")
    if k is None:
        k = next((k_ for k_, v in SPEED_MODES.items() if k_ and v[0] in str(rec.get("mode", ""))), "")
    return k if k in SPEED_MODES else ""


def align_for_record(en, jp, mode, progress=lambda f, m: None, speed=""):
    """記録と同じ合わせ方で自動合わせをして、合成に使う区間リストまで作る(画面の「自動で合わせる」と同じ流れ)。
    mode: 「音」/「音+映像」(うしろに速さの説明が付いていてもよい)。speed: SPEED_MODES のキー。"""
    by_video, q = str(mode).startswith("音+映像"), SPEED_MODES[speed][1]
    if speed:
        segs, info = align_speed(en, jp, by_video, q, progress)
    else:
        segs, info = (combined_align if by_video else auto_align)(en, jp, progress)
    if not info.get("ok") or not segs:
        raise RuntimeError(info.get("msg") or "自動で合わせられませんでした")
    items = items_from_segs(segs, float(en.end))
    built, _extra, _warns = build_from_items(items, (min(0.0, en.a_origin), en.end), (min(0.0, jp.a_origin), jp.end), q)
    return [s for s in built if s.get("jp_start") is not None]


def diff_rows(old, new, tol=0.02):
    """区間リストの違いを、読める文にする。同じなら空のリスト。"""
    out = []
    if len(old) != len(new):
        out.append(f"  区間の数が {len(old)} → {len(new)} に変わりました")
        fmt = lambda r: f"{r[0]:.2f}〜{r[1]:.2f}→{r[2]:.2f}" + ("" if r[3] is None else f"〜{r[3]:.2f}")  # noqa: E731
        ko = {(round(r[0], 1), round(r[2], 1)) for r in old}
        kn = {(round(r[0], 1), round(r[2], 1)) for r in new}
        gone = [fmt(r) for r in old if (round(r[0], 1), round(r[2], 1)) not in kn]
        came = [fmt(r) for r in new if (round(r[0], 1), round(r[2], 1)) not in ko]
        if gone:
            out.append("  なくなった区間: " + " / ".join(gone[:8]))
        if came:
            out.append("  新しい区間: " + " / ".join(came[:8]))
        return out
    names = ("英語の開始", "英語の終了", "日本語の開始", "日本語の終了")
    for k, (a, b) in enumerate(zip(old, new)):
        ch = []
        for q in range(4):
            if (a[q] is None) != (b[q] is None):
                ch.append("伸縮なし→あり" if a[q] is None else "伸縮あり→なし")
            elif a[q] is not None and abs(a[q] - b[q]) > tol:
                ch.append(f"{names[q]} {a[q]:.2f}→{b[q]:.2f} ({b[q] - a[q]:+.2f})")
        if ch:
            out.append(f"  区間{k + 1} (英語 {a[0]:.1f}秒〜): " + "、".join(ch))
    return out


def compare_record(rec, progress=lambda f, m: None):
    """記録1件を、今の版でやり直して比べる。戻り値: (判定, [詳細の行])"""
    if not (os.path.exists(rec["en"]) and os.path.exists(rec["jp"])):
        return "素材が見つからない", [f"  英語版: {rec['en']}", f"  日本語: {rec['jp']}"]
    en = Media(rec["en"])
    jp = Media(rec["jp"], int(rec.get("jp_ast", 0)), ch=rec.get("jp_ch", ""))
    sp = record_speed(rec)
    segs = align_for_record(en, jp, rec.get("mode", "音"), progress, sp)
    rows = segs_to_rows(segs)
    now = measure_segs(en, jp, segs, SPEED_MODES[sp][1])
    old = rec.get("virtual") or {"issues": [], "stats": {}}
    lines = diff_rows(rec["segs"], rows)
    so, sn = old.get("stats", {}), now["stats"]

    def score(m_, st):
        return (len(m_["issues"]), -(st.get("n_ok", 0) - 0), round(st.get("max_abs", 0.0), 2))
    worse = (len(now["issues"]) > len(old["issues"]) or sn.get("n_ok", 0) < so.get("n_ok", 0) - 1
             or sn.get("max_abs", 0.0) > so.get("max_abs", 0.0) + 0.03)
    better = not worse and score(now, sn) < score(old, so)
    ms = (f"  測定: おかしそうな所 {len(old['issues'])}→{len(now['issues'])} 件 / 合っていた所 "
          f"{so.get('n_ok', '?')}/{so.get('n_meas', '?')}→{sn.get('n_ok', '?')}/{sn.get('n_meas', '?')} / "
          f"いちばん大きいずれ {so.get('max_abs', 0.0):.2f}→{sn.get('max_abs', 0.0):.2f}秒")
    if not lines and not worse and len(now["issues"]) == len(old["issues"]):
        return "変化なし", [ms]
    lines.append(ms)
    for x in now["issues"][:10]:
        if x not in old["issues"]:
            lines.append("  新しく出た: " + x)
    verdict = "変化あり・測定が悪くなった(要確認)" if worse else ("変化あり・測定は良くなった" if better else "変化あり・測定は同じ")
    return verdict, lines + [("  今の区間: " + json.dumps(rows, ensure_ascii=False))]


def load_records(base):
    recs = []
    d = Path(base) / RECORD_DIR
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            r["_file"] = str(f)
            recs.append(r)
        except Exception:  # noqa: BLE001
            pass
    return recs


FAIL_DIR = "合わなかった所"      # RECORD_DIR の中。成功の記録とは別のフォルダ(1素材・1つの合わせ方につき1ファイルで、合わなかった所を足していく)
FAIL_KINDS = ("音がずれている", "別の場面の音が入っている", "音が出ない(無音になっている)", "余計な音が入っている(CMなど)", "その他")
FAIL_TOL = 0.10                  # 正しい位置との差がこれ以内なら「直った」


def jp_at(rows, t):
    """区間リスト(segs_to_rows の形)で、英語版の t 秒目に出る日本語の録画の時刻。どの区間にも入らなければ None(無音)。"""
    for a, b, js, je in rows:
        if a - 1e-6 <= t < b:
            return js + (t - a) * ((je - js) / (b - a) if je is not None and b > a else 1.0)
    return None


def load_fail_records(base):
    recs = []
    d = Path(base) / RECORD_DIR / FAIL_DIR
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            if r.get("points"):
                r["_file"] = str(f)
                recs.append(r)
        except Exception:  # noqa: BLE001
            pass
    return recs


def compare_fail_record(rec, progress=lambda f, m: None):
    """合わなかった所の記録1件を、今の版の自動合わせでやり直して確かめる。戻り値: (判定, [詳細の行])"""
    if not (os.path.exists(rec["en"]) and os.path.exists(rec["jp"])):
        return "素材が見つからない", [f"  英語版: {rec['en']}", f"  日本語: {rec['jp']}"]
    en = Media(rec["en"])
    jp = Media(rec["jp"], int(rec.get("jp_ast", 0)), ch=rec.get("jp_ch", ""))
    rows = segs_to_rows(align_for_record(en, jp, rec.get("mode", "音"), progress, record_speed(rec)))
    lines, fixed, still, unk = [], 0, 0, 0
    show = lambda v: "無音" if v is None else f"{v:.2f}"  # noqa: E731
    for p in rec["points"]:
        now = jp_at(rows, p["en"])
        head = f"  英語版 {_mmss(p['en'])} ({p['en']:.2f}秒) [{p.get('kind', '')}]"
        if p.get("jp_ok") is not None:
            if now is not None and abs(now - p["jp_ok"]) <= FAIL_TOL:
                fixed += 1
                lines.append(f"{head}: 直った (日本語 {show(now)} / 正しい位置 {p['jp_ok']:.2f})")
            else:
                still += 1
                d = "" if now is None else f"、差 {now - p['jp_ok']:+.2f}秒"
                lines.append(f"{head}: まだ合わない (日本語 {show(now)} / 正しい位置 {p['jp_ok']:.2f}{d})")
        else:       # 正しい位置が分からない記録: 記録したときと結果が変わったかだけを見る
            unk += 1
            was = p.get("jp_got")
            same = (was is None and now is None) or (was is not None and now is not None and abs(was - now) <= FAIL_TOL)
            lines.append(f"{head}: {'記録のときと同じ結果' if same else '結果が変わった(聞いて確かめてください)'} (日本語 {show(was)} → {show(now)})")
        if p.get("memo"):
            lines.append(f"    メモ: {p['memo']}")
    v = "まだ合わない所がある" if still else ("全部直った" if fixed and not unk else ("直った所あり・残りは聞いて確認" if fixed else "聞いて確認"))
    return v, lines


def jp_near(rows, t):
    """jp_at と同じ。ただし、どの区間にも入らない所では、いちばん近い区間のずれをそのまま当てはめた目安を返す(区間が1つもなければ None)。"""
    v = jp_at(rows, t)
    if v is not None or not rows:
        return v
    a, b, js, _je = min(rows, key=lambda r: min(abs(t - r[0]), abs(t - r[1])))
    return js + (t - a)


def export_clip(src, start, dur, dst, astream=None, height=360):
    """報告用の切り抜きを作る(小さく作り直す。映像は高さ360・音声はAAC)。astream: 使う音声の番号(None なら全部)。
    start は、ファイルの頭からの秒。映像がないファイルは、音声だけになる。"""
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{max(start, 0.0):.3f}", "-t", f"{dur:.3f}", "-i", str(src),
           "-map", "0:v:0?", "-map", "0:a" if astream is None else f"0:a:{astream}",
           "-vf", f"scale=-2:{height}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k", "-sn", "-dn", "-avoid_negative_ts", "make_zero", str(dst)]
    r = subprocess.run(cmd, capture_output=True, **NOWIN)
    if r.returncode != 0 or not Path(dst).exists() or Path(dst).stat().st_size < 1000:
        raise RuntimeError(r.stderr.decode(errors="ignore")[-400:] or "切り抜きを作れませんでした")


def export_report_pack(folder, t_en, pad, en, jp, rows, out_path=None, text="", say=lambda m: None):
    """報告用のファイルを、1つのフォルダにまとめて出す。戻り値: [できたファイルの名前], [作れなかったものの説明]。
    en / jp: Media。rows: 合成に使う区間(segs_to_rows の形)。t_en: おかしい所(英語版の時刻 = 出来上がりの時刻)。
    出すもの: 英語版・日本語の録画・(あれば)出来上がり の切り抜き(前後 pad 秒)と、説明のテキスト。元のファイルは変えない。"""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    made, failed = [], []
    a = max(t_en - pad, 0.0)
    d = (t_en + pad) - a
    t_jp = jp_near(rows, t_en)
    plan = [("英語版.mp4", en.path, a + en.voff, d, 0, f"英語版の {a:.2f}秒〜{a + d:.2f}秒")]
    if t_jp is not None:
        ja = max(t_jp - pad, 0.0)
        plan.append(("日本語の録画.mp4", jp.path, ja + jp.voff, (t_jp + pad) - ja, jp.astream,
                     f"日本語の録画の {ja:.2f}秒〜{t_jp + pad:.2f}秒 (おかしい所に当たる位置は {t_jp:.2f}秒"
                     + ("" if jp_at(rows, t_en) is not None else "。区間の外なので、近い区間からの目安") + ")"))
    else:
        failed.append("日本語の録画の切り抜き: 区間が1つもないので、位置を決められませんでした")
    if out_path and os.path.exists(out_path):
        plan.append(("出来上がり.mp4", out_path, a, d, None, f"出来上がりの {a:.2f}秒〜{a + d:.2f}秒 (音声は全部)"))
    L = [text.rstrip(), "", "■ 切り抜き (どれも小さく作り直したものです。時刻は、元のファイルの映像の頭から)"]
    for name, src, st, du, ast, desc in plan:
        say(f"{name} を作っています…")
        try:
            export_clip(src, st, du, folder / name, ast)
            made.append(name)
            L.append(f"  {name}: {desc}")
        except Exception as ex:  # noqa: BLE001
            failed.append(f"{name}: {str(ex).strip()[-200:]}")
            L.append(f"  {name}: 作れませんでした")
    (folder / "報告.txt").write_text("\n".join(L) + "\n", encoding="utf-8")
    made.append("報告.txt")
    return made, failed


def run_regress(base, say=print, progress=lambda f, m: None):
    """記録を全部やり直して比べ、報告文を返す。成功の記録のあとに、合わなかった所の記録も確かめる。"""
    recs = load_records(base)
    fails = load_fail_records(base)
    total = max(len(recs) + len(fails), 1)
    L = [f"syncdub 回帰チェック  {ver_label()}  {datetime.now():%Y-%m-%d %H:%M}  記録 {len(recs)} 件 / 合わなかった所の記録 {len(fails)} 件", ""]
    tally = {}
    ftally = {}
    FL = []
    for k, r in enumerate(fails):
        say(f"(合わなかった所 {k + 1}/{len(fails)}) {r.get('name', '?')} …")
        try:
            v, lines = compare_fail_record(r, lambda f, m, k=k: progress((len(recs) + k + f) / total, m))
        except Exception as ex:  # noqa: BLE001
            v, lines = "エラー", [f"  {ex}"]
        ftally[v] = ftally.get(v, 0) + 1
        FL.append(f"■ [合わなかった所] {r.get('name', '?')} [{r.get('mode', '音')}] → {v}")
        FL += lines + [""]
    for k, r in enumerate(recs):
        say(f"({k + 1}/{len(recs)}) {r.get('name', '?')} …")
        try:
            v, lines = compare_record(r, lambda f, m, k=k: progress((k + f) / total, m))
        except Exception as ex:  # noqa: BLE001
            v, lines = "エラー", [f"  {ex}"]
        tally[v] = tally.get(v, 0) + 1
        L.append(f"■ {r.get('name', '?')} [{r.get('mode', '音')} / 記録した版 v{r.get('version', '?')}{(' ベータ' + str(r['beta'])) if r.get('beta') else ''}] → {v}")
        L += lines
        if r.get("memo"):
            L.append(f"  記録のメモ: {r['memo']}")
        L.append("")
    L += FL
    L.insert(1, "まとめ: " + (" / ".join(f"{k} {v}件" for k, v in tally.items()) if tally else "成功の記録はありません")
             + (" || 合わなかった所: " + " / ".join(f"{k} {v}件" for k, v in ftally.items()) if ftally else ""))
    return "\n".join(L)


def preview_map(segs, x):
    """出力の x 秒目に出ている映像は、日本語の録画の何秒か(録画の映像の先頭=0基準)。segs は書き出しの区間(つないで出力される)。"""
    ox = 0.0
    for sg in segs:
        ln = sg["en_end"] - sg["en_start"]
        if x <= ox + ln + 1e-6 or sg is segs[-1]:
            f = min(max(x - ox, 0.0), ln)
            if sg.get("jp_end") is not None and ln > 0:
                return sg["jp_start"] + f * (sg["jp_end"] - sg["jp_start"]) / ln
            return sg["jp_start"] + f
        ox += ln
    return None


class ReviewWindow(tk.Toplevel):
    """ベータ版用の確認ウインドウ: 書き出したもののうち怪しいものを、日本語版と英語版の画面を並べて見比べ、判定をつけて保存する。"""
    JUDGES = ["未確認", "OK", "音ズレ", "別物(映像が違う)", "その他"]
    N = 4
    W = 200

    def __init__(self, app, results, outd):
        super().__init__(app)
        self.app, self.results, self.outd = app, results, Path(outd)
        self.title(f"確認ウインドウ (ベータ版) - {len(results)} 本")
        self.geometry("1360x800")
        self.cache, self.tok, self.cur = {}, 0, None
        self.judge = {id(r): "未確認" for r in results}
        self.memo = {id(r): "" for r in results}
        self.lag = {}
        top = ttk.Frame(self)
        top.pack(fill="both", expand=True)
        pw = ttk.PanedWindow(top, orient="horizontal")
        pw.pack(fill="both", expand=True)
        left = ttk.Frame(pw)
        right = ttk.Frame(pw)
        pw.add(left, weight=1)
        pw.add(right, weight=3)
        # --- 左: 一覧と判定
        self.only = tk.BooleanVar(value=True)
        ttk.Checkbutton(left, text="怪しいものだけ表示(要確認・短縮版・音ズレ補正・映像0.8未満)", variable=self.only, command=self._fill).pack(anchor="w", padx=6, pady=4)
        lf = ttk.Frame(left)
        lf.pack(fill="both", expand=True, padx=6)
        self.tree = ttk.Treeview(lf, columns=("j", "cm", "v", "lag", "jp"), show="headings", selectmode="browse")
        for c, h, w in (("j", "判定", 110), ("cm", "CM", 70), ("v", "映像", 50), ("lag", "音ズレ測定", 130), ("jp", "録画", 160)):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="w")
        for j_, col in (("OK", "#1f6f43"), ("音ズレ", "#b3541e"), ("別物(映像が違う)", "#b0262f"), ("その他", "#555")):
            self.tree.tag_configure(j_, foreground=col)
        self.tree.pack(side="left", fill="both", expand=True)
        vscroll(self.tree)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._select())
        jf = ttk.LabelFrame(left, text=" 判定(キー 1〜4) ")
        jf.pack(fill="x", padx=6, pady=6)
        self.jv = tk.StringVar(value="未確認")
        for i, nm in enumerate(self.JUDGES[1:], 1):
            ttk.Radiobutton(jf, text=f"{i} {nm}", value=nm, variable=self.jv, command=self._set_judge).pack(anchor="w", padx=8)
        ttk.Radiobutton(jf, text="0 未確認に戻す", value="未確認", variable=self.jv, command=self._set_judge).pack(anchor="w", padx=8)
        mf = ttk.Frame(left)
        mf.pack(fill="x", padx=6)
        ttk.Label(mf, text="メモ:").pack(side="left")
        self.mv = tk.StringVar()
        me = ttk.Entry(mf, textvariable=self.mv)
        me.pack(side="left", fill="x", expand=True, padx=4)
        me.bind("<KeyRelease>", lambda e: self._set_memo())
        bf = ttk.Frame(left)
        bf.pack(fill="x", padx=6, pady=6)
        ttk.Button(bf, text="結果を保存", command=self._save).pack(side="left")
        ttk.Button(bf, text="結果をコピー(会話に貼る用)", command=self._copy).pack(side="left", padx=6)
        self.note = ttk.Label(left, text="", foreground="#1f6f43", wraplength=460, justify="left")
        self.note.pack(fill="x", padx=6, pady=(0, 6))
        for k in "01234":
            self.bind(k, lambda e, k=k: self._key(k))
        # --- 右: 画面の比較
        self.info = ttk.Label(right, text="", justify="left", wraplength=980)
        self.info.pack(anchor="w", padx=8, pady=6)
        self.rows = []
        for title in ("日本語版(録画)", "英語版(書き出した映像)"):
            ttk.Label(right, text=title, font=("", 10, "bold")).pack(anchor="w", padx=8)
            fr = ttk.Frame(right)
            fr.pack(anchor="w", padx=8, pady=(2, 10))
            cells = []
            for _ in range(self.N):
                c = ttk.Frame(fr)
                c.pack(side="left", padx=(0, 8))
                im = ttk.Label(c, text="", anchor="center", width=int(self.W / 7))
                im.pack()
                tx = ttk.Label(c, text="", foreground="#667")
                tx.pack()
                cells.append((im, tx))
            self.rows.append(cells)
        self._fill()
        self.after(200, lambda: pw.sashpos(0, 500))
        threading.Thread(target=self._measure, daemon=True).start()

    def _suspicious(self, r):
        return bool(r["why"] or r["short"] or r["lagfix"] is not None or (r["v"] is not None and r["v"] < 0.8))

    def _fill(self):
        sel = self.cur
        self.tree.delete(*self.tree.get_children())
        self.shown = [r for r in self.results if (not self.only.get()) or self._suspicious(r)]
        for i, r in enumerate(self.shown):
            self.tree.insert("", "end", iid=str(i), tags=(self.judge[id(r)],), values=self._vals(r))
        if self.shown:
            i = self.shown.index(sel) if sel in self.shown else 0
            self.tree.selection_set(str(i))
            self.tree.focus(str(i))
            self.tree.see(str(i))

    def _vals(self, r):
        lg = self.lag.get(id(r))
        lgs = "…" if id(r) not in self.lag else ("判定不能" if lg is None else ("ほぼ0" if abs(lg[0]) < 0.06 else f"{lg[0]:+.2f}秒"))
        tag = ("補正済 " if r["lagfix"] is not None else "") + ("短縮 " if r["short"] else "") + ("要確認 " if r["why"] else "")
        return (self.judge[id(r)], r["cm"], f"{r['v']:.2f}" if r["v"] is not None else "-", tag + lgs, r["jp_name"])

    def _refresh_row(self, r):
        if r in self.shown:
            self.tree.item(str(self.shown.index(r)), values=self._vals(r), tags=(self.judge[id(r)],))

    def _measure(self):
        for r in self.results:
            try:
                self.lag[id(r)] = audio_sync_info(r["out"])
            except Exception:  # noqa: BLE001
                self.lag[id(r)] = None
            try:
                self.app.q.put(lambda r=r: self._refresh_row(r))
            except tk.TclError:
                return

    def _key(self, k):
        if isinstance(self.focus_get(), ttk.Entry):
            return
        if k == "0":
            self.jv.set("未確認")
        else:
            self.jv.set(self.JUDGES[int(k)])
        self._set_judge()
        i = self.shown.index(self.cur) if self.cur in self.shown else -1
        if k != "0" and 0 <= i < len(self.shown) - 1:   # 判定したら次へ進む
            self.tree.selection_set(str(i + 1))
            self.tree.focus(str(i + 1))
            self.tree.see(str(i + 1))

    def _set_judge(self):
        if self.cur is not None:
            self.judge[id(self.cur)] = self.jv.get()
            self._refresh_row(self.cur)

    def _set_memo(self):
        if self.cur is not None:
            self.memo[id(self.cur)] = self.mv.get()

    def _select(self):
        sel = self.tree.selection()
        if not sel:
            return
        r = self.shown[int(sel[0])]
        self.cur = r
        self.jv.set(self.judge[id(r)])
        self.mv.set(self.memo[id(r)])
        bits = [f"{r['cm']}  {r['name']}", f"録画: {r['jp_name']}  (録画の {r['t']:.1f} 秒付近)"]
        fl = []
        if r["why"]:
            fl.append("要確認: " + "・".join(r["why"]))
        if r["short"]:
            fl.append("短縮版")
        if r["lagfix"] is not None:
            fl.append(f"音ズレを自動補正({r['lagfix']:+.2f}秒)")
        fl.append(f"映像 {r['v']:.2f}" if r["v"] is not None else "映像 -")
        fl.append(f"音の強さ {r['z']:.1f}")
        self.info.config(text="\n".join(bits) + "\n" + " / ".join(fl))
        self._thumbs(r)

    def _thumbs(self, r):
        self.tok += 1
        tok = self.tok
        for row in self.rows:
            for im, tx in row:
                im.config(image="", text="…")
                im._img = None
                tx.config(text="")

        def grab(path, t):
            key = (path, round(t, 2))
            png = self.cache.get(key)
            if png is None:
                try:
                    png = _subprocess.run(video_read_cmd(path, max(0.0, t), None, f"scale={self.W}:-2",
                                                         ["-f", "image2pipe", "-c:v", "png", "-"], one=True),
                                          capture_output=True, **NOWIN).stdout or b""
                except Exception:  # noqa: BLE001
                    png = b""
                if png:
                    self.cache[key] = png
            return png

        def work():
            try:
                dur = float(probe(r["out"])["format"]["duration"])
            except Exception:  # noqa: BLE001
                dur = max(1.0, sum(sg["en_end"] - sg["en_start"] for sg in r["segs"]))
            try:
                jvoff = video_start_offset(probe(r["jp"]))
            except Exception:  # noqa: BLE001
                jvoff = 0.0
            xs = [dur * (0.06 + 0.88 * i / (self.N - 1)) for i in range(self.N)]
            for i, x in enumerate(xs):
                if tok != self.tok:
                    return
                jt = preview_map(r["segs"], x)
                pj = grab(r["jp"], jt + jvoff) if jt is not None else b""
                pe = grab(r["out"], x)
                self.app.q.put(lambda i=i, x=x, jt=jt, pj=pj, pe=pe: self._show(tok, i, x, jt, pj, pe))
        threading.Thread(target=work, daemon=True).start()

    def _show(self, tok, i, x, jt, pj, pe):
        if tok != self.tok:
            return
        for row, png, cap in ((self.rows[0], pj, f"録画 {jt:.1f}秒" if jt is not None else "-"), (self.rows[1], pe, f"出力 {x:.1f}秒")):
            im, tx = row[i]
            try:
                img = tk.PhotoImage(data=base64.b64encode(png)) if png else None
            except tk.TclError:
                img = None
            im._img = img
            im.config(image=img if img else "", text="" if img else "(取れませんでした)")
            tx.config(text=cap)

    def _rows(self):
        out = []
        for r in self.results:
            lg = self.lag.get(id(r))
            out.append({"判定": self.judge[id(r)], "メモ": self.memo[id(r)], "CM": r["cm"], "出力": r["name"], "録画": r["jp_name"],
                        "録画の時刻": round(r["t"], 2), "映像": r["v"], "音の強さ": round(r["z"], 1), "短縮版": r["short"], "細かい編集": r["fine"],
                        "要確認の理由": r["why"], "音ズレ自動補正": r["lagfix"],
                        "音ズレ測定": (None if not lg else round(lg[0], 3)), "音ズレ測定の強さ": (None if not lg else round(lg[1], 2)),
                        "区間": r["segs"]})
        return out

    def _text(self):
        head = f"syncdub 確認結果 {ver_label()}  {datetime.now():%Y-%m-%d %H:%M}"
        lines = [head, "判定\tCM\t映像\t音\t短縮\t要確認\t自動補正\t音ズレ測定\t録画\t録画の時刻\t出力\tメモ"]
        for x in self._rows():
            lines.append("\t".join(str(v) for v in (
                x["判定"], x["CM"], x["映像"], x["音の強さ"], "短縮" if x["短縮版"] else "", "・".join(x["要確認の理由"]),
                "" if x["音ズレ自動補正"] is None else f"{x['音ズレ自動補正']:+.2f}", "" if x["音ズレ測定"] is None else f"{x['音ズレ測定']:+.2f}",
                x["録画"], x["録画の時刻"], x["出力"], x["メモ"])))
        return "\n".join(lines) + "\n"

    def _save(self):
        try:
            self.outd.mkdir(parents=True, exist_ok=True)
            (self.outd / "syncdub_確認結果.json").write_text(json.dumps({"version": APP_VERSION, "items": self._rows()}, ensure_ascii=False, indent=1), encoding="utf-8")
            (self.outd / "syncdub_確認結果.txt").write_text(self._text(), encoding="utf-8")
            self.note.config(text=f"保存しました: {self.outd / 'syncdub_確認結果.json'}(と .txt)", foreground="#1f6f43")
        except OSError as ex:
            self.note.config(text=f"保存できませんでした: {ex}", foreground="#b0262f")

    def _copy(self):
        self.clipboard_clear()
        self.clipboard_append(self._text())
        self.note.config(text="コピーしました。会話に貼り付けてください。", foreground="#1f6f43")


class App(_TkBase):
    def __init__(self):
        super().__init__()
        self.title("syncdub - 吹き替え音声シンクロツール" + ("  【ベータ版】" if BETA_REVIEW else ""))
        try:  # 専用アイコン (True: 後から開くウインドウにも同じアイコン)
            self._icon = tk.PhotoImage(data=APP_ICON_PNG_B64)
            self.iconphoto(True, self._icon)
        except Exception:  # noqa: BLE001
            pass
        self.geometry("1280x980")
        self.media = {"en": None, "jp": None}
        self.items = []        # ユーザーの指定 (同じ場面 / CM / 暗転・長さ違い / カット)
        self.segs = []         # items から自動計算した区間 (エンジンに渡す)
        self.extra_segs = []   # 英語版の音声をそのまま使う区間
        self.warns = []
        self.undo_st, self.redo_st, self._last = [], [], []  # 元に戻す用 (履歴の1件 = (指定の一覧, 要確認の情報))
        self._last_flags = None
        self.auto_flags = None  # 自動検出直後の「要確認」情報 (手で直すと消える)
        self.active = "en"
        self.proj_path = None
        self.out_path = tk.StringVar()
        self.q = queue.Queue()
        self.play_proc = None
        self.pv_job = {}
        self.pv_token = {"en": 0, "jp": 0}
        self.pv_img = {}
        self._on = set()       # いま動いている処理("load" / "auto" / "render" / "pack")。動いている間は、重ねて始められないようにする
        self._jobs = {}        # 中止できる処理 {"auto" / "render" / "clip" / "find": (Job, スレッド)}
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._poll)
        self._setup_dnd()
        if self.auto_upd.get():
            self.after(1500, lambda: self.check_update(False))
        for k in ("s", "a", "p", "space", "Left", "Right", "Tab", "Up", "Down", "Escape", "Home"):
            self.bind_all(f"<KeyPress-{k}>" if len(k) > 1 else f"<Key-{k}>", self._key)
        for k in ("S", "A", "P"):      # CapsLock がオンのとき
            self.bind_all(f"<Key-{k}>", self._key)
        # ボタンを押したあと、フォーカスが残って Space/Enter で再実行されないようにする
        self.bind_class("TButton", "<ButtonRelease-1>", lambda e: self.after(50, self._unfocus), add="+")
        for seq, fn in (("<Control-z>", self.undo), ("<Control-Z>", self.undo), ("<Control-y>", self.redo),
                        ("<Control-Y>", self.redo)):
            # 手動調整タブを開いているときだけ効く(ほかのタブで押して、見えない所で区間が変わらないように)
            self.bind_all(seq, lambda e, fn=fn: None if (isinstance(self.focus_get(), (tk.Entry, ttk.Entry, tk.Text))
                                                        or self.nb.select() != str(self.manual)) else fn())
        def ok_(fn):
            return lambda e: None if isinstance(self.focus_get(), (tk.Entry, ttk.Entry, tk.Text)) else (fn(), "break")[1]
        for seq, fn in (("<Control-Shift-z>", self.redo), ("<Control-Shift-Z>", self.redo),
                        ("<Control-s>", lambda: self.save_project(ask=False)), ("<Control-S>", lambda: self.save_project(ask=True)),
                        ("<Control-o>", self.open_project), ("<Control-0>", self.fit_all),
                        ("<Control-plus>", lambda: self.zoom_key(0.7)), ("<Control-equal>", lambda: self.zoom_key(0.7)),
                        ("<Control-minus>", lambda: self.zoom_key(1 / 0.7))):
            self.bind_all(seq, ok_(fn))
        self.bind_all("<Shift-Left>", self._key)
        self.bind_all("<Shift-Right>", self._key)
        self.bind_all("<Control-Left>", self._key)
        self.bind_all("<Control-Right>", self._key)

    # ---------- UI ----------
    def _build(self):
        self.en_var, self.jp_var = tk.StringVar(), tk.StringVar()
        self.jp_ast = tk.IntVar(value=0)
        self.jp_ch = tk.StringVar(value=JP_CH[""])
        self._build_header()
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=4, pady=2)
        self.easy, self.manual, self.clipt, self.findt = (ttk.Frame(self.nb), ttk.Frame(self.nb), ttk.Frame(self.nb),
                                                          ttk.Frame(self.nb))
        self.nb.add(self.easy, text="   かんたん (1本に合わせる)   ")
        self.nb.add(self.clipt, text="   切り出し (長い映像から一部だけ)   ")
        self.nb.add(self.findt, text="   録画から探す (CMの日本語版を集める)   ")
        self.nb.add(self.manual, text="   手動調整 (細かく直す)   ")
        self._hdr.lift()
        top = ttk.Frame(self.manual, padding=6)
        top.pack(fill="x")
        ttk.Label(top, text="英語版の映像").grid(row=0, column=0, sticky="w")
        self.en_ent = ttk.Entry(top, textvariable=self.en_var)
        self.en_ent.grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(top, text="参照", command=lambda: self._browse(self.en_var)).grid(row=0, column=2)
        ttk.Label(top, text="日本語の録画").grid(row=1, column=0, sticky="w")
        self.jp_ent = ttk.Entry(top, textvariable=self.jp_var)
        self.jp_ent.grid(row=1, column=1, sticky="ew", padx=4)
        ttk.Button(top, text="参照", command=lambda: self._browse(self.jp_var)).grid(row=1, column=2)
        f = ttk.Frame(top)
        f.grid(row=1, column=3, padx=6)
        ttk.Label(f, text="日本語の音声番号").pack(side="left")
        ttk.Spinbox(f, from_=0, to=9, width=3, textvariable=self.jp_ast).pack(side="left")
        ttk.Button(top, text="読み込む", command=self.load_media).grid(row=0, column=3, rowspan=1, padx=6)
        ttk.Button(top, text="設定を開く", command=self.open_project).grid(row=0, column=4, padx=2)
        ttk.Button(top, text="設定を保存", command=self.save_project).grid(row=1, column=4, padx=2)
        top.columnconfigure(1, weight=1)

        tk.Label(self.manual, justify="left", anchor="w", bg="#fff8e1", fg="#444", font=("", 9), wraplength=1220,
                 text="① 上(英語)と下(日本語)で『同じ場面』を探して登録 → ② CM・暗転・カットがあれば、波形をドラッグして範囲を選び、"
                      "ボタンで指定。色つきの帯(A・B・C…)が自動でできます(同じ色=対応する区間 / 灰色の斜線=使わない部分 / "
                      "帯の下の細い色=自動合わせの合い具合で、緑=高い・黄=不確か・赤=低い)。"
                 ).pack(fill="x", padx=6, pady=(2, 0))
        hr = ttk.Frame(self.manual)
        hr.pack(fill="x", padx=6, pady=(2, 0))
        self.keys_lbl = tk.Label(self.manual, fg="#777", font=("", 8), justify="left", anchor="w", text="ドラッグ: 範囲を選ぶ / 緑の線・範囲の端をドラッグ: その線を動かす(Shift+ドラッグ: 上下一緒に) / 一覧で選んで←→(または Alt+←→): 線を1コマ動かす(Shift: 0.1秒) / P: 出来上がりの音を、英語カーソルの前後2秒だけ試聴 / 右クリック: メニュー / クリック: カーソルを置く / ホイール・↑↓キー: 拡大縮小 / "
                 "Shift+ホイール・右ドラッグ・下のバー: 横にずらす / ←→: 1コマ移動 / Space: 再生 / Esc: 選択を解除\nCtrl+Z: 元に戻す / Ctrl+Y: やり直し / Ctrl+S: 設定を保存 / Ctrl+O: 設定を開く / Ctrl+A: 一覧を全選択 / Delete: 選択を削除 / Ctrl++ Ctrl+- Ctrl+0: 拡大・縮小・全体表示")
        def _toggle_keys(btn):
            if self.keys_lbl.winfo_ismapped():
                self.keys_lbl.pack_forget()
                btn.config(text="操作のしかた ▼")
            else:
                self.keys_lbl.pack(fill="x", padx=6, after=hr)
                btn.config(text="操作のしかた ▲")
        kb = ttk.Button(hr, text="操作のしかた ▼")
        kb.config(command=lambda: _toggle_keys(kb))
        kb.pack(side="left")
        ttk.Button(hr, text="全体 (Home)", width=11, command=self.fit_all).pack(side="right")
        ttk.Button(hr, text="縮小 ↓", width=7, command=lambda: self.zoom_key(1 / 0.7)).pack(side="right", padx=2)
        ttk.Button(hr, text="拡大 ↑", width=7, command=lambda: self.zoom_key(0.7)).pack(side="right")

        self.tr = {"en": Track(self.manual, self, "en", "英語版 (基準の映像)"),
                   "jp": Track(self.manual, self, "jp", "日本語の録画")}
        for k in ("en", "jp"):
            t = self.tr[k]
            t.pack(fill="x", padx=6, pady=(2, 0))
            t.sbar = ttk.Scrollbar(self.manual, orient="horizontal", command=t.xview)   # 波形の横スクロール
            t.sbar.pack(fill="x", padx=6, pady=(0, 2))

        mid = ttk.Frame(self.manual, padding=4)
        mid.pack(fill="x")
        self.pv, self.ent, self.fr_lbl = {}, {}, {}
        for k, name in (("en", "英語版 (カーソル位置の画面)"), ("jp", "日本語の録画 (カーソル位置の画面)")):
            fr = ttk.LabelFrame(mid, text=name)
            fr.grid(row=0, column=0 if k == "en" else 2, padx=4, sticky="n")
            lab = tk.Label(fr, width=20, height=3, bg="black", fg="#888", text="(プレビュー)")
            lab.pack(padx=4, pady=4)
            self.pv[k] = lab
            row = ttk.Frame(fr)
            row.pack(fill="x", padx=4, pady=(0, 4))
            var = tk.StringVar(value=tc(0))
            e = ttk.Entry(row, textvariable=var, width=14)
            e.pack(side="left")
            e.bind("<Return>", lambda ev, k=k: self.entry_apply(k))
            e.bind("<KP_Enter>", lambda ev, k=k: self.entry_apply(k))
            e.bind("<FocusIn>", lambda ev, k=k: self.set_active(k))
            # Enter を押さずに離れたら、打ちかけの数字は捨てて、いまのカーソルの時刻に戻す(表示と実際が食い違わないように)
            e.bind("<FocusOut>", lambda ev, k=k: self.ent[k].set(tc(self.tr[k].cursor)))
            self.ent[k] = var
            fl = ttk.Label(row, text="f 0")
            fl.pack(side="left", padx=6)
            tk.Label(row, text="Enterで移動", fg="#888", font=("", 8)).pack(side="left")
            self.fr_lbl[k] = fl
            ttk.Button(row, text="▶ 再生", width=7, command=lambda k=k: self.play(k)).pack(side="right")

        ctr = ttk.Frame(mid)
        ctr.grid(row=0, column=1, padx=8, sticky="n")
        g1 = ttk.LabelFrame(ctr, text=" ① 同じ場面を登録する ")
        g1.pack(fill="x", pady=(0, 6))
        r1 = ttk.Frame(g1)
        r1.pack(fill="x", padx=8, pady=(6, 2))
        ttk.Button(r1, text="A 音で探して合わせる", width=20, command=self.auto_snap).pack(side="left")
        ttk.Button(r1, text="S この2つは『同じ場面』", width=22, command=self.add_point).pack(side="left", padx=6, ipady=3)
        ttk.Button(r1, text="P 前後2秒を試聴", width=16, command=self.play_join).pack(side="left")
        self.refine_v = tk.BooleanVar(value=True)
        ttk.Checkbutton(g1, text="登録するとき・線をドラッグしたとき、音で微調整する",
                        variable=self.refine_v).pack(anchor="w", padx=8, pady=(0, 4))
        g2 = ttk.LabelFrame(ctr, text=" ② 特別な部分 (先に波形をドラッグして範囲を選ぶ) ")
        g2.pack(fill="x")
        rw = ttk.Frame(g2)
        rw.pack(fill="x", padx=8, pady=(6, 2))
        for text, cmd in (("CM", self.add_cm), ("暗転・長さ違い", self.add_dim), ("カット", self.add_cut)):
            ttk.Button(rw, text=text, width=14, command=cmd).pack(side="left", padx=(0, 6))
        tk.Label(g2, text="CM=下の範囲は使わない / 暗転・長さ違い=同じ場面だが長さが違う / カット=上の範囲は日本語版でカット済み",
                 fg="#555", font=("", 8), anchor="w", justify="left", wraplength=560).pack(fill="x", padx=8)
        r3 = ttk.Frame(g2)
        r3.pack(fill="x", padx=8, pady=(2, 4))
        self.sel_lbl = tk.Label(r3, text="選択中の範囲: なし", fg="#2f6fd0", anchor="w", font=("", 9))
        self.sel_lbl.pack(side="left")
        ttk.Button(r3, text="選択を解除", command=self.clear_ranges).pack(side="right")
        wf = ttk.Frame(r1)
        wf.pack(side="left", padx=8)
        ttk.Label(wf, text="照合 秒/±秒").pack(side="left")
        self.win_v, self.srch_v = tk.StringVar(value="8"), tk.StringVar(value="60")
        ttk.Entry(wf, textvariable=self.win_v, width=4).pack(side="left", padx=(6, 2))
        ttk.Entry(wf, textvariable=self.srch_v, width=4).pack(side="left")

        # 指定の一覧
        lf = ttk.LabelFrame(self.manual, text=" 指定の一覧 (行をクリックすると、その場所に移動します) ")
        lf.pack(side="top", fill="both", expand=True, padx=6, pady=(4, 0))
        self.warn_lbl = tk.Label(lf, text="", anchor="w", justify="left", wraplength=1100, fg="#8a5a00")
        self.warn_lbl.pack(side="bottom", fill="x", padx=8, pady=(0, 4))  # 先に確保して、窓が低くても隠れないようにする
        lf.bind("<Configure>", lambda e: self.warn_lbl.config(wraplength=max(300, e.width - 40)))
        mid2 = ttk.Frame(lf)
        mid2.pack(fill="both", expand=True, padx=4, pady=4)
        cols = ("kind", "en", "jp", "note")
        self.itree = ttk.Treeview(mid2, columns=cols, show="headings", height=5, selectmode="extended")
        for c, h, w in zip(cols, ("種類", "英語版", "日本語の録画", "内容"), (110, 190, 190, 560)):
            self.itree.heading(c, text=h)
            self.itree.column(c, width=w, anchor="w")
        for kind, bg in (("pt", "#e6f6ec"), ("cm", "#e6e8ec"), ("dim", "#efe8ff"), ("cut", "#ffecd2")):
            self.itree.tag_configure(kind, background=bg)
        self.itree.pack(side="left", fill="both", expand=True)
        vscroll(self.itree)
        RangeSelect(self.itree)
        self.itree.bind("<<TreeviewSelect>>", self.on_item_select)
        self.itree.bind("<Double-1>", lambda e: self.edit_item())
        for seq in ("<ButtonRelease-1>", "<KeyRelease-Up>", "<KeyRelease-Down>"):
            self.itree.bind(seq, lambda e: self.after(1, self.nudge_hint), add="+")
        self.itree.bind("<Delete>", lambda e: self.del_item())
        bt = ttk.Frame(mid2)
        bt.pack(side="left", padx=6, anchor="n")
        ttk.Button(bt, text="編集", width=8, command=self.edit_item).pack(pady=2)
        ttk.Button(bt, text="削除", width=8, command=self.del_item).pack(pady=2)
        ttk.Button(bt, text="全部削除", width=8, command=self.clear_items).pack(pady=2)

        self.log = tk.Text(self.manual, height=1, bg="#111", fg="#cfc", font=("Consolas", 9))
        self.log.pack(side="bottom", fill="x", padx=6, pady=(0, 2))
        bot = ttk.Frame(self.manual, padding=4)
        bot.pack(side="bottom", fill="x")
        ttk.Label(bot, text="保存先").pack(side="left")
        ttk.Entry(bot, textvariable=self.out_path).pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(bot, text="変更", command=self.pick_out).pack(side="left")
        self.render_btn = ttk.Button(bot, text="合成スタート", command=self.render)
        self.render_btn.pack(side="left", padx=(6, 0))
        self.render_stop2 = ttk.Button(bot, text="中止", width=6, command=self._cancel_render, state="disabled")
        self.render_stop2.pack(side="left", padx=6)
        lf.pack_forget()  # 一覧を最後に詰め直す = 窓が低いときは一覧のほうが縮み、保存先・合成ボタンは隠れない
        lf.pack(side="top", fill="both", expand=True, padx=6, pady=(4, 0))
        self._build_easy()
        self._build_clip()
        self._build_find()
        attach_tips(self, extra=[
            (self.clip_tree, "切り出したい日本語のファイルの一覧です。ここにファイルをドロップして追加できます。"),
            (self.clip_en_ent, "元になる、長い(まとまった)英語版の映像ファイルです。"),
            (self.clip_codec_cb, "「自動」は、使えれば HEVC(NVIDIA → x265)、使えなければ H.264 で書き出します。"
                                 "古い機器やプレーヤーで再生したいときは H.264 を選びます。"),
            (self.en_ent, "英語版(きれいな映像)のファイルの場所です。"),
            (self.jp_ent, "日本語吹き替えの音声が入った録画ファイルの場所です。"),
            (self.itree, "登録した指定の一覧です。行をクリックすると、その場所に移動します。"),
            (self.etree, "自動で見つけた区間の一覧です。「要確認」の行は特に確かめてください。"),
        ] + [(w, t) for k, t in (("en", "きれいな英語版の映像ファイルをここにドロップ、またはクリックして選びます。"),
                                  ("jp", "日本語吹き替えが入った録画ファイルをここにドロップ、またはクリックして選びます。"))
             for w in (self.zone[k]["frame"], self.zone[k]["title"], self.zone[k]["name"])])

    # ---------- ヘッダー(更新) / かんたんタブ ----------
    def _build_header(self):
        self.status = ttk.Label(self, text="", anchor="w", foreground="#555")
        self.status.pack(side="bottom", fill="x", padx=6, pady=(0, 4))
        h = ttk.Frame(self)
        h.place(relx=1.0, x=-6, y=2, anchor="ne")  # タブと同じ行の右端に重ねる (縦の余白を作らない)
        self._hdr = h
        ttk.Label(h, text=ver_label(), foreground="#c0392b" if BETA_REVIEW else "#888").pack(side="right", padx=(8, 0))
        self.auto_upd = tk.BooleanVar(value=self._setting("auto_update", True))
        mb = ttk.Menubutton(h, text="更新・設定 ▾")
        m = tk.Menu(mb, tearoff=0)
        m.add_command(label="更新を確認", command=lambda: self.check_update(True))
        m.add_command(label="更新前の版に戻す", command=self.rollback)
        m.add_command(label="正式版に切り替える…" if BETA_REVIEW else "ベータ版に切り替える…", command=self.switch_channel)
        m.add_separator()
        m.add_checkbutton(label="起動時に更新を確認", variable=self.auto_upd, command=self._save_auto)
        m.add_separator()
        m.add_command(label="記録と比べる (回帰チェック)", command=self._regress_window)
        m.add_command(label="合わない所を記録…", command=self._record_failure)
        m.add_command(label="記録のフォルダを開く", command=self._open_records)
        m.add_separator()
        m.add_command(label="診断情報を保存… (不具合の報告用)", command=self._save_diagnostic)
        m.add_command(label="不具合・要望を報告…", command=self.report_bug)
        mb["menu"] = m
        mb.pack(side="right", padx=2)
        self.upd_menu = mb
        Tooltip(mb, "新しい版の確認、更新前の版に戻す、正式版とベータ版の切り替え、起動時の自動確認のオン/オフ、不具合の報告を選べます。")

    def _build_easy(self):
        f = self.easy
        pad = {"padx": 12, "pady": 5}
        tk.Label(f, justify="left", anchor="w", fg="#333", wraplength=1050, font=("", 10),
                 text="日本語吹き替えの音声を、きれいな英語版の映像に合わせて1本の動画にします。\n"
                      "手順:  ① ファイルを選ぶ  →  ② 自動で合わせる  →  ③ 結果を確認  →  ④ 合成する\n"
                      "(英語版が長い1本で、日本語がCMや番組の一部など短いときは「切り出し」タブ、日本語の録画が大量にあって探したいときは「録画から探す」タブ、\n うまく合わないときは「手動調整」タブを使います)"
                 ).pack(fill="x", **pad)

        # ① ファイルを選ぶ
        c1 = ttk.LabelFrame(f, text=" ① ファイルを選ぶ (ドラッグ&ドロップ、またはクリック) ")
        c1.pack(fill="x", **pad)
        row = ttk.Frame(c1)
        row.pack(fill="x", padx=8, pady=8)
        row.columnconfigure((0, 1), weight=1, uniform="z")
        self.zone = {}
        for col, (k, title, sub) in enumerate((("en", "英語版の映像", "きれいな映像のファイル"),
                                                ("jp", "日本語の録画", "吹き替えの音声が入っているファイル (TV録画など)"))):
            z = tk.Frame(row, bg="#f4f7fb", highlightthickness=2, highlightbackground="#9db4d3", height=92, cursor="hand2")
            z.grid(row=0, column=col, sticky="ew", padx=6)
            z.grid_propagate(False)
            t = tk.Label(z, text=title, bg="#f4f7fb", font=("", 12, "bold"))
            t.pack(pady=(10, 0))
            n = tk.Label(z, text=sub + "\nここにドロップ / クリックして選択", bg="#f4f7fb", fg="#667", font=("", 9))
            n.pack()
            for w in (z, t, n):
                w.bind("<Button-1>", lambda e, k=k: self._pick(k))
            self.zone[k] = {"frame": z, "title": t, "name": n, "sub": sub}
        o = ttk.Frame(c1)
        o.pack(fill="x", padx=14, pady=(0, 8))
        ast = ttk.Frame(o)
        def _tg():
            if ast.winfo_manager():       # winfo_ismapped は、画面に出るまで False のまま(開いた直後の判定に使えない)
                ast.pack_forget(); tgb.config(text="詳細設定 ▶")
            else:
                ast.pack(side="left", padx=8); tgb.config(text="詳細設定 ▼")
        tgb = ttk.Button(o, text="詳細設定 ▶", command=_tg)
        tgb.pack(side="left")
        Tooltip(tgb, "ふだんは触らなくて大丈夫です。日本語の録画に音声が複数あるときの番号、二か国語音声の左右の選択などを開きます。")
        ttk.Label(ast, text="日本語の録画に音声が複数あるときだけ、使う音声の番号を変えます (通常は 0):").pack(side="left")
        ttk.Spinbox(ast, from_=0, to=9, width=3, textvariable=self.jp_ast).pack(side="left", padx=6)
        self.easy_video = tk.BooleanVar(value=False)
        cbv = ttk.Checkbutton(ast, text="映像でも合わせる(時間はかかるが、より確実)", variable=self.easy_video)
        cbv.pack(side="left", padx=(16, 0))
        Tooltip(cbv, "音で合わせたあと、画面の似かたでも合わせて、場所ごとに確かなほうを採ります。\n"
                     "音が違いすぎてうまく合わない動画や、しっかり確かめたいときに入れてください。時間は長めにかかります。\n"
                     "入れたあと、もう一度「自動で合わせる」を押してください。")
        self.speed_mode = tk.StringVar(value=SPEED_AUTO)
        self._speed_resolved = ""      # 「自動で判定する」のとき、自動合わせで決まった速さ
        self._speed_cache = {}
        import atexit
        atexit.register(lambda: [Path(v.path).unlink(missing_ok=True) for v in self._speed_cache.values()])   # 作業用の動画を消す
        ast2 = ttk.Frame(c1)
        ttk.Label(ast2, text="速さの違う版どうしを合わせるとき:").pack(side="left")
        cbs = ttk.Combobox(ast2, textvariable=self.speed_mode, values=[SPEED_AUTO] + [v[0] for v in SPEED_MODES.values()], state="readonly", width=34)
        cbs.pack(side="left", padx=6)
        Tooltip(cbs, "欧州向けの版(PAL版)は、約4%速く再生されるように作られていることがあります(長さが約4%短い)。\n"
                     "「自動で判定する」のままなら、自動で合わせるときに音から調べます(はっきりしないときは、同じ速さとして合わせます)。\n"
                     "うまく判定されないときは、どちらが速い版かをここで選んでから、もう一度「自動で合わせる」を押してください。\n"
                     "出来上がりの長さは英語版の映像のままで、日本語の音声の速さを合わせます。\n"
                     "・英語版が PAL版: 日本語の音声を約4%速くします(音の高さはそのまま)\n"
                     "・日本語の録画が PAL版: 日本語の音声を約4%遅くします(速さと一緒に高さも下がり、元の高さに戻ります)\n"
                     "ふつうの版どうしなのに速さが違うと判定されてしまうときは、「同じ速さ」を選んでください。")
        ast3 = ttk.Frame(c1)
        ttk.Label(ast3, text="日本語の録画の左右の音:").pack(side="left")
        cbc = ttk.Combobox(ast3, textvariable=self.jp_ch, values=list(JP_CH.values()), state="readonly", width=40)
        cbc.pack(side="left", padx=6)
        cbc.bind("<<ComboboxSelected>>", self._ch_changed)
        Tooltip(cbc, "二か国語音声の録画(左=日本語・右=英語 など、左右で別の声が入っているもの)のとき、日本語のほうだけを使います。\n"
                     "選んだほうの音で合わせて、出来上がりは左右とも同じ音になります。ふつうのステレオ・5.1ch の録画では「そのまま」にしてください。\n"
                     "「かんたん」と「手動調整」で使います(「切り出し」「録画から探す」には効きません)。")
        _tg0 = _tg

        def _tg():      # 詳細設定の開け閉めで、この行も一緒に出し入れする
            _tg0()
            if ast.winfo_manager():       # winfo_ismapped は、画面に出るまで False のまま(開いた直後の判定に使えない)
                ast2.pack(fill="x", padx=14, pady=(0, 8), after=o)
                ast3.pack(fill="x", padx=14, pady=(0, 8), after=ast2)
            else:
                ast2.pack_forget()
                ast3.pack_forget()
        tgb.config(command=_tg)
        self.en_var.trace_add("write", lambda *a: self._zone_update())
        self.jp_var.trace_add("write", lambda *a: self._zone_update())

        # ② 自動で合わせる
        c2 = ttk.LabelFrame(f, text=" ② 自動で合わせる ")
        c2.pack(fill="x", **pad)
        r2 = ttk.Frame(c2)
        r2.pack(fill="x", padx=8, pady=(8, 2))
        self.auto_btn = ttk.Button(r2, text="自動で合わせる", command=self.run_auto, state="disabled")
        self.auto_btn.pack(side="left", ipadx=14, ipady=4)
        self.auto_stop = ttk.Button(r2, text="中止", width=6, command=self._cancel_auto, state="disabled")
        self.auto_stop.pack(side="left", padx=(8, 0), ipady=4)
        self.pbar = ttk.Progressbar(r2, mode="determinate", maximum=100)
        self.pbar.pack(side="left", fill="x", expand=True, padx=12)
        self.auto_msg = tk.Label(c2, text="ファイルを2つ選んだら、「自動で合わせる」を押してください。", justify="left", anchor="w",
                                 wraplength=1050, fg="#333")
        self.auto_msg.pack(fill="x", padx=12, pady=(2, 8))

        # ③ 結果を確認
        c3 = ttk.LabelFrame(f, text=" ③ 結果を確認 ")
        c3.pack(fill="both", expand=True, **pad)
        r3 = ttk.Frame(c3)
        r3.pack(fill="both", expand=True, padx=8, pady=6)
        cols = ("n", "en", "jp", "cf", "st")
        self.etree = ttk.Treeview(r3, columns=cols, show="headings", height=5, selectmode="browse")
        for c, h, w in zip(cols, ("区間", "英語版の時間", "日本語録画の時間", "合い具合", "状態"), (50, 200, 200, 90, 300)):
            self.etree.heading(c, text=h)
            self.etree.column(c, width=w, anchor="w")
        self.etree.tag_configure("warn", background="#ffe9c7")
        self.etree.pack(side="left", fill="both", expand=True)
        vscroll(self.etree)
        self.etree.bind("<<TreeviewSelect>>", self.on_easy_select)
        bt = ttk.Frame(r3)
        bt.pack(side="left", padx=8, anchor="n")
        ttk.Button(bt, text="▶ 英語版を聞く", width=16, command=lambda: self._listen("en")).pack(pady=2)
        ttk.Button(bt, text="▶ 日本語を聞く", width=16, command=lambda: self._listen("jp")).pack(pady=2)
        ttk.Button(bt, text="手動で直す →", width=16, command=lambda: self.nb.select(self.manual)).pack(pady=(10, 2))
        b_ = ttk.Button(bt, text="合わない所を記録…", width=16, command=self._record_failure)
        b_.pack(pady=2)
        Tooltip(b_, "合っていない所を、時刻つきで記録します(このパソコンの中だけ)。\n"
                    "新しい版に更新したあと、「更新・設定」→「記録と比べる」で、直ったかどうかを確かめられます。")
        tk.Label(c3, anchor="w", justify="left", fg="#667", text="行を選ぶと、その区間の先頭を聞き比べられます。「要確認」の行は特に聞いて確かめてください。\n"
                 "「合い具合」は、自動合わせの手ごたえです(高い / 不確か / 低い。かっこの数字は音の一致度で、10以上が目安)。「高い」でも、似た場面に合っていることはあります。"
                 ).pack(fill="x", padx=12, pady=(0, 6))

        # ④ 合成
        c4 = ttk.LabelFrame(f, text=" ④ 合成する ")
        c4.pack(fill="x", **pad)
        r4 = ttk.Frame(c4)
        r4.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(r4, text="保存先:").pack(side="left")
        ttk.Entry(r4, textvariable=self.out_path).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(r4, text="変更", command=self.pick_out).pack(side="left")
        self.easy_render = ttk.Button(r4, text="合成スタート", command=self.render, state="disabled")
        self.easy_render.pack(side="left", padx=(10, 0), ipadx=14, ipady=4)
        self.render_stop = ttk.Button(r4, text="中止", width=6, command=self._cancel_render, state="disabled")
        self.render_stop.pack(side="left", padx=(8, 10), ipady=4)
        r5 = ttk.Frame(c4)
        r5.pack(fill="x", padx=8, pady=(0, 8))
        self.rbar = ttk.Progressbar(r5, mode="determinate", length=160)
        self.rbar.pack(side="left")
        self.easy_done = tk.Label(r5, text="", anchor="w", fg="#2a7")
        self.easy_done.pack(side="left", padx=10)
        self.open_btn = ttk.Button(r5, text="フォルダを開く", command=self.open_folder)
        self.beta_btn = ttk.Button(r5, text="自動チェックの結果", command=self._beta_show)   # 合成のあとに出す
        self.rec_btn = ttk.Button(r5, text="成功として記録", command=self._record_success)
        Tooltip(self.rec_btn, "見て・聞いて問題なかったら押します。この素材・この合わせ方・この結果を記録しておき、\n"
                              "あとで新しい版が同じ結果を出すか比べられるようにします(更新・設定 →「記録と比べる」)。")

    # ---------- 切り出し (一致部分だけ) ----------
    def _build_clip(self):
        f = self.clipt
        self.clip_en = self.en_var  # 英語版の映像は、どのタブでも共通
        self.clip_out = tk.StringVar()
        self.clip_crf = tk.IntVar(value=18)
        self.clip_codec = tk.StringVar(value="自動 (HEVC優先)")
        self.clip_files = []
        self.en_var.trace_add("write", lambda *a: (not self.clip_out.get().strip() and self.en_var.get().strip()
                                                    and self.clip_out.set(str(Path(self.en_var.get().strip()).parent))))
        self.nb.bind("<<NotebookTabChanged>>", self._tab_changed)
        pad = {"padx": 12, "pady": 5}
        tk.Label(f, justify="left", anchor="w", fg="#333", wraplength=1050, font=("", 10),
                 text="英語版が長い1本で、日本語の音声が短いファイル(CMや番組の一部など)のときに使います。\n"
                      "日本語のファイルを1本ずつ自動で合わせ、一致した部分だけを英語版から切り出して、日本語の音声をつけて書き出します。\n"
                      "この切り出しだけは映像を再エンコードします(フレーム単位で切れます)。"
                      "「かんたん」タブの、映像をそのままコピーする合成は今までどおりです。").pack(fill="x", **pad)
        c1 = ttk.LabelFrame(f, text=" ① 英語版の映像 (元になる、長いもの) ")
        c1.pack(fill="x", **pad)
        r1 = ttk.Frame(c1)
        r1.pack(fill="x", padx=8, pady=8)
        self.clip_en_ent = ttk.Entry(r1, textvariable=self.clip_en)
        self.clip_en_ent.pack(side="left", fill="x", expand=True)
        ttk.Button(r1, text="参照", command=self._clip_pick_en).pack(side="left", padx=6)
        c2 = ttk.LabelFrame(f, text=" ② 日本語のファイル (短いもの。複数OK。ここにドロップ、または追加) ")
        r2 = ttk.Frame(c2)
        r2.pack(fill="both", expand=True, padx=8, pady=6)
        self.clip_tree = ttk.Treeview(r2, columns=("f", "st"), show="headings", height=6, selectmode="extended")
        for c, h, w in (("f", "ファイル", 520), ("st", "状態", 520)):
            self.clip_tree.heading(c, text=h)
            self.clip_tree.column(c, width=w, anchor="w")
        self.clip_tree.tag_configure("ok", background="#e6f6ec")
        self.clip_tree.tag_configure("warn", background="#ffe9c7")
        self.clip_tree.tag_configure("ng", background="#ffe0e0")
        self.clip_tree.pack(side="left", fill="both", expand=True)
        vscroll(self.clip_tree)
        enable_multiselect(self.clip_tree)
        bt = ttk.Frame(r2)
        bt.pack(side="left", padx=8, anchor="n")
        ttk.Button(bt, text="追加...", width=10, command=self._clip_add).pack(pady=2)
        ttk.Button(bt, text="外す", width=10, command=self._clip_remove).pack(pady=2)
        ttk.Button(bt, text="全部外す", width=10, command=self._clip_clear).pack(pady=2)
        c3 = ttk.LabelFrame(f, text=" ③ 書き出し ")
        r3 = ttk.Frame(c3)
        r3.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(r3, text="保存先フォルダ:").pack(side="left")
        ttk.Entry(r3, textvariable=self.clip_out).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(r3, text="変更", command=self._clip_pick_out).pack(side="left")
        r4 = ttk.Frame(c3)
        r4.pack(fill="x", padx=8, pady=(2, 8))
        ttk.Label(r4, text="画質 (数字が小さいほど高画質・大きいファイル。通常は 18):").pack(side="left")
        ttk.Spinbox(r4, from_=12, to=28, width=4, textvariable=self.clip_crf).pack(side="left", padx=6)
        ttk.Label(r4, text="映像の形式:").pack(side="left", padx=(18, 4))
        self.clip_codec_cb = ttk.Combobox(r4, textvariable=self.clip_codec, state="readonly", width=20,
                                          values=("自動 (HEVC優先)", "H.264 (どの機器でも再生しやすい)"))
        self.clip_codec_cb.pack(side="left")
        ttk.Label(r4, text="ファイル名は「日本語ファイル名_jpdub.mkv」になります。", foreground="#667").pack(side="left", padx=12)
        r5 = ttk.Frame(f)
        self.clip_btn = ttk.Button(r5, text="切り出しスタート", command=self.run_clip)
        self.clip_btn.pack(side="left", ipadx=14, ipady=4)
        self.clip_stop = ttk.Button(r5, text="中止", command=self._cancel_clip, state="disabled")
        self.clip_stop.pack(side="left", padx=(8, 0), ipady=4)
        self.clip_bar = ttk.Progressbar(r5, mode="determinate", maximum=100)
        self.clip_bar.pack(side="left", fill="x", expand=True, padx=12)
        self.clip_msg = tk.Label(f, text="", anchor="w", justify="left", fg="#333", wraplength=1050)
        self.clip_open = ttk.Button(r5, text="フォルダを開く", command=lambda: self._open_dir(self.clip_out.get()))
        # 下の部品を先に確保してから、一覧を残りの場所に広げる(窓が低くても、スタートボタンが隠れない)
        self.clip_msg.pack(side="bottom", fill="x", padx=12, pady=(0, 6))
        r5.pack(side="bottom", fill="x", **pad)
        c3.pack(side="bottom", fill="x", **pad)
        c2.pack(side="top", fill="both", expand=True, **pad)

    # ---------- 録画から探す ----------
    VIDEO_EXT = (".ts", ".m2ts", ".mts", ".mp4", ".mkv", ".mov", ".avi", ".wmv", ".mpg", ".mpeg", ".m4v", ".flv", ".webm")

    def _build_find(self):
        f = self.findt
        self.find_out = tk.StringVar()
        self.find_crf = tk.IntVar(value=18)
        self.find_codec = tk.StringVar(value="自動 (HEVC優先)")
        self.find_vscan = tk.BooleanVar(value=True)
        self.find_group = tk.BooleanVar(value=True)
        self.find_files = []
        self.find_en_extra = []   # 2本目以降の英語版(1本目は、ほかのタブと共通の en_var)
        self.cm_map = {}          # 英語版のファイル → {"mt": 更新時刻, "cms": 切り分けたCMの一覧}
        self._cm_load()           # 前回までに切り分けた一覧(アプリを閉じても残す)
        self._cm_view = ""        # CMの一覧に出している英語版
        self.en_var.trace_add("write", lambda *a: self._find_en_changed())
        self._find_stop_ev = threading.Event()
        self.en_var.trace_add("write", lambda *a: (not self.find_out.get().strip() and self.en_var.get().strip()
                                                    and self.find_out.set(str(Path(self.en_var.get().strip()).parent))))
        pad = {"padx": 12, "pady": 5}
        tk.Label(f, justify="left", anchor="w", fg="#333", wraplength=1050, font=("", 10),
                 text="英語版のCM(1本につながったものでもOK)と同じ音を、日本語のテレビ録画の中から探して、日本語音声つきで書き出します。\n"
                      "同じCMが何回流れていても全部書き出します。ファイル名は「CM01_30秒_英語版名(録画名).mkv」の形です(秒数は5秒きざみ)。\n"
                      "書き出しは映像を再エンコードします(CMの切れ目をフレーム単位で合わせるため)。").pack(fill="x", **pad)
        c1 = ttk.LabelFrame(f, text=" ① 英語版の映像 (複数まとめて探せます) → CMを切り分ける ")
        c1.pack(fill="x", **pad)
        self.find_en_frame = c1   # ここへのドロップは、英語版として受ける
        r1 = ttk.Frame(c1)
        r1.pack(fill="x", padx=8, pady=(8, 4))
        self.en2_tree = ttk.Treeview(r1, columns=("f",), show="headings", height=3, selectmode="extended")
        self.en2_tree.heading("f", text="英語版の映像 (複数OK。ここにドロップ、または追加)")
        self.en2_tree.column("f", anchor="w")
        self.en2_tree.pack(side="left", fill="x", expand=True)
        vscroll(self.en2_tree)
        self.en2_tree.bind("<<TreeviewSelect>>", lambda e: self._en2_select())
        enable_multiselect(self.en2_tree, lambda: self._en2_remove())
        bx = ttk.Frame(r1)
        bx.pack(side="left", padx=8, anchor="n")
        ttk.Button(bx, text="追加...", width=14, command=self._en2_add).pack(pady=1)
        ttk.Button(bx, text="外す", width=14, command=self._en2_remove).pack(pady=1)
        self.find_split_btn = ttk.Button(bx, text="CMを切り分ける", width=14, command=self.run_split)
        self.find_split_btn.pack(pady=1)
        r1b = ttk.Frame(c1)
        r1b.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        self.cm_tree = ttk.Treeview(r1b, columns=("on", "n", "t", "len", "sec"), show="headings", height=6, selectmode="extended")
        self.cm_tree.tag_configure("off", foreground="#aaa")
        self.cm_tree.bind("<Button-1>", self._cm_click)
        for k_ in ("<space>", "<Return>", "<KP_Enter>"):   # スペース / Enter で、選んでいるCMのチェックを切り替え
            self.cm_tree.bind(k_, lambda e: (self._cm_toggle(), "break")[1])
        for c, h, w in (("on", "探す", 50), ("n", "CM", 70), ("t", "英語版の時間", 190), ("len", "長さ", 90), ("sec", "名前に付く秒数", 120)):
            self.cm_tree.heading(c, text=h)
            self.cm_tree.column(c, width=w, anchor="center")
        self.cm_tree.pack(side="left", fill="both", expand=True)
        vscroll(self.cm_tree)
        enable_multiselect(self.cm_tree, lambda: self._cm_toggle())
        self.cm_thumb_frame = ttk.Frame(r1b)   # 選んだCMの代表的な画面(3枚)
        self.cm_thumb_lbl = []
        for _i in range(3):
            fr_ = ttk.Frame(self.cm_thumb_frame)
            fr_.pack(side="left", padx=(0, 6))
            im_ = ttk.Label(fr_, text="", anchor="center")
            im_.pack()
            tx_ = ttk.Label(fr_, text="", foreground="#667")
            tx_.pack()
            self.cm_thumb_lbl.append((im_, tx_))
        b1 = ttk.Frame(r1b)
        b1.pack(side="right", padx=8, anchor="n", before=self.cm_tree)
        self.cm_thumb_frame.pack(side="right", padx=(8, 0), anchor="n", before=self.cm_tree)
        ttk.Button(b1, text="外す/戻す", width=12, command=self._cm_toggle).pack(pady=2)
        ttk.Button(b1, text="全部戻す", width=12, command=lambda: self._cm_all(True)).pack(pady=2)
        ttk.Button(b1, text="全部外す", width=12, command=lambda: self._cm_all(False)).pack(pady=2)
        ttk.Button(b1, text="一覧を保存...", width=12, command=self._cm_export).pack(pady=2)
        ttk.Button(b1, text="一覧を読み込む...", width=12, command=self._cm_import).pack(pady=2)
        self._cm_thumb_tok = 0
        self._cm_thumb_cache = {}
        self.cm_tree.bind("<<TreeviewSelect>>", lambda e: self._cm_thumbs_show(), add="+")
        self.cm_note = ttk.Label(c1, text=self.CM_NOTE0, foreground="#667")
        self.cm_note.pack(anchor="w", padx=10, pady=(0, 6))

        c2 = ttk.LabelFrame(f, text=" ② 日本語の録画 (複数OK。ファイルやフォルダをここにドロップ、または追加) ")
        r2 = ttk.Frame(c2)
        r2.pack(fill="both", expand=True, padx=8, pady=6)
        self.find_tree = ttk.Treeview(r2, columns=("f", "st"), show="headings", height=5, selectmode="extended")
        for c, h, w in (("f", "録画ファイル", 520), ("st", "状態", 520)):
            self.find_tree.heading(c, text=h)
            self.find_tree.column(c, width=w, anchor="w")
        for tg, bg in (("ok", "#e6f6ec"), ("warn", "#ffe9c7"), ("ng", "#ffe0e0")):
            self.find_tree.tag_configure(tg, background=bg)
        self.find_tree.pack(side="left", fill="both", expand=True)
        vscroll(self.find_tree)
        enable_multiselect(self.find_tree, lambda: self._find_remove())
        bt = ttk.Frame(r2)
        bt.pack(side="left", padx=8, anchor="n")
        ttk.Button(bt, text="追加...", width=10, command=self._find_add).pack(pady=2)
        ttk.Button(bt, text="フォルダ...", width=10, command=self._find_add_dir).pack(pady=2)
        ttk.Button(bt, text="外す", width=10, command=self._find_remove).pack(pady=2)
        ttk.Button(bt, text="全部外す", width=10, command=self._find_clear).pack(pady=2)

        c3 = ttk.LabelFrame(f, text=" ③ 書き出し ")
        r3 = ttk.Frame(c3)
        r3.pack(fill="x", padx=8, pady=(8, 2))
        ttk.Label(r3, text="保存先フォルダ:").pack(side="left")
        ttk.Entry(r3, textvariable=self.find_out).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(r3, text="変更", command=lambda: (lambda d: d and self.find_out.set(d))(filedialog.askdirectory(title="保存先フォルダを選択"))).pack(side="left")
        r4 = ttk.Frame(c3)
        r4.pack(fill="x", padx=8, pady=(2, 8))
        ttk.Label(r4, text="画質 (通常は 18):").pack(side="left")
        ttk.Spinbox(r4, from_=12, to=28, width=4, textvariable=self.find_crf).pack(side="left", padx=6)
        ttk.Label(r4, text="映像の形式:").pack(side="left", padx=(18, 4))
        self.find_codec_cb = ttk.Combobox(r4, textvariable=self.find_codec, state="readonly", width=20,
                                          values=("自動 (HEVC優先)", "H.264 (どの機器でも再生しやすい)"))
        self.find_codec_cb.pack(side="left")
        vs = ttk.Checkbutton(r4, text="音が合わない短縮版も映像で探す(遅い)", variable=self.find_vscan)
        vs.pack(side="left", padx=(18, 0))
        gp = ttk.Checkbutton(r4, text="同じCMはCMごとのフォルダにまとめる", variable=self.find_group)
        gp.pack(side="left", padx=(18, 0))
        Tooltip(gp, "書き出し先の中に「30秒_英語版名_CM05」のようなフォルダを作って、同じCMが見つかった分(別の録画・短縮版・何回目か)を、その中に入れます。")
        Tooltip(vs, "日本語版の音が英語版と違っても、画面が同じなら短縮版・途中で切れた版として見つけます。録画1本あたり数分長くかかります。")
        r5 = ttk.Frame(f)
        self.find_btn = ttk.Button(r5, text="探してスタート", command=self.run_find)
        self.find_btn.pack(side="left", ipadx=14, ipady=4)
        self.find_stop = ttk.Button(r5, text="中止", command=self._find_cancel)
        self.find_stop.pack(side="left", padx=(8, 0), ipady=4)
        self.find_stop.state(["disabled"])
        self.find_bar = ttk.Progressbar(r5, mode="determinate", maximum=100)
        self.find_bar.pack(side="left", fill="x", expand=True, padx=12)
        self.find_msg = tk.Label(f, text="", anchor="w", justify="left", fg="#333", wraplength=1050)
        self.find_open = ttk.Button(r5, text="フォルダを開く", command=lambda: self._open_dir(self.find_out.get()))
        self.find_results = []
        self.find_review_btn = ttk.Button(r5, text="確認ウインドウ", command=lambda: self._open_review())
        self.find_msg.pack(side="bottom", fill="x", padx=12, pady=(0, 6))
        r5.pack(side="bottom", fill="x", **pad)
        c3.pack(side="bottom", fill="x", **pad)
        c1.pack_forget()
        c1.pack(side="top", fill="x", **pad)
        c2.pack(side="top", fill="both", expand=True, **pad)

    def _en_all(self):
        """英語版の一覧(1本目は、ほかのタブと共通の欄)。"""
        p = self.en_var.get().strip()
        return ([p] if p else []) + [x for x in self.find_en_extra if x and x != p]

    def _cms_of(self, p):
        """切り分け済みのCM一覧。英語版のファイルが変わっていたら、古い一覧は使わない。"""
        e = self.cm_map.get(p)
        try:
            if e and e["mt"] == int(Path(p).stat().st_mtime):
                return e["cms"]
        except OSError:
            pass
        return []

    CM_FILE = Path(__file__).resolve().parent / "syncdub_CMリスト.json"

    def _cm_load(self):
        try:
            d = json.loads(self.CM_FILE.read_text(encoding="utf-8"))
            for p, e in d.items():
                self.cm_map[p] = {"mt": int(e["mt"]), "cms": [(float(a), float(b)) for a, b in e["cms"]], "off": set(e.get("off", []))}
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _cm_save(self):
        try:
            write_text_safely(self.CM_FILE, json.dumps({p: {"mt": e["mt"], "cms": e["cms"], "off": sorted(e["off"])}
                                                        for p, e in self.cm_map.items()}, ensure_ascii=False))
        except OSError:
            pass

    def _cm_store(self, p, cms, off=None):
        """切り分けた一覧を覚える。off: 使わない(チェックを外した)CMの番号の集合。番号は、外しても振り直さない。"""
        try:
            self.cm_map[p] = {"mt": int(Path(p).stat().st_mtime), "cms": list(cms), "off": set(off or ())}
        except OSError:
            return
        self._cm_save()

    def _cm_off(self, p):
        self._cms_of(p)
        e = self.cm_map.get(p)
        return set(e.get("off", ())) if e and self._cms_of(p) else set()

    def _en2_fill(self):
        al = self._en_all()
        if self._cm_view not in al:
            self._cm_view = al[0] if al else ""
        self.en2_tree.delete(*self.en2_tree.get_children())
        for i, x in enumerate(al):
            self.en2_tree.insert("", "end", iid=str(i), values=(x,))
            if x == self._cm_view:
                self.en2_tree.selection_set(str(i))
        self._cm_fill()

    def _en2_select(self):
        al = self._en_all()
        sel = [int(i) for i in self.en2_tree.selection()]
        if sel and sel[0] < len(al) and al[sel[0]] != self._cm_view:
            self._cm_view = al[sel[0]]
            self._cm_fill()
            self.cm_note.config(text=f"選んだ英語版のCMの一覧です。{self.CM_NOTE0}" if not self._cms_of(self._cm_view) else
                                f"選んだ英語版のCMの一覧です({len(self._cms_of(self._cm_view))} 本)。探さないCMは ☑ を外します。", foreground="#667")

    def _en2_add(self):
        for x in filedialog.askopenfilenames(title="英語版の映像を選択 (複数選べます)", filetypes=MEDIA_TYPES):
            self._en2_put(x)
        self._en2_fill()

    def _en2_put(self, x):
        if x in self._en_all():
            return
        if not self.en_var.get().strip():
            self.en_var.set(x)
        else:
            self.find_en_extra.append(x)

    def _en2_remove(self):
        sel = {int(i) for i in self.en2_tree.selection()}
        keep = [x for i, x in enumerate(self._en_all()) if i not in sel]
        self.en_var.set(keep[0] if keep else "")
        self.find_en_extra = keep[1:]
        self._en2_fill()

    def _open_review(self):
        """ベータ版用: 書き出したものの確認ウインドウを開く。"""
        if not self.find_results:
            return
        w = getattr(self, "_review_win", None)
        try:
            if w is not None and w.winfo_exists():
                w.destroy()
        except tk.TclError:
            pass
        self._review_win = ReviewWindow(self, self.find_results, self.find_out.get())

    def _find_cancel(self):
        self._find_stop_ev.set()
        self.find_stop.state(["disabled"])
        self.find_msg.config(text="中止しています…(ffmpegを止めて、書きかけのファイルを消しています)", fg="#8a5a00")
        self._job_cancel("find")

    def _cm_fill(self):
        sel0, foc0, y0 = self.cm_tree.selection(), self.cm_tree.focus(), self.cm_tree.yview()[0]   # 作り直しても、選択・位置・スクロールを保つ
        self.cm_tree.delete(*self.cm_tree.get_children())
        off = self._cm_off(self._cm_view)
        for i, (a, b) in enumerate(self._cms_of(self._cm_view)):
            self.cm_tree.insert("", "end", iid=str(i), tags=("off",) if i in off else (),
                                values=("☐" if i in off else "☑", f"CM{i + 1:0{max(2, len(str(len(self._cms_of(self._cm_view)))))}d}", f"{self.short(a)} 〜 {self.short(b)}",
                                        f"{b - a:.1f} 秒", f"{round5(b - a)} 秒"))
        keep_ = [i for i in sel0 if self.cm_tree.exists(i)]
        if keep_:
            self.cm_tree.selection_set(keep_)
        if foc0 and self.cm_tree.exists(foc0):
            self.cm_tree.focus(foc0)
        self.cm_tree.yview_moveto(y0)

    CM_THUMB_W = 130

    def _cm_thumbs_show(self):
        """選んだCMの画面を3枚並べる: 頭から3秒後(固定)と、そのあと終わりまで均等に。"""
        sel = [int(i) for i in self.cm_tree.selection()]
        p, cms = self._cm_view, self._cms_of(self._cm_view)
        self._cm_thumb_tok += 1
        tok = self._cm_thumb_tok
        if not sel or not p or sel[0] >= len(cms):
            for im_, tx_ in self.cm_thumb_lbl:
                im_.config(image="", text="")
                im_._img = None
                tx_.config(text="")
            return
        a, b = cms[sel[0]]
        L = b - a
        t0 = min(3.0, max(0.0, L * 0.25))
        t1 = max(t0, L - 0.5)
        ts = [a + t0 + (t1 - t0) * i / 2 for i in range(3)]
        for im_, tx_ in self.cm_thumb_lbl:
            im_.config(image="", text="…")
            im_._img = None
        W = self.CM_THUMB_W

        def work():
            try:
                voff = video_start_offset(probe(p))
            except Exception:  # noqa: BLE001
                voff = 0.0
            for i, t in enumerate(ts):
                if tok != self._cm_thumb_tok:
                    return
                key = (p, round(t, 2), W)
                png = self._cm_thumb_cache.get(key)
                if png is None:
                    try:
                        r = _subprocess.run(video_read_cmd(p, max(0.0, t + voff), None, f"scale={W}:-2",
                                                           ["-f", "image2pipe", "-c:v", "png", "-"], one=True),
                                            capture_output=True, **NOWIN)
                        png = r.stdout or b""
                    except Exception:  # noqa: BLE001
                        png = b""
                    if png:
                        if len(self._cm_thumb_cache) > 300:
                            self._cm_thumb_cache.clear()
                        self._cm_thumb_cache[key] = png

                def show(i=i, t=t, png=png):
                    if tok != self._cm_thumb_tok:
                        return
                    im_, tx_ = self.cm_thumb_lbl[i]
                    try:
                        img = tk.PhotoImage(data=base64.b64encode(png)) if png else None
                    except tk.TclError:
                        img = None
                    im_._img = img
                    im_.config(image=img if img else "", text="" if img else "(画面を取れませんでした)")
                    tx_.config(text=f"{self.short(t)} (+{t - a:.1f}秒)")
                self.q.put(show)
        threading.Thread(target=work, daemon=True).start()

    def _cm_click(self, ev):
        """「使う」の列をクリックしたら、その行のチェックを切り替える。"""
        if self.cm_tree.identify_region(ev.x, ev.y) == "cell" and self.cm_tree.identify_column(ev.x) == "#1":
            row = self.cm_tree.identify_row(ev.y)
            if row:
                self._cm_toggle([int(row)])
                return "break"

    def _cm_toggle(self, idx=None):
        """選んだCMのチェックを切り替える(1つでもチェックがあれば全部外し、全部外れていれば全部入れる)。"""
        if idx is None:
            idx = [int(i) for i in self.cm_tree.selection()]
        p = self._cm_view
        if not idx or not p:
            return
        off = self._cm_off(p)
        if all(i in off for i in idx):
            off -= set(idx)
        else:
            off |= set(idx)
        self._cm_store(p, self._cms_of(p), off)
        self._cm_fill()
        self._cm_note_count()

    def _cm_all(self, on):
        p = self._cm_view
        if p and self._cms_of(p):
            self._cm_store(p, self._cms_of(p), set() if on else set(range(len(self._cms_of(p)))))
            self._cm_fill()
            self._cm_note_count()

    def _cm_note_count(self):
        n = len(self._cms_of(self._cm_view))
        if n:
            u = n - len(self._cm_off(self._cm_view))
            self.cm_note.config(text=f"{n} 本に分けました。探すのは ☑ の {u} 本です(番号は変わりません)。違う所は ☑ をクリックして外せます。", foreground="#1f6f43")

    @staticmethod
    def _parse_t(x):
        x = x.strip()
        if ":" in x:
            v = 0.0
            for q in x.split(":"):
                v = v * 60 + float(q)
            return v
        return float(x)

    def _cm_export(self):
        p, cms = self._cm_view, self._cms_of(self._cm_view)
        if not p or not cms:
            messagebox.showinfo("CMの一覧", "書き出せるCMの一覧がありません。先に「CMを切り分ける」を押してください。")
            return
        f = filedialog.asksaveasfilename(title="CMの一覧を保存", defaultextension=".txt", initialfile=f"{Path(p).stem}_CMリスト.txt",
                                         filetypes=[("テキスト", "*.txt")])
        if not f:
            return
        off = self._cm_off(p)
        lines = ["# syncdub CMリスト (タブ区切り: 番号 / 開始秒 / 終了秒 / 使う=1・使わない=0)", f"# 英語版: {Path(p).name}"]
        lines += [f"{i + 1}\t{a:.3f}\t{b:.3f}\t{0 if i in off else 1}" for i, (a, b) in enumerate(cms)]
        Path(f).write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.cm_note.config(text=f"一覧を保存しました: {f}", foreground="#1f6f43")

    def _cm_import(self):
        p = self._cm_view
        if not p:
            messagebox.showinfo("CMの一覧", "先に英語版の映像を追加して、選んでください。")
            return
        f = filedialog.askopenfilename(title="CMの一覧を読み込む", filetypes=[("テキスト", "*.txt *.tsv *.csv"), ("すべて", "*.*")])
        if not f:
            return
        cms, off = [], set()
        try:
            for ln in Path(f).read_text(encoding="utf-8-sig").splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                c = [x for x in re.split(r"[\t,]", ln)]
                a, b = self._parse_t(c[1]), self._parse_t(c[2])
                if b <= a:
                    raise ValueError(f"終わりが開始より前です: {ln}")
                if len(c) > 3 and c[3].strip() in ("0", "×", "☐"):
                    off.add(len(cms))
                cms.append((a, b))
        except Exception as ex:  # noqa: BLE001
            messagebox.showwarning("CMの一覧", f"読み込めませんでした: {ex}")
            return
        if not cms:
            messagebox.showwarning("CMの一覧", "CMが1本も読み込めませんでした。")
            return
        self._cm_store(p, cms, off)
        self._cm_fill()
        self._cm_note_count()

    CM_NOTE0 = "「CMを切り分ける」を押すと一覧が出ます(押さずにスタートしても自動で切り分けます)。探さないCMは ☑ を外します。"

    def _find_en_changed(self):
        try:
            self._en2_fill()
        except (AttributeError, tk.TclError):   # 画面を作っている途中は何もしない
            pass

    def run_split(self):
        al = self._en_all()
        en_p = self._cm_view if self._cm_view in al else (al[0] if al else "")
        if not en_p or not Path(en_p).exists():
            messagebox.showinfo("英語版の映像", "英語版の映像を追加して、切り分けたいものを選んでください。")
            return
        self._cm_view = en_p
        self.find_split_btn.state(["disabled"])
        self.cm_note.config(text="CMを探しています…", foreground="#333")

        def work():
            try:
                cms = split_commercials(en_p)
            except Exception as ex:  # noqa: BLE001
                self.q.put(lambda ex=ex: (self.cm_note.config(text=f"⚠ 調べられませんでした: {ex}", foreground="#b33"),
                                    self.find_split_btn.state(["!disabled"])))
                return

            def done():
                self._cm_store(en_p, cms)
                self._cm_view = en_p
                self._cm_fill()
                self.find_split_btn.state(["!disabled"])
                if cms:
                    self._cm_note_count()
                else:
                    self.cm_note.config(text="黒い画面で区切られた部分が見つかりませんでした。映像全体を1本として探します。", foreground="#8a5a00")
            self.q.put(done)
        threading.Thread(target=work, daemon=True).start()

    def _find_add_files(self, files):
        for p in files:
            pp = Path(p)
            cand = sorted(x for x in pp.rglob("*") if x.suffix.lower() in self.VIDEO_EXT) if pp.is_dir() else [pp]
            for x in cand:
                x = str(x)
                if x not in self.find_files and not x.lower().endswith(".json"):
                    self.find_files.append(x)
                    self.find_tree.insert("", "end", iid=str(len(self.find_files) - 1), values=(Path(x).name, "待機中"))

    def _find_add(self):
        self._find_add_files(list(filedialog.askopenfilenames(title="日本語の録画を選択 (複数選べます)", filetypes=MEDIA_TYPES)))

    def _find_add_dir(self):
        d = filedialog.askdirectory(title="録画が入っているフォルダを選択 (中のフォルダも探します)")
        if d:
            self._find_add_files([d])

    def _find_remove(self):
        sel = set(self.find_tree.selection())
        if not sel:
            return
        keep = [p for i, p in enumerate(self.find_files) if str(i) not in sel]
        self._find_clear()
        self._find_add_files(keep)

    def _find_clear(self):
        self.find_files = []
        self.find_tree.delete(*self.find_tree.get_children())

    def _find_set(self, i, text, tag=""):
        iid = str(i)
        if self.find_tree.exists(iid):
            self.find_tree.set(iid, "st", text)
            self.find_tree.item(iid, tags=(tag,) if tag else ())

    def run_find(self):
        en_all = [x for x in self._en_all() if Path(x).exists()]
        en_p, files = (en_all[0] if en_all else ""), list(self.find_files)
        if not en_p:
            messagebox.showinfo("英語版の映像", "英語版の映像を選んでください。")
            return
        if not files:
            messagebox.showinfo("日本語の録画", "日本語の録画を追加してください。")
            return
        outd = Path(self.find_out.get().strip() or Path(en_p).parent)
        self.find_out.set(str(outd))
        try:
            crf = max(0, min(51, int(self.find_crf.get())))
        except (tk.TclError, ValueError):
            crf = 18
        codec = "h264" if self.find_codec.get().startswith("H.264") else "auto"
        ast = self._ast_want()
        vscan = bool(self.find_vscan.get())
        group = bool(self.find_group.get())
        extras = en_all[1:]   # 2本目以降の英語版
        cms_by = {x: self._cms_of(x) for x in en_all}   # 「CMを切り分ける」で出した一覧
        off_by = {x: self._cm_off(x) for x in en_all}   # チェックを外した(探さない)CM
        self.find_btn.state(["disabled"])
        self._find_stop_ev.clear()
        self.find_stop.state(["!disabled"])
        self.find_open.pack_forget()
        self.find_review_btn.pack_forget()
        self.find_results = results_l = []
        self.find_msg.config(text="英語版を読み込んでいます…", fg="#333")
        self.find_bar.config(value=0)
        n = len(files)

        def safe(t):
            return re.sub(r'[\\/:*?"<>|]', "_", t)

        def work_():
            outd.mkdir(parents=True, exist_ok=True)

            def setup_en(p, cl_pre, primary, skip=()):
                cl = cl_pre
                if not cl:  # 前回の探索記録に、同じ英語版の切り分け結果が残っていれば、それを使う(切り分けの時間を省く)
                    try:
                        st0 = Path(p).stat()
                        old0 = json.loads((outd / f"syncdub_探索記録_{safe(Path(p).stem)}.json").read_text(encoding="utf-8"))
                        sg0 = old0.get("sig")
                        if sg0 and sg0[1] == st0.st_size and sg0[2] == int(st0.st_mtime) and sg0[3]:
                            cl = [(float(x[0]), float(x[1])) for x in sg0[3]]
                            skip = ()
                    except Exception:  # noqa: BLE001
                        pass
                # チェックを外したCMがあるときは、☑ のCMの区間だけ音声を読む(全部 ☑ のときは、頭から終わりまで全部読む)
                en = Media(p, 0, parts=[c_ for k_, c_ in enumerate(cl) if k_ not in skip]) if (cl and skip) else Media(p, 0)
                if not cl:  # 「CMを切り分ける」を押していなければ、ここで自動で切り分ける
                    self.q.put(lambda: self.find_msg.config(text=f"英語版のCMを切り分けています…({Path(p).name})", fg="#333"))
                    try:
                        cl = split_commercials(p)
                    except Exception:  # noqa: BLE001
                        cl = []
                    if cl:
                        def show(c=list(cl)):
                            self._cm_store(p, c)
                            self._cm_fill()
                            if p == self._cm_view:
                                self.cm_note.config(text=f"{len(c)} 本に分けました(スタート時に自動で)。", foreground="#1f6f43")
                        self.q.put(show)
                    else:
                        cl = [(0.0, en.end)]
                cms_ = [en.slice(a_, b_) for a_, b_ in cl]
                st_en = Path(p).stat()
                sig = [p, st_en.st_size, int(st_en.st_mtime), [[round(a_, 2), round(b_, 2)] for a_, b_ in cl]]
                rec_p = outd / f"syncdub_探索記録_{safe(Path(p).stem)}.json"
                rec = {"sig": sig, "algo": FIND_ALGO, "files": {}}
                try:
                    old = json.loads(rec_p.read_text(encoding="utf-8"))
                    if old.get("sig") == sig and old.get("algo") == FIND_ALGO:
                        rec = old
                except Exception:  # noqa: BLE001
                    pass
                probes = {}
                if vscan:
                    try:
                        probes = en_probes(en, cl, skip)
                    except Exception:  # noqa: BLE001
                        probes = {}
                return {"en_p": p, "en": en, "cl": cl, "cms": cms_, "rec": rec, "rec_p": rec_p, "found": [0] * len(cl),
                        "en_stem": safe(Path(p).stem), "probes": probes, "skip": set(skip) if cl_pre else set()}

            ctxs, skipped_en = [], []
            for ei_, p_ in enumerate([en_p] + extras):
                self.q.put(lambda p_=p_: self.find_msg.config(text=f"英語版を読み込んでいます…({Path(p_).name})", fg="#333"))
                try:
                    ctxs.append(setup_en(p_, cms_by.get(p_, []), ei_ == 0, off_by.get(p_, set())))
                except Exception as ex:  # noqa: BLE001
                    if ei_ == 0:
                        self.q.put(lambda ex=ex: (self.find_msg.config(text=f"⚠ 英語版を読み込めませんでした: {ex}", fg="#b33"),
                                                  self.find_btn.state(["!disabled"]), self.find_stop.state(["disabled"])))
                        return
                    skipped_en.append(Path(p_).name)
            stop = self._find_stop_ev

            def save_rec(cx):
                try:
                    write_text_safely(cx["rec_p"], json.dumps(cx["rec"], ensure_ascii=False))
                except OSError:
                    pass

            class _Stop(Exception):
                pass
            rejected = []
            res = {"ok": 0, "warn": 0, "ng": 0, "skip": 0}
            stopped = False
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, initializer=_TL.job.use)      # 先読みの ffmpeg も、「中止」で一緒に止まるように
            pre = {}
            prev = {}
            thc = {}   # 映像の下調べ(1秒1コマ)の結果。英語版が何本あっても、録画ごとに1回だけ
            M = len(ctxs)
            nn = n * M

            def needs(p):
                try:
                    sx = Path(p).stat()
                    for c_ in ctxs:
                        e = c_["rec"]["files"].get(p)
                        if not (e and e.get("key") == [sx.st_size, int(sx.st_mtime), int(vscan)]):
                            return True
                    return False
                except OSError:
                    return False
            for i, jp_p in enumerate(files):
                if stop.is_set():
                    stopped = True
                    break
                jp_loaded = {}   # 録画の読み込みは、英語版が何本あっても1回だけ
                for ei, cx in enumerate(ctxs):
                    en, cl, cms, rec, found, en_stem, probes = cx["en"], cx["cl"], cx["cms"], cx["rec"], cx["found"], cx["en_stem"], cx["probes"]
                    skip = cx["skip"]
                    cw = max(2, len(str(len(cl))))   # CM番号の桁数(100本以上なら3桁にして、並べたとき順番どおりになるように)
                    ii = i * M + ei
                    lab = f"[{en_stem}] " if M > 1 else ""
                    t_rec = time.time()

                    def el(t_rec=t_rec):
                        d = int(time.time() - t_rec)
                        return f" [{d // 60}分{d % 60:02d}秒]" if d >= 60 else f" [{d}秒]"

                    def st(text, tag="", i=i, lab=lab):
                        self.q.put(lambda: self._find_set(i, lab + text, tag))

                    def prog(fr, i=i, ii=ii, lab=lab):
                        if stop.is_set():
                            raise _Stop()
                        self.q.put(lambda: (self.find_bar.config(value=(ii + fr * 0.5) / nn * 100),
                                            self.find_msg.config(text=f"({i + 1}/{n}) {lab}{Path(jp_p).name}: 音を探しています…", fg="#333")))
                    try:
                        try:
                            fst = Path(jp_p).stat()
                            fkey = [fst.st_size, int(fst.st_mtime), int(vscan)]
                        except OSError:
                            fkey = None
                        ent = rec["files"].get(jp_p)
                        if ent and not set(ent.get("skip", ())) <= skip:   # 前回は探さなかったCMを、今回は探す → 調べ直す
                            ent = None
                        if ent and ent.get("key") == fkey and ent.get("done"):
                            ent["keep"] = [d for d in ent["keep"] if d["k"] not in skip]
                            st(f"前回調べ済み ({len(ent['keep'])} 件)", "ok" if ent["keep"] else "")
                            for d in ent["keep"]:
                                if d.get("v") is not None and d["v"] < VID_MIN:
                                    tt = int(d["t"])
                                    rejected.append(f"{lab}CM{d['k'] + 1:02d}\t{Path(jp_p).name}\t{tt // 3600}:{tt % 3600 // 60:02d}:{tt % 60:02d}\t映像{d['v']:.2f}\t音{d['z']:.1f}")
                                else:
                                    found[d["k"]] += 1
                            continue
                        if ent and ent.get("key") == fkey:
                            keep = [d for d in ent["keep"] if d["k"] not in skip]
                        else:
                            st("音を探しています…")
                            fut = pre.pop(jp_p, None)
                            jp = jp_loaded.get(jp_p) or (fut.result() if fut else LightMedia(jp_p, ast))
                            jp_loaded[jp_p] = jp
                            if probes and jp_p not in prev and jp_p not in thc:
                                prev[jp_p] = pool.submit(scan_jp_thumbs, jp_p, stop)   # 映像の下調べ(1秒1コマ)も、音を探している間に進めておく
                            if i + 1 < n and files[i + 1] not in pre and needs(files[i + 1]):
                                pre[files[i + 1]] = pool.submit(LightMedia, files[i + 1], ast)  # 次の録画を、探している間に先に読み込んでおく
                                if probes:
                                    prev[files[i + 1]] = pool.submit(scan_jp_thumbs, files[i + 1], stop)
                            dropped = []
                            hits = find_in_recording(cms, jp, prog, dropped=dropped, skip=skip)
                            jo = []
                            for k, hl in enumerate(hits):
                                L = cl[k][1] - cl[k][0]
                                for h in hl:
                                    jo.append({"k": k, "t": h["t"], "z": h["z"], "ok": h["ok"], "L": L,
                                               "zz": h.get("zz"), "np": h.get("np"), "n": h.get("n")})
                            # 同じ場所に複数のCMが当てはまったら、はっきりしているほうだけ残す
                            wk = sorted((d for d in jo if d.get("weak")), key=lambda d: -d["z"])
                            for d in wk[12:]:  # 弱い候補が多すぎるときは、強いほうから12件だけ映像で確かめる
                                jo.remove(d)
                            vcache = {}
                            for d in jo:
                                a_, b_ = cl[d["k"]]
                                try:
                                    d["vf"] = []
                                    d["v"] = video_similarity(en, a_, b_ - a_, jp, d["t"], vcache, detail=d["vf"])
                                except Exception:  # noqa: BLE001
                                    d["v"] = None
                            # 音が弱くしか合わなかった候補は、映像が合うときだけ採用する(音が似ているだけの別CMを避ける)
                            for d in list(jo):
                                if d.get("weak") and not (d["v"] is not None and d["v"] >= VID_OK):
                                    dropped.append({"k": d["k"], "t": round(d["t"], 2), "z": round(d["z"], 1), "zz": d["zz"], "np": d["np"], "n": d["n"], "v": d["v"], "weak": True})
                                    jo.remove(d)
                            # 映像が合わないもの(声やBGMだけ同じ別CM)は先に外す。音が強い偽物が、本物を押しのけないように
                            bad = [d for d in jo if d["v"] is not None and d["v"] < VID_MIN]
                            good = [d for d in jo if not (d["v"] is not None and d["v"] < VID_MIN)]

                            def over(d, e):
                                return min(d["t"] + d["L"], e["t"] + e["L"]) - max(d["t"], e["t"]) > 0.5 * min(d["L"], e["L"])
                            # 映像まで合うものを先に、次に映像が似ているもの、最後に音がはっきりしているものの順で残す
                            good.sort(key=lambda d: (not vid_good(d), -(d["v"] or 0), -d["z"]))
                            keep = []
                            for d in good:
                                clash = [e for e in keep if over(d, e)]
                                if clash:
                                    for e in clash:
                                        e["clash"] = True
                                        e.setdefault("alts", []).append({"k": d["k"], "z": round(d["z"], 1), "v": d["v"]})
                                    continue
                                keep.append(d)
                            for d in bad:  # 映像が合わず外したもの(重なる本物がなければ、記録として残す)
                                clash = [e for e in keep if over(d, e)]
                                if clash:
                                    for e in clash:
                                        e.setdefault("alts", []).append({"k": d["k"], "z": round(d["z"], 1), "v": d["v"], "rej": True})
                                else:
                                    keep.append(d)
                            # 長いCMの短縮版・途中で切れた版(部分ごとに探して、順番に並んでいるものをまとめる)
                            pcs = make_pieces(cl, skip)
                            if pcs:
                                try:
                                    phits = find_in_recording([en.slice(a_, b_) for _k, a_, b_ in pcs], jp, prog, loose=True)
                                    plog = []
                                    extra = {}
                                    fv_ = prev.pop(jp_p, None)
                                    if fv_ is not None or jp_p in thc:
                                        st("映像を調べています…")
                                        if fv_ is not None:
                                            thc[jp_p] = fv_.result()
                                        th_ = thc[jp_p]
                                        if stop.is_set():
                                            raise _Stop()
                                        if th_ is not None:
                                            vd_ = {}
                                            extra = video_scan_hits(en, jp, probes, th_, diag=vd_)
                                            vd_["best"] = sorted(vd_.get("best", []), key=lambda x: -x[1])[:8]
                                            dropped.append({"video_scan_diag": vd_})
                                            dropped.append({"video_scan": {str(k_): [[round(h_["e"], 1), round(h_["t"], 1), round(h_["l"], 1)] for h_ in v_] for k_, v_ in extra.items()}})
                                    sv_ = find_short_versions(en, jp, cl, pcs, phits, vcache, keep, dropped, plog=plog, extra=extra)
                                    dropped.append({"pieces_found": sum(len(x) for x in phits), "log": plog[:60]})
                                    for e_ in sv_:
                                        # 短縮版と重なる「映像が合わず除外」の記録は、短縮版だったという説明がつくので消す
                                        keep[:] = [x for x in keep if not (x["k"] == e_["k"] and x.get("v") is not None and x["v"] < VID_MIN
                                                                           and min(x["t"] + x["L"], e_["t"] + e_["L"]) - max(x["t"], e_["t"]) > 0)]
                                        keep.append(e_)
                                except _Stop:
                                    raise
                                except Exception as ex_:  # noqa: BLE001
                                    dropped.append({"short_error": repr(ex_)})
                            keep.sort(key=lambda d: d["t"])
                            jp = None
                            rec["files"][jp_p] = {"key": fkey, "skip": sorted(skip), "keep": keep, "dropped": sorted([x for x in dropped if "z" in x], key=lambda x: -x["z"])[:40] + [x for x in dropped if "z" not in x], "done": False}
                            save_rec(cx)
                        if not keep:
                            rec["files"][jp_p]["done"] = True
                            save_rec(cx)
                            st("見つかりませんでした" + el(), "")
                            continue
                        nth = {}
                        nw = nwarn = nsk = nrej = nfix = 0
                        ex_cache = {}

                        def existing_in(dp):   # 書き出し済みの名前(【…】は無視)。まとめ先のフォルダと、保存先の直下(以前の書き出し)の両方を見る
                            if dp not in ex_cache:
                                names = set()
                                for dd in {dp, outd}:
                                    try:
                                        names |= {re.sub(r"【[^】]*】", "", f.name) for f in dd.iterdir()}
                                    except OSError:
                                        pass
                                ex_cache[dp] = names
                            return ex_cache[dp]
                        for j, d in enumerate(keep):
                            if stop.is_set():
                                raise _Stop()
                            k = d["k"]
                            a, b = cl[k]
                            nth[k] = nth.get(k, 0) + 1
                            tail = f"_{nth[k]}回目" if sum(1 for e in keep if e["k"] == k) > 1 else ""
                            v = d.get("v")
                            why = []
                            if not vid_good(d):  # 映像まで合っていれば、音の曖昧さは気にしない
                                if not d["ok"]:
                                    why.append("一部だけ一致")
                                if d.get("clash"):
                                    why.append("別のCMとも似ている")
                            if v is not None and VID_MIN <= v and not vid_good(d):
                                why.append("映像が少し違う")
                            if v is not None and v < VID_MIN:  # 音は合っても映像が合わない=BGMや声が同じだけの別のCM。書き出さず記録だけ残す
                                tt = int(d["t"])
                                rejected.append(f"{lab}CM{k + 1:0{cw}d}\t{Path(jp_p).name}\t{tt // 3600}:{tt % 3600 // 60:02d}:{tt % 60:02d}\t映像{v:.2f}\t音{d['z']:.1f}")
                                nrej += 1
                                continue
                            base = f"CM{k + 1:0{cw}d}_{round5(d.get('out_len', b - a))}秒_{en_stem}{tail}" + ("【短縮版】" if d.get("short") else "")
                            name = base + ("【要確認】" if why else "") + (f"【映像{v:.2f}】" if v is not None else "") \
                                + f"({safe(Path(jp_p).stem)}).mkv"
                            outd_k = outd / f"CM{k + 1:0{cw}d}_{round5(b - a)}秒_{en_stem}" if group else outd
                            out = outd_k / name
                            found[k] += 1
                            if re.sub(r"【[^】]*】", "", base) + f"({safe(Path(jp_p).stem)}).mkv" in existing_in(outd_k):
                                res["skip"] += 1
                                nsk += 1
                                continue
                            outd_k.mkdir(parents=True, exist_ok=True)
                            st(f"書き出しています… ({j + 1}/{len(keep)})")
                            self.q.put(lambda ii=ii, j=j, m=len(keep): self.find_bar.config(value=(ii + 0.5 + 0.5 * j / m) / nn * 100))
                            proj = {"en_video": cx["en_p"], "jp_media": jp_p, "jp_audio_stream": ast, "output": str(out),
                                    "keep_en_audio": True, "audio_codec": "aac", "audio_bitrate": "256k",
                                    "segments": ([{"en_start": r_[0], "en_end": r_[1], "jp_start": r_[2], "fit": "stretch"} for r_ in d["runs"]]
                                                 if d.get("runs") and not d.get("fine") else
                                                 [{"en_start": r_[0], "en_end": r_[1], "jp_start": r_[2], "jp_end": (d["runs"][q_ + 1][2] if q_ + 1 < len(d["runs"]) else d["jp_span"][1]), "fit": "stretch"}
                                                  for q_, r_ in enumerate(d["runs"])] if d.get("fine") else
                                                 [{"en_start": round(a, 4), "en_end": round(b, 4), "jp_start": round(d["t"], 4), "fit": "stretch"}]),
                                    "clip": ({"start": d["runs"][0][0], "end": d["runs"][-1][1], "crf": crf, "preset": "medium", "codec": codec}
                                             if d.get("runs") else
                                             {"start": round(a, 4), "end": round(b, 4), "crf": crf, "preset": "medium", "codec": codec})}
                            tmpd = Path(tempfile.mkdtemp(prefix="syncdub_"))
                            fixed_lag = None
                            try:
                                pj = tmpd / "project.json"
                                pj.write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")
                                buf = io.StringIO()
                                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                                    main([str(pj)])
                                if not d.get("fine"):
                                    # 音の一括ずれの自動補正: 日本語・英語の音(BGM・効果音)を突き合わせて、全体が一定量ずれていたら
                                    # その分だけ日本語側の位置を動かして書き出し直す (録画側の音声の時刻が途中で飛んでいる場合など)
                                    lag_ = audio_lag(str(out))
                                    if lag_ is not None:
                                        orig_ = json.loads(pj.read_text(encoding="utf-8"))
                                        for sg_ in proj["segments"]:
                                            sg_["jp_start"] = round(sg_["jp_start"] + lag_, 4)
                                        pj.write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")
                                        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                                            main([str(pj)])
                                        lag2_ = audio_lag(str(out))
                                        if lag2_ is not None and abs(lag2_) > abs(lag_) * 0.5:  # 直らなかったので元に戻す
                                            pj.write_text(json.dumps(orig_, ensure_ascii=False), encoding="utf-8")
                                            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                                                main([str(pj)])
                                        else:
                                            nfix += 1
                                            fixed_lag = lag_
                                if d.get("fine"):
                                    # 細かく編集し直された版は、日本語音声が連続しているので、区間ごとに切らず元の音をそのまま使う
                                    # (区間ごとに切ると、つなぎ目で数ミリ秒の音の欠けやずれが出る)
                                    tmp_o = out.with_name(out.stem + ".tmp.mkv")
                                    j0_, j1_ = d["jp_span"]
                                    cmd_ = ["ffmpeg", "-y", "-v", "error", "-i", str(out), "-ss", f"{j0_ + d.get('voff', 0.0):.6f}", "-t", f"{j1_ - j0_:.6f}",
                                            "-i", jp_p, "-map", "0:v:0", "-map", f"1:a:{int(ast or 0)}", "-map", "0:a:1?", "-c:v", "copy",
                                            "-c:a:0", "aac", "-b:a:0", "256k", "-c:a:1", "copy",
                                            "-metadata:s:a:0", "language=jpn", "-metadata:s:a:0", "title=Japanese dub (synced)", "-disposition:a:0", "default",
                                            "-metadata:s:a:1", "language=eng", "-disposition:a:1", "0", str(tmp_o)]
                                    subprocess.run(cmd_, check=True, capture_output=True, **NOWIN)
                                    os.replace(tmp_o, out)
                            except BaseException:   # 中止・失敗したときは、書きかけのファイルを消す
                                for f_ in (out, out.with_name(out.stem + ".tmp.mkv")):
                                    rm_retry(f_)
                                try:
                                    outd_k.rmdir()   # 空になったCMごとのフォルダも片づける(中身があれば消えない)
                                except OSError:
                                    pass
                                raise
                            finally:
                                shutil.rmtree(tmpd, ignore_errors=True)
                            nw += 1
                            results_l.append({"cm": f"CM{k + 1:0{cw}d}", "out": str(out), "name": out.name, "jp": jp_p, "jp_name": Path(jp_p).name,
                                              "en": cx["en_p"], "t": d["t"], "v": v, "z": d["z"], "short": bool(d.get("short")), "fine": bool(d.get("fine")),
                                              "why": list(why), "lagfix": fixed_lag, "segs": json.loads(json.dumps(proj["segments"]))})
                            if why:
                                nwarn += 1
                                res["warn"] += 1
                            else:
                                res["ok"] += 1
                        rec["files"][jp_p]["done"] = True
                        save_rec(cx)
                        msg = f"✔ {nw + nsk} 件" + (f" (うち {nsk} 件は書き出し済み)" if nsk else " 書き出しました")
                        if nwarn:
                            msg += f" (うち要確認 {nwarn} 件: 一部だけ一致 / 別のCMとも似ている / 映像が少し違う)"
                        if nrej:
                            msg += f" ・映像が合わず除外 {nrej} 件"
                        if nfix:
                            msg += f" ・音のずれを自動で直したもの {nfix} 件"
                        st(msg + el(), "warn" if nwarn else "ok")
                    except (_Stop, Cancelled):
                        st("中止しました (書きかけのファイルは消しました。次回は続きから)", "warn")
                        stopped = True
                        break
                    except subprocess.CalledProcessError as ex:
                        st("× ffmpegでエラー: " + (ex.stderr or "")[-120:].replace("\n", " "), "ng")
                        res["ng"] += 1
                    except Exception as ex:  # noqa: BLE001
                        st(f"× エラー: {ex}", "ng")
                        res["ng"] += 1
                    if stopped:
                        break
                if stopped:
                    break
                thc.pop(jp_p, None)
                self.q.put(lambda i=i: self.find_bar.config(value=(i + 1) / n * 100))


            pool.shutdown(wait=False, cancel_futures=True)

            def fin():
                self.find_btn.state(["!disabled"])
                self.find_stop.state(["disabled"])
                bits = [f"書き出し {res['ok'] + res['warn']} 本"]
                if res["warn"]:
                    bits.append(f"うち要確認 {res['warn']} 本(名前に【要確認】が付いています)")
                if rejected:
                    bits.append(f"音は合っても映像が合わず除外 {len(rejected)} 件(保存先の「syncdub_除外した候補.txt」に記録)")
                    try:
                        (outd / "syncdub_除外した候補.txt").write_text(
                            "CM\t録画\t録画の時刻\t映像の似かた\t音の強さ\n" + "\n".join(rejected) + "\n", encoding="utf-8")
                    except OSError:
                        pass
                if res["ng"]:
                    bits.append(f"失敗 {res['ng']} 録画")
                if res["skip"]:
                    bits.append(f"同じ名前があって飛ばした {res['skip']} 本")
                if not stopped:
                    for c_ in ctxs:
                        miss = [f"CM{k + 1:0{max(2, len(str(len(c_['cl']))))}d}" for k, c in enumerate(c_["found"]) if c == 0 and k not in c_["skip"]]
                        if miss and len(c_["cl"]) > 1:
                            bits.append((f"[{c_['en_stem']}] " if len(ctxs) > 1 else "") + "どの録画にも見つからなかったCM: " + "、".join(miss[:20]) + ("…" if len(miss) > 20 else ""))
                if skipped_en:
                    bits.append("読み込めなかった英語版: " + "、".join(skipped_en))
                if stopped:
                    bits.insert(0, "中止しました(もう一度スタートすると、調べ済みの録画は飛ばして続きから進みます)")
                self.find_msg.config(text=("" if stopped else "✔ ") + "。".join(bits), fg="#1f6f43" if not (res["ng"] or res["warn"]) else "#8a5a00")
                if res["ok"] + res["warn"]:
                    self.find_open.pack(side="left", padx=8)
                if BETA_REVIEW and results_l:
                    self.find_review_btn.pack(side="left", padx=8)
                    if not stopped:
                        self._open_review()
                self.say("探索完了")
            self.q.put(fin)
        def work():
            try:
                work_()
            except Cancelled:   # 準備(英語版の読み込みなど)の途中で止めたとき
                def stopped_():
                    self.find_btn.state(["!disabled"])
                    self.find_stop.state(["disabled"])
                    self.find_msg.config(text="中止しました (次回は続きから)", fg="#8a5a00")
                self.q.put(stopped_)
            except Exception as ex:  # noqa: BLE001  保存先を作れない、など。画面を「探しています」のままにしない
                log_exception("録画から探す", type(ex), ex, ex.__traceback__)
                self.q.put(lambda ex=ex: (self.find_btn.state(["!disabled"]), self.find_stop.state(["disabled"]),
                                          self.find_msg.config(text=f"⚠ エラーで止まりました: {ex}", fg="#b33")))

        self._job_start("find", work)

    def _tab_changed(self, _e=None):
        """切り出しタブを開いたとき、「かんたん」タブで選んだ日本語ファイルが一覧になければ入れる(ファイル指定をタブ間で共通に)。"""
        try:
            if self.nb.select() == str(self.clipt) and not self.clip_files:
                jp = self.jp_var.get().strip()
                if jp and Path(jp).exists():
                    self._clip_add_files([jp])
        except Exception:  # noqa: BLE001
            pass

    def _open_dir(self, d):
        try:
            if sys.platform == "win32":
                os.startfile(d)  # noqa: S606
            else:
                subprocess.Popen(["xdg-open", d])
        except Exception:  # noqa: BLE001
            pass

    def _clip_pick_en(self):
        p = filedialog.askopenfilename(title="英語版の映像を選択", filetypes=MEDIA_TYPES)
        if p:
            self.clip_en.set(p)
            if not self.clip_out.get():
                self.clip_out.set(str(Path(p).parent))

    def _clip_pick_out(self):
        d = filedialog.askdirectory(title="保存先フォルダを選択")
        if d:
            self.clip_out.set(d)

    def _clip_add_files(self, files):
        for p in files:
            if p and p not in self.clip_files and not p.lower().endswith(".json"):
                self.clip_files.append(p)
                self.clip_tree.insert("", "end", iid=str(len(self.clip_files) - 1), values=(Path(p).name, "待機中"))

    def _clip_add(self):
        self._clip_add_files(list(filedialog.askopenfilenames(title="日本語のファイルを選択 (複数選べます)", filetypes=MEDIA_TYPES)))

    def _clip_drop(self, ev):
        self._clip_add_files(list(self.tk.splitlist(ev.data)))

    def _clip_remove(self):
        sel = set(self.clip_tree.selection())
        if not sel:
            return
        keep = [p for i, p in enumerate(self.clip_files) if str(i) not in sel]
        st = {p: self.clip_tree.item(str(i), "values")[1] for i, p in enumerate(self.clip_files)}
        self._clip_clear()
        self._clip_add_files(keep)
        for i, p in enumerate(self.clip_files):
            self.clip_tree.set(str(i), "st", st[p])

    def _clip_clear(self):
        self.clip_files = []
        self.clip_tree.delete(*self.clip_tree.get_children())

    def _clip_set(self, i, text, tag=""):
        iid = str(i)
        if self.clip_tree.exists(iid):
            self.clip_tree.set(iid, "st", text)
            self.clip_tree.item(iid, tags=(tag,) if tag else ())

    def run_clip(self):
        en_p, files = self.clip_en.get().strip(), list(self.clip_files)
        if not en_p or not Path(en_p).exists():
            messagebox.showinfo("英語版の映像", "英語版の映像を選んでください。")
            return
        if not files:
            messagebox.showinfo("日本語のファイル", "日本語のファイルを追加してください。")
            return
        outd = Path(self.clip_out.get().strip() or Path(en_p).parent)
        self.clip_out.set(str(outd))
        try:
            outd.mkdir(parents=True, exist_ok=True)
        except OSError as ex:
            messagebox.showwarning("保存先を使えません", f"保存先のフォルダを作れませんでした。\n{outd}\n\n{ex}")
            return
        outs = unique_outs(files, outd)
        over = False
        if any(o.exists() for o in outs):
            over = messagebox.askyesno("上書き確認", "同じ名前のファイルが既にあります。上書きしますか?\n(「いいえ」だと、その分は飛ばします)")
        try:
            crf = int(self.clip_crf.get())
        except (tk.TclError, ValueError):
            crf = 18
        crf = max(0, min(51, crf))
        codec = "h264" if self.clip_codec.get().startswith("H.264") else "auto"
        ast = self._ast_want()
        self.clip_btn.state(["disabled"])
        self.clip_stop.state(["!disabled"])
        self.clip_open.pack_forget()
        self.clip_msg.config(text="英語版を読み込んでいます…", fg="#333")
        self.clip_bar.config(value=0)
        n = len(files)

        def work():
            try:
                en = Media(en_p, 0)
            except Exception as ex:  # noqa: BLE001
                self.q.put(lambda ex=ex: (self.clip_msg.config(text=f"⚠ 英語版を読み込めませんでした: {ex}", fg="#b33"),
                                    self.clip_btn.state(["!disabled"]), self.clip_stop.state(["disabled"])))
                return
            except Cancelled:
                self.q.put(lambda: (self.clip_msg.config(text="中止しました", fg="#8a5a00"),
                                    self.clip_btn.state(["!disabled"]), self.clip_stop.state(["disabled"])))
                return
            job, stopped = _TL.job, False
            res = {"ok": 0, "warn": 0, "ng": 0, "skip": 0}
            for i, (jp_p, out) in enumerate(zip(files, outs)):
                def st(text, tag="", i=i):
                    self.q.put(lambda: self._clip_set(i, text, tag))

                def prog(fr, msg, i=i):
                    job.check()
                    self.q.put(lambda: (self.clip_bar.config(value=(i + fr * 0.5) / n * 100),
                                        self.clip_msg.config(text=f"({i + 1}/{n}) {Path(jp_p).name}: {msg}", fg="#333")))
                if job.ev.is_set():
                    stopped = True
                    break
                if out.exists() and not over:
                    st("飛ばしました (同じ名前のファイルがあります)", "warn")
                    res["skip"] += 1
                    continue
                try:
                    st("音を照合しています…")
                    jp = Media(jp_p, ast)
                    segs, info = auto_align(en, jp, prog)
                    if not info["ok"] or not segs:
                        st("× " + (info.get("msg") or "一致する場所が見つかりませんでした"), "ng")
                        res["ng"] += 1
                        continue
                    c0, c1 = segs[0]["en_start"], segs[-1]["en_end"]
                    flag = "・".join(sorted({s["flag"] for s in segs if s.get("flag")}))
                    st("切り出して書き出しています…")
                    self.q.put(lambda i=i: self.clip_bar.config(value=(i + 0.6) / n * 100))
                    sg = []
                    for s in segs:
                        d = {"en_start": round(s["en_start"], 4), "en_end": round(s["en_end"], 4),
                             "jp_start": round(s["jp_start"], 4), "fit": s.get("fit", "stretch")}
                        if s["jp_end"] is not None:
                            d["jp_end"] = round(s["jp_end"], 4)
                        sg.append(d)
                    proj = {"en_video": en_p, "jp_media": jp_p, "jp_audio_stream": ast, "output": str(out),
                            "keep_en_audio": True, "audio_codec": "aac", "audio_bitrate": "256k", "segments": sg,
                            "clip": {"start": round(c0, 4), "end": round(c1, 4), "crf": crf, "preset": "medium", "codec": codec}}
                    tmpd = Path(tempfile.mkdtemp(prefix="syncdub_"))
                    try:
                        pj = tmpd / "project.json"
                        pj.write_text(json.dumps(proj, ensure_ascii=False), encoding="utf-8")
                        buf = io.StringIO()
                        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                            main([str(pj)])
                    finally:
                        shutil.rmtree(tmpd, ignore_errors=True)
                    span = f"英語版 {self.short(c0)}〜{self.short(c1)} を切り出し"
                    m_enc = re.search(r"映像エンコーダ: (\S+)", buf.getvalue())
                    if m_enc:
                        span += f" [{ENC_LABEL.get(m_enc.group(1), m_enc.group(1))}]"
                    if "カット部分を飛ばして" in buf.getvalue():
                        span += " (日本語版でカットされた部分は飛ばしました)"
                    if flag:
                        st(f"✔ 完了 (要確認: {flag}) {span}", "warn")
                        res["warn"] += 1
                    else:
                        st(f"✔ 完了 {span}", "ok")
                        res["ok"] += 1
                except subprocess.CalledProcessError as ex:
                    st("× ffmpegでエラー: " + (ex.stderr or "")[-120:].replace("\n", " "), "ng")
                    res["ng"] += 1
                except Exception as ex:  # noqa: BLE001
                    st(f"× エラー: {ex}", "ng")
                    res["ng"] += 1
                except Cancelled:
                    st("中止しました (書きかけのファイルは消しました)", "warn")
                    stopped = True
                    break
                self.q.put(lambda i=i: self.clip_bar.config(value=(i + 1) / n * 100))

            def fin():
                self.clip_btn.state(["!disabled"])
                self.clip_stop.state(["disabled"])
                bits = [f"完了 {res['ok'] + res['warn']} 本"]
                if res["warn"]:
                    bits.append(f"うち要確認 {res['warn']} 本(聞いて確かめてください)")
                if res["ng"]:
                    bits.append(f"失敗 {res['ng']} 本")
                if res["skip"]:
                    bits.append(f"飛ばした {res['skip']} 本")
                self.clip_msg.config(text=("中止しました。" if stopped else "✔ ") + "、".join(bits), fg="#1f6f43" if not (res["ng"] or res["warn"] or stopped) else "#8a5a00")
                if res["ok"] + res["warn"]:
                    self.clip_open.pack(side="left", padx=8)
                self.say("切り出しを中止しました" if stopped else "切り出し完了")
            self.q.put(fin)
        self._job_start("clip", work)

    def _cancel_clip(self):
        if self._job_cancel("clip"):
            self.clip_stop.state(["disabled"])
            self.clip_msg.config(text="中止しています…", fg="#8a5a00")

    @staticmethod
    def short(t):
        sign = "-" if t < 0 else ""
        t = round(abs(t), 1)
        h, m, sec = int(t // 3600), int(t % 3600 // 60), t % 60
        return f"{sign}{h}:{m:02d}:{sec:04.1f}" if h else f"{sign}{m}:{sec:04.1f}"

    def _zone_update(self):
        for k, var in (("en", self.en_var), ("jp", self.jp_var)):
            z, p = self.zone[k], var.get().strip()
            if p:
                z["frame"].config(bg="#eaf7ee", highlightbackground="#3aa76d")
                for w in (z["title"], z["name"]):
                    w.config(bg="#eaf7ee")
                z["name"].config(text="✔ " + Path(p).name + "\n(クリックで選び直し)", fg="#1f6f43")
            else:
                z["frame"].config(bg="#f4f7fb", highlightbackground="#9db4d3")
                for w in (z["title"], z["name"]):
                    w.config(bg="#f4f7fb")
                z["name"].config(text=z["sub"] + "\nここにドロップ / クリックして選択", fg="#667")

    def _pick(self, k):
        p = filedialog.askopenfilename(title="英語版の映像を選択" if k == "en" else "日本語の録画を選択", filetypes=MEDIA_TYPES)
        if p:
            (self.en_var if k == "en" else self.jp_var).set(p)
            self._maybe_load()

    def _maybe_load(self):
        if self.en_var.get().strip() and self.jp_var.get().strip():
            self._auto_after_load = False  # 自動検出は「自動で合わせる」ボタンを押したときだけ
            self.load_media()
        elif self.nb.select() not in (str(self.findt), str(self.clipt)):   # 「録画から探す」「切り出し」では、この案内は無関係
            self.say("もう一方のファイルも選んでください")

    def _busy(self, flag, what):
        """処理 what("load" / "auto" / "render" / "pack")の始まり・終わり。どれかが動いている間は、合成と自動合わせのボタンを押せなくする。"""
        (self._on.add if flag else self._on.discard)(what)
        self._sync_buttons()

    def _sync_buttons(self):
        on = bool(self._on)
        self.render_btn.state(["disabled"] if on else ["!disabled"])
        self.auto_btn.state(["disabled"] if (on or not all(self.media.values())) else ["!disabled"])
        self.easy_render.state(["disabled"] if (on or not self.segs) else ["!disabled"])
        self.auto_stop.state(["!disabled"] if "auto" in self._on else ["disabled"])
        for b in (self.render_stop, self.render_stop2):
            b.state(["!disabled"] if "render" in self._on else ["disabled"])

    def _drop_auto(self):
        """動いている自動合わせを取りやめて、速さの判定などを前の結果のものに戻す(中止したとき・別のファイルを読み込むとき)。"""
        if "auto" not in self._on:
            return
        self._job_cancel("auto")
        self._auto_id += 1
        self._speed_resolved, self._align_mode = self._auto_prev
        self._busy(False, "auto")

    def _cancel_auto(self):
        if self._job_cancel("auto"):
            self.auto_stop.state(["disabled"])
            self.auto_msg.config(text="中止しています…", fg="#8a5a00")

    def _cancel_render(self):
        if self._job_cancel("render"):
            for b in (self.render_stop, self.render_stop2):
                b.state(["disabled"])
            self.easy_done.config(text="中止しています…", fg="#8a5a00")

    # 日本語の録画の、使う音声の番号と、左右の選択
    def _ast_want(self):
        try:
            return max(0, int(self.jp_ast.get()))
        except (tk.TclError, ValueError):       # 欄が空・数字でない
            return 0

    def _ch_want(self):
        return next((k for k, v in JP_CH.items() if v == self.jp_ch.get()), "")

    def _ch_changed(self, _e=None):
        """左右の選択を変えたとき: 読み込みずみなら、音声だけ入れ替わるように読み直す(時刻は変わらないので、指定の一覧は残す)。"""
        m = self.media
        if not all(m.values()) or not self._stale_media():
            return
        self._drop_auto()
        jp = m["jp"]
        same = lambda a, b: os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))  # noqa: E731
        if (same(m["en"].path, self.en_var.get().strip()) and same(jp.path, self.jp_var.get().strip())
                and min(self._ast_want(), len(audio_streams(jp.info)) - 1) == jp.astream):
            self._proj_items = (json.loads(json.dumps(self.items)), self.en_var.get(), self.jp_var.get(), self._speed_resolved, self.auto_flags)
        self._auto_after_load = False
        self.load_media()

    # ---------- 自動で合わせる ----------
    def run_auto(self):
        if not all(self.media.values()):
            return
        if self._stale_media():        # 念のため: 選んでいるファイルと中身が違えば、読み込み直してから合わせる
            self._auto_after_load = True
            self.load_media()
            return
        en, jp = self.media["en"], self.media["jp"]
        self._auto_prev = (self._speed_resolved, getattr(self, "_align_mode", "音"))      # 中止したとき、前の結果と一緒に戻す
        self._auto_id = tok = getattr(self, "_auto_id", 0) + 1       # 途中で別のファイルが読み込まれたら、番号が変わる(_drop_auto)
        self._busy(True, "auto")
        self.pbar.config(value=0)
        by_video = bool(self.easy_video.get())
        self._align_mode = "音+映像" if by_video else "音"
        auto_speed = self.speed_mode.get() == SPEED_AUTO
        self._speed_resolved = ""
        mode0 = "" if auto_speed else self.speed_key()
        base_mode = self._align_mode
        self.auto_msg.config(text=("音と画面の両方で、対応する場所を探しています…(長い動画は10分以上かかることがあります)" if by_video
                                   else "音を照合して、対応する場所を探しています…(長い動画は数分かかります)"), fg="#333")
        self.easy_done.config(text="")

        mine = lambda: tok == self._auto_id  # noqa: E731

        def prog(fr, msg):
            job.check()            # 「中止」が押されていたら、ここで抜ける
            self.q.put(lambda: (self.pbar.config(value=fr * 100), self.auto_msg.config(text=msg)) if mine() and not job.ev.is_set() else None)

        def cancelled():
            if not mine():
                return
            self._drop_auto()
            self.pbar.config(value=0)
            self.auto_msg.config(text="自動合わせを中止しました。" + ("前の結果は、そのまま残っています。" if self.segs else ""), fg="#8a5a00")
            self.say("自動合わせを中止しました")

        def work():
            nonlocal job
            job = _TL.job
            try:
                mode = mode0
                if auto_speed:
                    prog(0.0, "2本の速さが同じかどうかを調べています…")
                    mode, by = detect_speed_any(en, jp, prog)
                    mode = mode or ""
                    self._speed_by = by

                def note(mode=mode):
                    if not mine():
                        return
                    self._speed_resolved = mode if auto_speed else ""
                    self._align_mode = base_mode + (f" / {SPEED_MODES[mode][0]}" + ("(自動で判定)" if auto_speed else "") if mode else "")
                self.q.put(note)
                if mode:
                    segs, info = align_speed(en, jp, by_video, SPEED_MODES[mode][1], prog, self._speed_cache)
                else:
                    segs, info = (combined_align if by_video else auto_align)(en, jp, prog)
            except Exception as ex:  # noqa: BLE001
                segs, info = [], {"ok": False, "unused_jp": [], "msg": f"解析中にエラーが起きました: {ex}"}
            except Cancelled:
                self.q.put(cancelled)
                return
            # 合わせている間に別のファイルが読み込まれていたら、この結果は使わない(別の動画の区間が入ってしまうため)
            self.q.put(lambda: self._auto_done(segs, info) if mine() else None)
        job = None
        self._job_start("auto", work)

    def _speed_hint(self):
        """読み込んだ2本のコマ数から、片方だけ PAL版(25コマ)らしいときに知らせる。"""
        m = self.media
        if not all(m.values()) or self.speed_mode.get() != SPEED_MODES[""][0]:
            return
        pal = {k: any(abs(m[k].fps - f) < 0.01 for f in (25.0, 50.0)) for k in ("en", "jp")}
        if pal["en"] != pal["jp"]:
            who = "英語版" if pal["en"] else "日本語の録画"
            self.auto_msg.config(text=f"※ {who}は25コマの動画(PAL版)のようです。長さが約4%違う(速さが違う)版なら、"
                                      "「詳細設定」の「速さの違う版どうしを合わせるとき」で選んでから、自動で合わせてください。", fg="#a60")

    def speed_key(self):
        """いま使う「速さの違い」を、設定のキー("" / "en_pal" / "jp_pal")で返す。「自動で判定する」のときは、自動合わせで決まったもの。"""
        if self.speed_mode.get() == SPEED_AUTO:
            return self._speed_resolved
        return next((k for k, v in SPEED_MODES.items() if v[0] == self.speed_mode.get()), "")

    def _auto_done(self, segs, info):
        # このファイルで、すでに何か作業をしていたか。区間があるか、区間は全部消してあっても履歴が残っていれば「していた」。
        # していたなら、Ctrl+Z でその状態に戻れるようにする。まだ何もしていない(読み込んだだけ)なら、この結果を出発点にする
        had = bool(self._last or self.undo_st or self.redo_st)
        if not info["ok"]:
            self.items, self.auto_flags = [], None
            self.rebuild(track=had)
            if not had:
                self.reset_history()
            self.pbar.config(value=0)
            self.auto_msg.config(text="⚠ " + info["msg"], fg="#b33")
            self._busy(False, "auto")
            return
        try:
            en_len = float(self.media["en"].end)
        except Exception:  # noqa: BLE001
            en_len = None
        self.items = items_from_segs(segs, en_len)
        self._align_unused = list(info.get("unused_jp") or [])
        self._align_segs = [dict(x) for x in segs]
        # 全部の区間ぶん持つ(理由が空 = 高い一致度)。一致度の数字は、音で合わせた区間だけ(映像で合わせた区間は、数字の意味が違うので出さない)
        self.auto_flags = [(s["en_start"], s["en_end"], s.get("flag") or "",
                            float(s["conf"]) if s.get("note") == "自動" and s.get("conf") else None) for s in segs]
        self.rebuild(track=had)
        if not had:
            self.reset_history()    # 何もない所からの自動合わせ: この結果が出発点(Ctrl+Z で空に戻らない)
        self.pbar.config(value=100)
        warn = sum(1 for x in self.auto_flags if x[2])
        lines = [f"✔ 自動で合わせました (区間 {len(segs)} 個)。"]
        if getattr(self.media["jp"], "lr_note", ""):
            lines.append("・" + self.media["jp"].lr_note)
        if self.speed_key():
            lines.append(f"・{SPEED_MODES[self.speed_key()][0]} として合わせました"
                         + (f"({getattr(self, '_speed_by', '音')}から自動で判定。違っていたら、「詳細設定」で選び直してください)"
                            if self.speed_mode.get() == SPEED_AUTO else "") + "。")
        for a, b in info["unused_jp"][:5]:
            lines.append(f"・日本語の録画の {self.short(a)} 〜 {self.short(b)} (約{int(b - a)}秒) は使いません (CMなど)。")
        if len(info["unused_jp"]) > 5:
            lines.append(f"・ほか {len(info['unused_jp']) - 5} か所も使いません。")
        lines.append(f"・「要確認」が {warn} 件あります。下の表で聞き比べて確かめてください。" if warn
                     else "・すべて高い一致度でした。念のため下の表で聞き比べてから、合成してください。")
        self.auto_msg.config(text="\n".join(lines), fg="#1f6f43" if not warn else "#8a5a00")
        self._busy(False, "auto")
        self.say("自動で合わせました")

    def refresh_easy(self):
        self.etree.delete(*self.etree.get_children())
        for i, s in enumerate(self.segs):
            ed = s["en_end"] - s["en_start"]
            je = s["jp_end"] if s["jp_end"] is not None else s["jp_start"] + ed
            if self.auto_flags is None:
                flag, st, cf = "", "手動で設定", "—"
            else:
                flag, lv, conf = self._seg_level(s)
                st = "要確認: " + flag if flag else "OK"
                cf = LEVEL_NAME[lv] + (f" ({conf:.0f})" if conf is not None else "")
            self.etree.insert("", "end", iid=str(i), tags=("warn",) if flag else (), values=(
                seg_letter(i), f"{self.short(s['en_start'])} 〜 {self.short(s['en_end'])}",
                f"{self.short(s['jp_start'])} 〜 {self.short(je)}", cf, st))
        self._sync_buttons()

    def _seg_level(self, s):
        """いまの区間 s に重なる、自動合わせの結果をまとめる。戻り値: (理由, 段階 0〜2, 一致度の数字 or None)。
        重なる区間が複数あるときは、悪いほう(段階は大きいほう、数字は小さいほう)。"""
        hit = [x for x in (self.auto_flags or []) if x[0] < s["en_end"] - 1e-6 and x[1] > s["en_start"] + 1e-6]
        flag = "・".join(dict.fromkeys(x[2] for x in hit if x[2]))
        confs = [x[3] for x in hit if x[3] is not None]
        return flag, max((flag_level(x[2]) for x in hit), default=0), (min(confs) if confs else None)

    def on_easy_select(self, _):
        s = self.etree.selection()
        if s and self.media["en"]:
            seg = self.segs[int(s[0])]
            for t in self.tr.values():
                t.sel = int(s[0])
                t.redraw()
            self.set_cursor("en", seg["en_start"], scroll=True)
            self.set_cursor("jp", seg["jp_start"], scroll=True)

    def _listen(self, k):
        if not self.etree.selection():
            self.say("先に、表の行を選んでください")
            return
        self.play(k)

    # ---- 書き出した動画の自動チェックと、貼り付け用の報告文
    def _beta_report(self, c, issues, notes, log=""):
        """c: 合成したときの控え(_snapshot)。"""
        def med(path):
            try:
                inf = probe(path)
                st = []
                for x in inf.get("streams", []):
                    if x.get("codec_type") == "video":
                        st.append(" ".join(str(v) for v in ("映像", x.get("codec_name"), f"{x.get('width')}x{x.get('height')}" if x.get("width") else None,
                                                            x.get("r_frame_rate")) if v))
                    elif x.get("codec_type") == "audio":
                        st.append(" ".join(str(v) for v in ("音声", x.get("codec_name"), f"{x.get('channels')}ch" if x.get("channels") else None,
                                                            f"{x.get('sample_rate')}Hz" if x.get("sample_rate") else None) if v))
                return f"{Path(path).name} / 長さ {_mmss(fmt_duration(inf))} / " + ", ".join(st)
            except Exception as ex:  # noqa: BLE001
                return f"{Path(path).name} (情報を読めず: {ex})"
        L = [f"syncdub 自動チェック報告  {ver_label()}  {datetime.now():%Y-%m-%d %H:%M}",
             f"合わせ方: かんたん / {c['mode']}" + (" (自動合わせのあと、手で直しています)" if c["hand"] else ""),
             "英語版: " + med(c["en"]),
             "日本語: " + med(c["jp"]) + f" / 使った音声 {c['ast']}番" + (f" ({JP_CH[c['ch']]})" if c["ch"] else ""),
             "出力: " + med(c["out"]), ""]
        if getattr(c["media"].get("jp"), "lr_note", ""):
            L[-1:] = ["※ 日本語の録画は、左右で音が大きく違います(二か国語音声かもしれません)", ""]
        if issues is None:
            L.append("■ 自動チェックはできませんでした")
        elif issues:
            L.append(f"■ おかしそうな所 {len(issues)} 件 (時刻は出力した動画の時刻)")
            L += ["  " + x for x in issues[:60]]
        else:
            L.append("■ おかしそうな所は見つかりませんでした")
        L += ["  (" + x + ")" for x in notes]
        L += ["", "■ 自動合わせの結果 (英語版の時間 → 日本語録画の時間 / 状態)"]
        for x in c["align_segs"]:
            je = x["jp_end"] if x.get("jp_end") is not None else x["jp_start"] + (x["en_end"] - x["en_start"])
            L.append(f"  {x['en_start']:.2f}〜{x['en_end']:.2f} → {x['jp_start']:.2f}〜{je:.2f}"
                     + (" 伸縮" if x.get("jp_end") is not None else "") + (" 頭詰め" if x.get("trim_s") else "")
                     + (" 末尾詰め" if x.get("trim_e") else "")
                     + (f" / 一致度 {x['conf']:.0f}" if x.get("note") == "自動" and x.get("conf") else "")
                     + (f" / {x['flag']}" if x.get("flag") else ""))
        if c["unused"]:
            L.append("  使わなかった日本語: " + ", ".join(f"{a:.1f}〜{b:.1f}" for a, b in c["unused"]))
        L += ["", "■ 合成に使った区間 (英語版 → 日本語録画)"]
        for x in c["segs"]:
            je = x.get("jp_end")
            L.append(f"  {x['en_start']:.2f}〜{x['en_end']:.2f} → {x['jp_start']:.2f}" + (f"〜{je:.2f}" if je is not None else ""))
        if log:
            L += ["", "■ 合成のログ(末尾)", log[-700:].strip()]
        return "\n".join(L)

    def _beta_check(self, snap, log=""):
        out = snap["out"]
        self._check_id = cid = getattr(self, "_check_id", 0) + 1       # 続けて合成したとき、前のチェックの結果が、あとの結果を上書きしないように
        name = Path(out).name
        self.say("書き出した動画を自動チェックしています…")
        # かかる時間は、動画の大きさ(読み込む量)でほぼ決まる。前回までにかかった実績(1GBあたりの秒数)から目安を出す。
        # 実績がまだないとき(初回)は、目安を出さずに経過時間だけを見せる
        try:
            gb = max(os.path.getsize(out) / 1e9, 0.01)
        except OSError:
            gb = 0.0
        rate = self._setting("check_sec_per_gb", None)
        est = rate * gb if rate and gb else None
        t0 = time.time()
        state = {"on": True}

        def mmss(v):
            v = int(round(v))
            return f"{v // 60}分{v % 60:02d}秒" if v >= 60 else f"{v}秒"

        def tick():
            if not state["on"] or cid != self._check_id or "render" in self._on:
                return
            el = time.time() - t0
            if est is None:
                tail = "(初回なので、かかる時間を測っています)"
            elif el <= est:
                tail = f"(目安 約{mmss(est)})"
            else:
                tail = f"(目安の約{mmss(est)}を過ぎました。もう少しかかります)"
            self.easy_done.config(text=f"✔ 完成しました: {name}　／　自動チェック中… {mmss(el)} 経過 {tail}", fg="#1f6f43")
            if est:
                self.rbar.config(value=min(99.0, 100.0 * el / est))
            self.after(1000, tick)
        if est:
            self.rbar.config(mode="determinate", maximum=100, value=0)
        else:
            self.rbar.config(mode="indeterminate")
            self.rbar.start(12)
        tick()
        cuts = sorted({round(float(v), 3) for x in snap["segs"] for v in (x["en_start"], x["en_end"])})

        segs_now, q = snap["segs"], SPEED_MODES[snap["speed"]][1]
        ramps = stretch_ramps(segs_now, q)
        alt_check = q if snap["speed"] else 0.0     # 速さの違う版(PAL版): 波形で測れなければ、音の立ち上がりで測る
        med = snap["media"]
        self._beta_virtual = None

        def work():
            try:
                issues, notes = output_check(out, cuts=cuts, ramps=ramps, alt=alt_check)
            except Cancelled:
                return
            except Exception as ex:  # noqa: BLE001
                issues, notes = None, [f"チェック中にエラー: {ex}"]
            try:      # 記録用: 合成せずに測った数字も取っておく(回帰チェックは、この数字と比べる)
                virt = measure_segs(med["en"], med["jp"], segs_now, q) if all(med.values()) else None
            except Exception:  # noqa: BLE001
                virt = None
            except Cancelled:       # 次の合成が始まった・ソフトを終わる
                return
            self.q.put(lambda: done(issues, notes, virt))

        def done(issues, notes, virt=None):
            state["on"] = False
            if cid != self._check_id or "render" in self._on:      # もう次の合成が始まっている
                return
            self._beta_virtual = virt
            self._beta_last = {"out": out, "issues": issues, "notes": notes, "segs": segs_now, "snap": snap}
            if gb and issues is not None:      # 今回かかった時間を覚えておく(前回までの実績と半分ずつ混ぜる)
                new = (time.time() - t0) / gb
                self._save_settings(check_sec_per_gb=round(new if not rate else 0.5 * rate + 0.5 * new, 1))
            self.rbar.stop()
            self.rbar.config(mode="determinate", value=0)
            res = ("自動チェックはできませんでした" if issues is None
                   else f"自動チェック: おかしそうな所 {len(issues)} 件" if issues else "自動チェック: 問題は見つかりませんでした")
            self.easy_done.config(text=f"✔ 完成しました: {name}　／　{res}", fg="#b36b00" if issues else "#1f6f43")
            rep = self._beta_report(snap, issues, notes, log)
            self._beta_rep = rep
            if not self.beta_btn.winfo_ismapped():
                self.beta_btn.pack(side="left", padx=4)
            if virt is not None and not self.rec_btn.winfo_ismapped():
                self.rec_btn.pack(side="left", padx=4)
            if issues:
                self.say(f"合成完了 (自動チェック: おかしそうな所 {len(issues)} 件)")
                self._beta_show(rep, f"書き出した動画に、おかしそうな所が {len(issues)} 件ありました。\n"
                                     "その場所を見て・聞いて確かめてください。下の文面は、不具合を報告するときにそのまま使えます(「コピー」)。")
            else:
                self.say("合成完了 (自動チェック: 問題は見つかりませんでした)" if issues is not None else "合成完了 (自動チェックはできませんでした)")
        self._job_start("check", work)

    def _beta_show(self, rep=None, head="書き出した動画の自動チェックの結果です。不具合を報告するときは、「コピー」でこの文面をそのまま使えます。"):
        rep = rep or getattr(self, "_beta_rep", "")
        w = tk.Toplevel(self)
        w.title("自動チェック")
        w.geometry("760x520")
        ttk.Label(w, text=head, justify="left").pack(anchor="w", padx=10, pady=(10, 4))
        bf = ttk.Frame(w)
        bf.pack(side="bottom", fill="x", padx=10, pady=8)
        fr = ttk.Frame(w)
        fr.pack(fill="both", expand=True, padx=10)
        tx = tk.Text(fr, wrap="word", font=("Consolas", 9))
        sb = ttk.Scrollbar(fr, orient="vertical", command=tx.yview)
        tx.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tx.pack(side="left", fill="both", expand=True)
        tx.insert("1.0", rep)
        note = ttk.Label(bf, text="")

        def copy():
            self.clipboard_clear()
            self.clipboard_append(tx.get("1.0", "end-1c"))
            note.config(text="コピーしました")
        ttk.Button(bf, text="コピー", command=copy).pack(side="left")
        note.pack(side="left", padx=8)
        ttk.Button(bf, text="閉じる", command=w.destroy).pack(side="right")

    # ---- 成功した結果の記録と、回帰チェック
    def _record_success(self):
        last = getattr(self, "_beta_last", None)
        virt = getattr(self, "_beta_virtual", None)
        if not last or virt is None:
            return
        from tkinter import simpledialog
        memo = simpledialog.askstring("成功として記録", "成功と判断した理由のメモ (例: 通して聞いた。OPと暗転の所も問題なし)", parent=self)
        if memo is None:
            return
        c = last["snap"]           # いま画面にあるものではなく、合成したときのもの
        jp_p = Path(c["jp"])
        mode = c["mode"] if c["mode"] != "?" else "音"
        rec = {"name": jp_p.stem, "en": str(Path(c["en"]).resolve()), "jp": str(jp_p.resolve()),
               "jp_ast": c["ast"], "jp_ch": c["ch"], "speed": c["speed"], "mode": mode, "hand_edited": c["hand"],
               "version": APP_VERSION, "beta": BETA_BUILD if BETA_REVIEW else 0, "date": f"{datetime.now():%Y-%m-%d %H:%M}", "memo": memo.strip(),
               "segs": segs_to_rows(last["segs"]), "unused": [[round(a, 2), round(b, 2)] for a, b in c["unused"]],
               "output_check": {"issues": last["issues"], "notes": last["notes"]}, "virtual": virt}
        d = Path(__file__).resolve().parent / RECORD_DIR
        try:
            d.mkdir(exist_ok=True)
            f = d / (re.sub(r'[\\/:*?"<>|]', "_", jp_p.stem) + (".json" if mode == "音" else "_映像.json"))
            write_text_safely(f, json.dumps(rec, ensure_ascii=False, indent=1))
        except OSError as ex:
            messagebox.showerror("記録できません", str(ex))
            return
        note = "\n(手で直した結果です。回帰チェックでは、自動合わせの結果と比べるので「変化あり」と出ます)" if rec["hand_edited"] else ""
        messagebox.showinfo("記録しました", f"{f.name} に記録しました。{note}\n\n"
                            "新しい版に更新したあと、「更新・設定」→「記録と比べる」で、同じ結果になるか確かめられます。")

    def _record_failure(self):
        """合っていない所を、時刻つきで記録する(失敗の記録)。合わせ方や出力は変えない。"""
        if not all(self.media.values()) or not self.segs:
            messagebox.showinfo("合わない所を記録", "先に、英語版と日本語の録画を読み込んで、「自動で合わせる」をしてください。")
            return
        fe, fj = self.fps("en"), self.fps("jp")
        w = tk.Toplevel(self)
        w.title("合わない所を記録")
        w.transient(self)
        w.resizable(False, False)
        fr = ttk.Frame(w, padding=12)
        fr.pack(fill="both", expand=True)
        tk.Label(fr, justify="left", anchor="w", wraplength=520, text=(
            "合っていない所を記録します。記録はこのパソコンの中だけに残ります(動画の名前と場所が入ります)。\n"
            "手動調整タブで、英語版のカーソルを「おかしい所」に、日本語のカーソルを「そこに来るはずの音」に置いてから開くと、時刻が入ります。")
                 ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        v_en = tk.StringVar(value=tc(max(self.tr["en"].cursor, 0.0)))
        v_jp = tk.StringVar(value=tc(self.tr["jp"].cursor))
        v_know = tk.BooleanVar(value=False)
        v_kind = tk.StringVar(value=FAIL_KINDS[0])
        v_memo = tk.StringVar()
        ttk.Label(fr, text="おかしい所 (英語版の時刻)").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(fr, textvariable=v_en, width=16).grid(row=1, column=1, sticky="w")
        ttk.Label(fr, text="どうおかしいか").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Combobox(fr, textvariable=v_kind, values=FAIL_KINDS, state="readonly", width=30).grid(row=2, column=1, columnspan=2, sticky="w")
        ttk.Checkbutton(fr, text="正しい位置が分かる (日本語の録画の時刻)", variable=v_know).grid(row=3, column=0, sticky="w", pady=3)
        e_jp = ttk.Entry(fr, textvariable=v_jp, width=16)
        e_jp.grid(row=3, column=1, sticky="w")
        ttk.Label(fr, text="メモ (任意)").grid(row=4, column=0, sticky="w", pady=3)
        ttk.Entry(fr, textvariable=v_memo, width=46).grid(row=4, column=1, columnspan=2, sticky="w")
        tk.Label(fr, fg="#667", justify="left", anchor="w", wraplength=520, text=(
            "「正しい位置が分かる」にチェックを入れると、新しい版でその位置に合うようになったかを確かめられます。"
            "分からないときは外したままで構いません(結果が変わったかどうかだけを見ます)。")).grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 8))
        v_pack = tk.BooleanVar(value=True)
        v_pad = tk.StringVar(value="15")
        pf = ttk.Frame(fr)
        pf.grid(row=6, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(pf, text="報告用のファイルも出す (前後", variable=v_pack).pack(side="left")
        ttk.Entry(pf, textvariable=v_pad, width=4).pack(side="left")
        ttk.Label(pf, text="秒の切り抜き動画と、説明のテキスト)").pack(side="left")
        tk.Label(fr, fg="#667", justify="left", anchor="w", wraplength=520, text=(
            "保存先と同じ場所に「syncdub_報告_…」のフォルダを作り、英語版・日本語の録画・出来上がり(あれば)の、その所だけの小さい動画を入れます。"
            "元のファイルは変えません。どこにも送りません(送るかどうかは、自分で決められます)。")).grid(row=7, column=0, columnspan=3, sticky="w", pady=(2, 8))

        def save():
            try:
                t_en = parse_tc(v_en.get(), fe)
                t_jp = parse_tc(v_jp.get(), fj) if v_know.get() else None
            except (ValueError, TypeError):
                messagebox.showwarning("合わない所を記録", "時刻は 00:01:23.456 の形で入れてください。", parent=w)
                return
            pad = 0.0
            if v_pack.get():
                try:
                    pad = min(max(float(v_pad.get()), 3.0), 120.0)
                except ValueError:
                    messagebox.showwarning("合わない所を記録", "前後の秒数は、数字で入れてください(3〜120)。", parent=w)
                    return
            try:
                f, n = self._save_failure(t_en, t_jp, v_kind.get(), v_memo.get().strip())
            except OSError as ex:
                messagebox.showerror("記録できません", str(ex), parent=w)
                return
            w.destroy()
            self.say(f"合わない所を記録しました ({f.name}、この素材で {n} か所目)")
            if pad:
                self._export_pack(t_en, t_jp, v_kind.get(), v_memo.get().strip(), pad)
                return
            messagebox.showinfo("記録しました", f"{f.name} に記録しました(この素材で {n} か所目)。\n\n"
                                "新しい版に更新したあと、「更新・設定」→「記録と比べる」で、直ったかどうかを確かめられます。")
        bf = ttk.Frame(fr)
        bf.grid(row=8, column=0, columnspan=3, sticky="e")
        ttk.Button(bf, text="記録する", command=save).pack(side="left", padx=4)
        ttk.Button(bf, text="やめる", command=w.destroy).pack(side="left")
        self._fail_dialog = (w, v_en, v_jp, v_know, v_kind, v_memo, save, v_pack, v_pad)       # 動作確認用

    def _export_pack(self, t_en, t_jp, kind, memo, pad):
        """報告用のファイル(その所だけの切り抜き動画と、説明のテキスト)を、保存先と同じ場所のフォルダに出す。"""
        en, jp = self.media["en"], self.media["jp"]
        rows = segs_to_rows(self.segs)
        out = self.out_path.get().strip()
        base = Path(out).resolve().parent if out and Path(out).resolve().parent.is_dir() else Path(en.path).resolve().parent
        name = re.sub(r'[\\/:*?"<>|]', "_", Path(jp.path).stem)[:60]
        folder = base / f"syncdub_報告_{name}_{int(t_en // 60):02d}m{int(t_en % 60):02d}s_{datetime.now():%m%d_%H%M%S}"
        show = lambda v: "なし(無音)" if v is None else f"{v:.2f}秒"  # noqa: E731
        last = getattr(self, "_beta_last", None) or {}
        flag, lv, conf = self._seg_level({"en_start": t_en, "en_end": t_en + 0.01}) if self.auto_flags is not None else ("", None, None)
        T = [f"syncdub 合わない所の報告  {ver_label()}  {datetime.now():%Y-%m-%d %H:%M}", report_env(), "",
             f"■ おかしい所: 英語版の {tc(t_en)} ({t_en:.2f}秒)  [{kind}]",
             f"  そこに出ている日本語の録画の時刻: {show(jp_at(rows, t_en))}",
             f"  正しい位置(日本語の録画の時刻): {'分からない' if t_jp is None else f'{tc(t_jp)} ({t_jp:.2f}秒)'}",
             "  合い具合: " + ("(手で直したあと)" if lv is None else LEVEL_NAME[lv] + (f" ({conf:.0f})" if conf is not None else "") + (f" / {flag}" if flag else "")),
             f"  メモ: {memo or '(なし)'}", "",
             f"英語版: {Path(en.path).name} / 長さ {_mmss(en.end)} / {en.fps:.3f}fps",
             f"日本語: {Path(jp.path).name} / 長さ {_mmss(jp.end)} / {jp.fps:.3f}fps / 使った音声 {jp.astream}番" + (f" ({JP_CH[jp.ch]})" if jp.ch else ""),
             f"合わせ方: {getattr(self, '_align_mode', '?')}" + (" (自動合わせのあと、手で直しています)" if self.auto_flags is None and self.items else "")]
        if getattr(jp, "lr_note", ""):
            T.append("※ 日本語の録画は、左右で音が大きく違います(二か国語音声かもしれません)")
        T += ["", "■ 自動合わせの結果 (英語版 → 日本語の録画 / 状態)"]
        for x in getattr(self, "_align_segs", []) or []:
            je = x["jp_end"] if x.get("jp_end") is not None else x["jp_start"] + (x["en_end"] - x["en_start"])
            T.append(f"  {x['en_start']:.2f}〜{x['en_end']:.2f} → {x['jp_start']:.2f}〜{je:.2f}" + (" 伸縮" if x.get("jp_end") is not None else "")
                     + (f" / 一致度 {x['conf']:.0f}" if x.get("note") == "自動" and x.get("conf") else "") + (f" / {x['flag']}" if x.get("flag") else ""))
        if getattr(self, "_align_unused", None):
            T.append("  使わなかった日本語: " + ", ".join(f"{a:.1f}〜{b:.1f}" for a, b in self._align_unused))
        T += ["", "■ 合成に使う区間 (英語版 → 日本語の録画)"]
        T += [f"  {a:.2f}〜{b:.2f} → {js:.2f}" + (f"〜{je:.2f}" if je is not None else "") for a, b, js, je in rows]
        T += ["", "■ 指定の一覧", "  " + json.dumps(self.items, ensure_ascii=False)]
        if self.warns:
            T += ["", "■ 警告"] + ["  " + str(x) for x in self.warns]
        if last:
            T += ["", f"■ 直近の自動チェック ({Path(str(last.get('out', ''))).name})"] + ["  " + str(x) for x in list(last.get("issues") or []) + list(last.get("notes") or [])]
        text = "\n".join(T)
        self._busy(True, "pack")
        self.say("報告用のファイルを作っています…")

        def work():
            try:
                made, failed = export_report_pack(folder, t_en, pad, en, jp, rows, out, text, say=lambda m_: self.q.put(lambda: self.say(m_)))
            except Exception as ex:  # noqa: BLE001
                log_exception("報告用のファイル", type(ex), ex, ex.__traceback__)
                self.q.put(lambda ex=ex: (self._busy(False, "pack"), self.say("報告用のファイルを作れませんでした"),
                                          messagebox.showerror("報告用のファイル", f"作れませんでした。\n{ex}")))
                return
            self.q.put(lambda: done(made, failed))

        def done(made, failed):
            self._busy(False, "pack")
            self.say(f"報告用のファイルを出しました ({folder.name})")
            self._pack_last = (folder, made, failed)
            messagebox.showinfo("報告用のファイル", "合わない所を記録して、報告用のファイルを出しました。\n\n" + str(folder) + "\n\n"
                                "・" + "\n・".join(made) + ("\n\n作れなかったもの:\n・" + "\n・".join(failed) if failed else "") + "\n\n"
                                "ファイルの名前(番組名が入ることがあります)が「報告.txt」に書かれます。人に送る前に、中身を確かめてください。")
            self._open_dir(str(folder))
        threading.Thread(target=work, daemon=True).start()

    def _save_failure(self, t_en, t_jp, kind, memo):
        """合わなかった所を1つ、記録のファイルに足す。戻り値: (ファイル, その素材で何か所目か)"""
        jp_p = Path(self.jp_var.get())
        mode = getattr(self, "_align_mode", "音")
        rows = segs_to_rows(self.segs)
        auto = segs_to_rows(getattr(self, "_align_segs", []) or [])
        hand = bool(self.auto_flags is None and self.items)
        d = Path(__file__).resolve().parent / RECORD_DIR / FAIL_DIR
        d.mkdir(parents=True, exist_ok=True)
        f = d / (re.sub(r'[\\/:*?"<>|]', "_", jp_p.stem) + (".json" if mode == "音" else "_映像.json"))
        rec = None
        if f.exists():
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                rec = None
        en_s, jp_s = str(Path(self.en_var.get()).resolve()), str(jp_p.resolve())
        ast, ch = self.media["jp"].astream, self.media["jp"].ch
        if (not rec or rec.get("en") != en_s or rec.get("jp") != jp_s or int(rec.get("jp_ast", 0)) != ast or rec.get("jp_ch", "") != ch
                or record_speed(rec) != self.speed_key()):
            rec = {"name": jp_p.stem, "en": en_s, "jp": jp_s, "jp_ast": ast, "jp_ch": ch, "speed": self.speed_key(), "mode": mode, "points": []}
        flag, lv, conf = self._seg_level({"en_start": t_en, "en_end": t_en + 0.01}) if self.auto_flags is not None else ("", None, None)
        rec["points"].append({
            "en": round(float(t_en), 3), "jp_ok": None if t_jp is None else round(float(t_jp), 3),
            "jp_got": (lambda v: None if v is None else round(v, 3))(jp_at(rows, t_en)),       # 記録したときに、そこへ出ていた日本語の時刻
            "jp_auto": (lambda v: None if v is None else round(v, 3))(jp_at(auto, t_en)),      # 自動合わせの結果では(手で直す前)
            "kind": kind, "memo": memo, "hand_edited": hand, "flag": flag, "level": lv, "conf": None if conf is None else round(conf, 1),
            "version": APP_VERSION, "beta": BETA_BUILD if BETA_REVIEW else 0, "date": f"{datetime.now():%Y-%m-%d %H:%M}",
            "segs": rows, "auto": auto})
        write_text_safely(f, json.dumps(rec, ensure_ascii=False, indent=1))
        return f, len(rec["points"])

    def _open_records(self):
        d = Path(__file__).resolve().parent / RECORD_DIR
        d.mkdir(exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(str(d))  # noqa: S606
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(d)])
        except OSError:
            pass

    def _regress_window(self):
        base = Path(__file__).resolve().parent
        recs = load_records(base) + load_fail_records(base)
        if not recs:
            messagebox.showinfo("記録と比べる", "まだ記録がありません。\n\nかんたんタブで合成して、結果に問題がなければ「成功として記録」を押してください。")
            return
        if not messagebox.askokcancel("記録と比べる", f"記録 {len(recs)} 件を、今の版でやり直して比べます(合成はしません)。\n"
                                      "1件あたり数分〜10分ほどかかります。始めますか?"):
            return
        w = tk.Toplevel(self)
        w.title("記録と比べる (回帰チェック)")
        w.geometry("820x560")
        head = ttk.Label(w, text="比べています…")
        head.pack(anchor="w", padx=10, pady=(10, 2))
        bar = ttk.Progressbar(w, maximum=1000)
        bar.pack(fill="x", padx=10)
        bf = ttk.Frame(w)
        bf.pack(side="bottom", fill="x", padx=10, pady=8)
        fr = ttk.Frame(w)
        fr.pack(fill="both", expand=True, padx=10, pady=(6, 0))
        tx = tk.Text(fr, wrap="word", font=("Consolas", 9))
        sb = ttk.Scrollbar(fr, orient="vertical", command=tx.yview)
        tx.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        tx.pack(side="left", fill="both", expand=True)
        note = ttk.Label(bf, text="")

        def copy():
            self.clipboard_clear()
            self.clipboard_append(tx.get("1.0", "end-1c"))
            note.config(text="コピーしました")
        ttk.Button(bf, text="コピー", command=copy).pack(side="left")
        note.pack(side="left", padx=8)
        ttk.Button(bf, text="閉じる", command=w.destroy).pack(side="right")

        def ui(fn):
            self.q.put(lambda: fn() if w.winfo_exists() else None)

        def work():
            rep = run_regress(base, say=lambda t: ui(lambda: head.config(text="比べています… " + t)),
                              progress=lambda f, m_: ui(lambda: bar.config(value=int(1000 * f))))
            ui(lambda: (head.config(text="終わりました。「コピー」で、結果をそのまま報告に使える文面にできます。"),
                        bar.config(value=1000), tx.insert("1.0", rep)))
        threading.Thread(target=work, daemon=True).start()

    def open_folder(self):
        d = str(Path(getattr(self, "_out_done", None) or self.out_path.get()).resolve().parent)
        try:
            if sys.platform == "win32":
                os.startfile(d)  # noqa: S606
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", d])
        except OSError:
            pass

    # ---------- GitHubからの自己更新 ----------
    def _setting(self, key, default):
        try:
            return json.loads((Path(__file__).resolve().parent / "syncdub_settings.json").read_text(encoding="utf-8")).get(key, default)
        except (OSError, ValueError):
            return default

    def _save_settings(self, **kw):
        """設定ファイルに、指定した項目だけを書き足す(ほかの項目は残す)。"""
        f = Path(__file__).resolve().parent / "syncdub_settings.json"
        try:
            cur = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(cur, dict):
                cur = {}
        except (OSError, ValueError):
            cur = {}
        cur.update(kw)
        try:
            write_text_safely(f, json.dumps(cur))
        except OSError as e:
            if not getattr(self, "_settings_warned", False):      # 知らせるのは、起動している間に1回だけ
                self._settings_warned = True
                msg = (f"設定を保存できませんでした。次に起動したとき、設定が元に戻ります。\n\n場所: {f}\n理由: {e}\n\n"
                       "本体を、書き込みのできるフォルダ(デスクトップやドキュメントなど)に置いてください。")
                self.after(100, lambda: messagebox.showwarning("syncdub", msg))

    # ---------- 想定外のエラーの記録・診断情報 ----------
    def report_callback_exception(self, exc, val, tb):
        """画面の操作の途中で起きた、想定外のエラー(tkinter がここに知らせてくる)。"""
        log_exception("画面の操作", exc, val, tb)
        try:
            self.say(f"想定外のエラーが起きました ({exc.__name__}: {val})。記録: {error_log_path()}")
        except Exception:  # noqa: BLE001
            pass

    def _notify_error_log(self):
        """前回までに記録されたエラーがあって、まだ知らせていなければ、1回だけ知らせる。"""
        f = error_log_path()
        try:
            mark = f"{f.stat().st_size}"
        except OSError:
            return
        if self._setting("error_log_seen", "") == mark:
            return
        self._save_settings(error_log_seen=mark)
        messagebox.showinfo("syncdub", "前回、想定外のエラーが記録されました。\n\n"
                            f"記録: {f}\n\n不具合を報告するときは、「更新・設定」→「診断情報を保存」でできるファイルを付けてください。")

    def report_bug(self):
        """不具合・要望の報告: 手順を見せて、報告フォームをブラウザで開く。"""
        import webbrowser
        d = tk.Toplevel(self)
        d.title("不具合・要望を報告")
        d.transient(self)
        d.resizable(False, False)
        tk.Label(d, justify="left", wraplength=500, padx=16, pady=12, text=(
            "報告フォームを、ブラウザで開きます。書くとよいこと:\n"
            "・何をしたら、どうなったか(出来上がった動画のことなら、おかしい所の時刻も)\n"
            "・syncdub の版とパソコンの環境(下の「版と環境をコピー」を押して、貼り付けてください)\n"
            "・合成のあとに出る「自動チェック報告」の文や、エラーの文面(そのまま貼れます)\n\n"
            "報告のしかたは、2つあります。\n"
            "① フォームで報告 … アカウントは要りません。書いた内容は、作者だけが読めます。\n"
            "② GitHub で報告 … GitHub のアカウント(無料)が要ります。だれでも見られるので、番組名や放送局の名前は書かないことを"
            "おすすめします。「診断情報を保存」でできるファイルを付けられます(動画のファイル名と場所が入ります)。")).pack()
        bf = ttk.Frame(d)
        bf.pack(pady=(0, 6))
        b2 = ttk.Frame(d)
        b2.pack(pady=(0, 12))

        def copy_env():
            self.clipboard_clear()
            self.clipboard_append(f"syncdub {ver_label()} / {report_env()}")
            self.say("版と環境をコピーしました。フォームに貼り付けてください")

        def go(url, what):
            webbrowser.open(url)
            self.say(f"{what}を、ブラウザで開きました")
        ttk.Button(bf, text="版と環境をコピー", command=copy_env).pack(side="left", padx=4)
        ttk.Button(bf, text="① フォームで報告 (アカウント不要)", command=lambda: go(REPORT_FORM, "報告フォーム")).pack(side="left", padx=4)
        ttk.Button(b2, text="診断情報を保存…", command=self._save_diagnostic).pack(side="left", padx=4)
        ttk.Button(b2, text="② GitHub で報告", command=lambda: go(report_url(), "GitHub の報告のページ")).pack(side="left", padx=4)
        ttk.Button(b2, text="閉じる", command=d.destroy).pack(side="left", padx=4)
        d.bind("<Escape>", lambda e: d.destroy())

    def _save_diagnostic(self):
        last = getattr(self, "_beta_last", None) or {}
        extra = [("読み込んでいる素材", "\n".join(f"{k}: {v}" for k, v in (("英語版", self.en_var.get()), ("日本語の録画", self.jp_var.get()),
                                                                    ("保存先", self.out_path.get())) if v)),
                 ("直近の警告", "\n".join(self.warns)),
                 ("直近の自動チェック", "\n".join([str(last.get("out", ""))] + [str(i) for i in last.get("issues") or []]
                                                + [str(n) for n in last.get("notes") or []]).strip())]
        p = filedialog.asksaveasfilename(title="診断情報を保存", defaultextension=".txt", filetypes=[("テキスト", "*.txt")],
                                         initialfile=f"syncdub_診断情報_{datetime.now():%Y%m%d_%H%M%S}.txt")
        if not p:
            return
        try:
            Path(p).write_text(diagnostic_text(extra), encoding="utf-8")
        except OSError as e:
            messagebox.showerror("syncdub", f"保存できませんでした: {e}")
            return
        messagebox.showinfo("syncdub", f"保存しました。\n{p}\n\nファイルの場所(番組名が入ることがあります)が書かれています。"
                            "人に送る前に、中身を確かめてください。")

    def _save_auto(self):
        self._save_settings(auto_update=self.auto_upd.get())

    def check_update(self, manual):
        def work():
            try:
                info, ref = fetch_update_info()
                if not update_is_newer(info):
                    if manual:
                        self.q.put(lambda: messagebox.showinfo("更新", f"最新版です ({ver_label()})"))
                    return
                code = download_update_source(info, ref)
                self.q.put(lambda: self._update_found(info, code))
            except Exception as ex:  # noqa: BLE001
                if manual:
                    self.q.put(lambda ex=ex: messagebox.showwarning("更新を確認できません", str(ex)))
        threading.Thread(target=work, daemon=True).start()

    def _restart(self, me):
        self._shutdown()
        try:
            subprocess.Popen([sys.executable, str(me)], **NOWIN)
        except OSError as ex:
            _CANCEL.clear()        # 開き直せなかったら、このまま使い続けられるように戻す
            messagebox.showerror("再起動できません", f"新しい版に置きかえましたが、開き直せませんでした。いちど閉じて、もう一度開いてください。\n\n{ex}")
            return
        self.destroy()

    def _update_found(self, info, code):
        notes = f"\n\n{info['notes']}" if info.get("notes") else ""
        if not messagebox.askyesno("更新", f"新しい版 {ver_label(info)} があります (現在 {ver_label()})。{notes}\n更新して再起動しますか?") or not self._ok_to_quit("更新"):
            return
        me = Path(__file__).resolve()
        try:
            install_update(code, me)
        except OSError as ex:
            messagebox.showerror("更新失敗", str(ex))
            return
        self._restart(me)

    def switch_channel(self):
        """正式版 ⇔ ベータ版 の切り替え。切り替え先の、その時点でいちばん新しい版をダウンロードして、このファイルを置きかえる。
        そのあとの更新は、切り替えた先の版(正式版は正式版、ベータ版はベータ版)を追いかける。"""
        to_beta = not BETA_REVIEW
        name = "ベータ版" if to_beta else "正式版"
        note = ("ベータ版は、試している途中の新しい機能が先に入る版です。正式版より不安定なことがあります。"
                if to_beta else "正式版は、確認の済んだ機能だけが入った版です。ベータ版だけにある新しい機能は、使えなくなります。")
        if not messagebox.askyesno(f"{name}に切り替える", f"{name}の最新版をダウンロードして、切り替えますか?\n\n{note}\n\n"
                                   "・設定や、保存した作業のファイルは、そのまま使えます\n"
                                   "・切り替えたあとの更新は、" + name + "の新しい版を確認します\n"
                                   "・元の版に戻したいときは、同じメニューからもう一度切り替えられます\n\n"
                                   "切り替えると、ソフトを再起動します(いまの作業内容は、先に「設定を保存」で保存してください)。"):
            return
        self.say(f"{name}をダウンロードしています…")

        def work():
            try:
                info, ref = fetch_update_info(beta=to_beta)
                code = download_update_source(info, ref, beta=to_beta)
            except Exception as ex:  # noqa: BLE001
                self.q.put(lambda ex=ex: (self.say("切り替えできませんでした"), messagebox.showwarning("切り替えできません", str(ex))))
                return
            self.q.put(lambda: done(code))

        def done(code):
            me = Path(__file__).resolve()
            if "def switch_channel" not in code and not messagebox.askyesno(
                    f"{name}に切り替える", f"いまの{name}には、まだ「切り替える」のメニューがありません。\n"
                    "切り替えたあとで元の版に戻すには、配布ページからファイルを入れ直す必要があります。\n\nそれでも切り替えますか?"):
                self.say("切り替えをやめました")
                return
            if not self._ok_to_quit("再起動"):
                self.say("切り替えをやめました")
                return
            try:
                install_update(code, me)        # いまの版は、バックアップに残る
            except OSError as ex:
                messagebox.showerror("切り替えできません", str(ex))
                return
            self._restart(me)
        threading.Thread(target=work, daemon=True).start()

    def rollback(self):
        me = Path(__file__).resolve()
        bk = latest_backup(me)
        if not bk:
            messagebox.showinfo("元に戻す", "バックアップがありません")
            return
        if not messagebox.askyesno("元に戻す", f"{bk.name} に戻して再起動しますか?") or not self._ok_to_quit("再起動"):
            return
        try:
            os.replace(bk, me)
        except OSError as ex:
            messagebox.showerror("失敗", str(ex))
            return
        self._restart(me)

    # ---------- ドラッグ&ドロップ ----------
    def _setup_dnd(self):
        if not DND_FILES:
            self.say("ドラッグ&ドロップを使うには: pip install tkinterdnd2 (なくても動作します)")
            return
        targets = {self: None, self.clip_en_ent: "clipen", self.find_en_frame: "findens", self.en2_tree: "findens", self.cm_tree: "findens", self.en_ent: "en", self.tr["en"]: "en", self.pv["en"]: "en",
                   self.jp_ent: "jp", self.tr["jp"]: "jp", self.pv["jp"]: "jp"}
        for k, z in self.zone.items():
            for w in (z["frame"], z["title"], z["name"]):
                targets[w] = k
        for w, k in targets.items():
            w.drop_target_register(DND_FILES)
            w.dnd_bind("<<Drop>>", lambda ev, k=k: self._on_drop(ev, k))

    def _on_drop(self, ev, k):
        files = list(self.tk.splitlist(ev.data))
        if not files:
            return
        if k == "clipen":  # 切り出しタブの、英語版の入力欄
            self.clip_en.set(files[0])
            if not self.clip_out.get():
                self.clip_out.set(str(Path(files[0]).parent))
            return
        if k == "findens":  # 録画から探すタブの、英語版の欄: 英語版の一覧に追加(複数OK)
            for x in files:
                if Path(x).is_file() and not x.lower().endswith(".json"):
                    self._en2_put(x)
            self._en2_fill()
            return
        if self.nb.select() == str(self.findt):  # 録画から探すタブ: ファイルもフォルダも日本語の録画として追加
            self._find_add_files(files)
            return
        if self.nb.select() == str(self.clipt):  # 切り出しタブが開いているときは、どこにドロップしても日本語ファイルの追加
            self._clip_add_files(files)
            return
        if files[0].lower().endswith(".json"):
            self.load_project(files[0])
            return
        if len(files) >= 2:
            self.en_var.set(files[0])
            self.jp_var.set(files[1])
        elif k:
            (self.en_var if k == "en" else self.jp_var).set(files[0])
        else:  # ウィンドウ全体に1つ → 空いている方へ
            (self.jp_var if self.en_var.get() and not self.jp_var.get() else self.en_var).set(files[0])
        self._maybe_load()

    # ---------- 共通 ----------
    def say(self, msg):
        self.status.config(text=msg)

    def logw(self, msg):
        self.log.insert("end", msg.rstrip() + "\n")
        self.log.see("end")

    def _poll(self):
        """作業スレッドから届いた「画面への反映」を行う。1つが失敗しても、残りと次の回は必ず続ける
        (止まると、合成や自動合わせが終わっても画面が変わらず、固まったように見えてしまう)。"""
        try:
            while True:
                fn = self.q.get_nowait()
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    self.report_callback_exception(*sys.exc_info())
        except queue.Empty:
            pass
        try:
            self.after(60, self._poll)
        except tk.TclError:        # 終わる途中
            pass

    # ---------- 動いている処理・中止・終了 ----------
    def _job_start(self, name, work):
        """中止できる処理を、作業スレッドで始める。"""
        job = Job()

        def run_():
            job.use()
            work()
        th = threading.Thread(target=run_, daemon=True, name=name)
        self._jobs[name] = (job, th)
        th.start()
        return job

    def _job_cancel(self, name):
        j = self._jobs.get(name)
        if j and j[1].is_alive():
            threading.Thread(target=j[0].cancel, daemon=True).start()
            return True
        return False

    JOB_JA = {"render": "合成", "clip": "切り出し", "find": "録画から探す", "auto": "自動合わせ"}

    def _ok_to_quit(self, what="終了"):
        """動いている処理があれば、止めてよいか確かめる。"""
        on = [self.JOB_JA[k] for k, (_j, th) in self._jobs.items() if k in self.JOB_JA and th.is_alive()]
        return not on or messagebox.askyesno(f"{what}の確認", f"「{'」「'.join(on)}」の途中です。中止して{what}しますか?\n(書きかけのファイルは消します)")

    def _shutdown(self):
        """動いている ffmpeg を止め、書きかけのファイルが片づくのを少しだけ待つ(ffmpeg だけが裏で動き続けないように)。"""
        self._find_stop_ev.set()
        for job, _th in self._jobs.values():
            job.cancel()
        cancel_all()
        end = time.time() + 6
        for _job, th in self._jobs.values():
            th.join(max(0.0, end - time.time()))

    def _on_close(self):
        if self._ok_to_quit():
            self._shutdown()
            self.destroy()

    def _browse(self, var):
        p = filedialog.askopenfilename(title="ファイルを選択", filetypes=MEDIA_TYPES)
        if p:
            var.set(p)

    def pick_out(self):
        p = filedialog.asksaveasfilename(defaultextension=".mkv", filetypes=[("MKV", "*.mkv"), ("MP4", "*.mp4"), ("すべて", "*.*")])
        if p:
            self.out_path.set(p)

    def set_active(self, k):
        self.active = k
        for kk, t in self.tr.items():
            t.config(highlightbackground="#ffcc00" if kk == k else "#444", highlightthickness=2 if kk == k else 1)

    # ---------- 読み込み ----------
    def load_media(self):
        en, jp = self.en_var.get().strip(), self.jp_var.get().strip()
        if not en or not jp:
            messagebox.showwarning("入力不足", "英語版映像と日本語録画を指定してください")
            return
        self._drop_auto()
        self.say("音声を読み込み中…(長い録画は少し時間がかかります)")
        self.auto_msg.config(text="ファイルを読み込んでいます…(長い録画は少し時間がかかります)", fg="#333")
        self.pbar.config(value=0)
        self._busy(True, "load")
        ast, ch = self._ast_want(), self._ch_want()  # Tk変数はメインスレッドで読む
        # 読み込みの通し番号。ファイルを続けて入れ替えると読み込みが2つ同時に走り、古いほうがあとから終わって、
        # 画面の表示は新しいファイルなのに中身は古いファイル、という食い違いが起きる。いちばん新しい読み込みの結果だけを使う
        self._load_id = tok = getattr(self, "_load_id", 0) + 1

        def work():
            try:
                m = {"en": Media(en, 0), "jp": Media(jp, ast, ch=ch)}
                m["jp"].lr_note = lr_note(m["jp"])      # 二か国語音声かもしれないとき、知らせる(調べるだけ)
            except Exception as ex:  # noqa: BLE001
                err = getattr(ex, "stderr", b"") or b""
                msg = f"{ex}\n{err.decode(errors='ignore')[-500:] if isinstance(err, bytes) else err}"
                self.q.put(lambda: tok == self._load_id and (
                    self.say("読み込み失敗"), self.auto_msg.config(text="⚠ 読み込めませんでした", fg="#b33"),
                    messagebox.showerror("読み込みエラー", msg), self._busy(False, "load")))
                return
            self.q.put(lambda: self._loaded(m) if tok == self._load_id else None)
        threading.Thread(target=work, daemon=True).start()

    def _stale_media(self):
        """読み込んである中身が、いま画面で選んでいるもの(ファイル・音声の番号・左右の選択)と違うか。"""
        m = self.media
        if not all(m.values()):
            return False
        same = lambda a, b: os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))  # noqa: E731
        jp = m["jp"]
        ast = min(self._ast_want(), len(audio_streams(jp.info)) - 1)
        ch = self._ch_want() if channel_pan(jp.info, ast, self._ch_want()) else ""
        return not (same(m["en"].path, self.en_var.get().strip()) and same(jp.path, self.jp_var.get().strip())
                    and ast == jp.astream and ch == jp.ch)

    def _loaded(self, m):
        self.media = m
        self.items, self.auto_flags = [], None      # 前のファイルの結果は残さない
        self._speed_resolved = ""
        keep, self._proj_items = getattr(self, "_proj_items", None), None
        if keep:        # 設定ファイルを開いて読み込んだとき: その設定の「指定の一覧」を使う(同じファイルのときだけ)
            same = lambda a, b: os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))  # noqa: E731
            if same(m["en"].path, keep[1]) and same(m["jp"].path, keep[2]):
                self.items = keep[0]
                if len(keep) > 3:                   # 左右の選択だけを変えたとき: 速さの判定と、一致度の表示も残す
                    self._speed_resolved, self.auto_flags = keep[3], keep[4]
        self.reset_history()                        # 前のファイルの区間が、Ctrl+Z で戻ってこないように
        for k in ("en", "jp"):
            t = self.tr[k]
            t.media = m[k]
            t.vs, t.vspan = min(0, m[k].a_origin), min(60.0, max(m[k].end, 10))
            t.cursor = 0.0
        # 保存先の名前は日本語の録画に合わせる(自分で決めた保存先は、そのまま残す)
        cur = self.out_path.get()
        if not cur or cur == getattr(self, "_auto_out", None):
            pe, pj = Path(self.en_var.get()), Path(self.jp_var.get())
            out = pe.with_name(pj.stem + ".mkv")
            if out == pj or out == pe:   # 元の録画を上書きしないように
                out = pe.with_name(pj.stem + "_jpdub.mkv")
            self._auto_out = str(out)
            self.out_path.set(self._auto_out)
        self._busy(False, "load")
        self.rebuild()
        self.say(f"読み込み完了  EN {m['en'].fps:.3f}fps / JP {m['jp'].fps:.3f}fps")
        self.set_active("en")
        self.refresh()
        for k in ("en", "jp"):
            self.update_preview(k)
        if getattr(self, "_auto_after_load", False):
            self._auto_after_load = False
            self.run_auto()
        else:
            self.pbar.config(value=0)
            note = getattr(m["jp"], "lr_note", "")
            self.auto_msg.config(text="読み込みました。「自動で合わせる」を押すと、自動で合わせます。\n(手動で合わせる場合は「手動調整」タブへ)"
                                 + ("\n" + note if note else ""), fg="#8a5a00" if note else "#333")
            self._speed_hint()
            if note:
                self.say("⚠ 日本語の録画は、二か国語音声かもしれません(左右で音が大きく違います)")

    # ---------- カーソル ----------
    def fps(self, k):
        m = self.media[k]
        return m.fps if m else 30.0

    def set_cursor(self, k, t, scroll=False):
        tr = self.tr[k]
        tr.cursor = t
        if scroll:
            tr.ensure_visible(t)
        tr.redraw()
        self.ent[k].set(tc(t))
        self.fr_lbl[k].config(text=f"f {round(t * self.fps(k))}")
        self.schedule_preview(k)

    def entry_apply(self, k):
        try:
            self.set_cursor(k, parse_tc(self.ent[k].get(), self.fps(k)), scroll=True)
            self.tr[k].focus_set()      # 続けて ←→ や Space が使えるように、波形のほうへ移る
        except ValueError:
            self.say("時刻の書き方が違います (例 00:01:02.500 / 125.5 / 3000f)")

    def step(self, k, frames=0, seconds=0.0):
        t = self.tr[k].cursor
        fps = self.fps(k)
        t = round(t * fps) / fps + frames / fps + seconds
        self.set_cursor(k, t, scroll=True)

    def _key(self, ev):
        w = self.focus_get()
        if isinstance(w, (tk.Entry, ttk.Entry, tk.Text, ttk.Spinbox, ttk.Combobox)):
            return
        ks = ev.keysym.lower() if len(ev.keysym) == 1 else ev.keysym
        k = self.active
        tab = self.nb.select()
        if tab != str(self.manual):
            # ほかのタブでは、見えない所で指定やカーソルが変わらないように、効くキーをしぼる(かんたんタブの再生と試聴だけ)
            if ks == "Tab":
                nx = ev.widget.tk_focusNext() if hasattr(ev.widget, "tk_focusNext") else None
                if nx:
                    nx.focus_set()
                return "break"
            if not (tab == str(self.easy) and ks in ("space", "p")):
                return
        if ks in ("s", "a", "p") and ev.state & 0x4:      # Ctrl+A などは、ここでは扱わない
            return
        # Alt が押されているか。Windows では 0x20000。0x8 は、Windows では NumLock(X11 では Alt)なので、Windows では見ない
        # (見ると、NumLock がオンのあいだ、←→ がいつも「線を動かす」になってしまう)
        alt = bool(ev.state & (0x20000 if sys.platform == "win32" else 0x8))
        if ks in ("Left", "Right") and (alt or w is getattr(self, "itree", None)) and self.nudge_target() is not None:
            d = -1 if ks == "Left" else 1    # 選んでいる『同じ場面』の線を、少しだけ動かす
            fps = self.fps(k)
            self.nudge(d * (0.1 if ev.state & 0x1 else 10 / fps if ev.state & 0x4 else 1 / fps))
            return "break"
        if isinstance(w, ttk.Treeview) and ks in ("Up", "Down", "Left", "Right"):
            return  # 一覧の操作中は矢印キーを一覧に任せる
        if ks == "Escape" and getattr(self, "_drag0", None):
            self.drag_cancel()
            return "break"
        if ks in ("Left", "Right"):
            d = -1 if ks == "Left" else 1
            if ev.state & 0x1:
                self.step(k, seconds=d * 1.0)
            elif ev.state & 0x4:
                self.step(k, frames=d * 10)
            else:
                self.step(k, frames=d)
        elif ks == "Up":
            self.zoom_key(0.7)
        elif ks == "Down":
            self.zoom_key(1 / 0.7)
        elif ks == "Home":
            self.fit_all()
        elif ks == "s":
            self.add_point()
        elif ks == "a":
            self.auto_snap()
        elif ks == "p":
            self.play_join()
        elif ks == "Escape":
            self.clear_ranges()
        elif ks == "space":
            self.play(k)
        elif ks == "Tab":
            self.set_active("jp" if k == "en" else "en")
            self.nudge_hint()
        return "break"

    # ---------- 拡大縮小 (Reaper風) ----------
    def zoom(self, k, f, anchor):
        """k のトラックを anchor の時刻を中心に拡大縮小。もう片方も同じ縮尺にして、カーソルの位置をそろえる。"""
        tr = self.tr[k]
        tr.zoom_by(f, anchor)
        o = self.tr["jp" if k == "en" else "en"]
        if o.media:
            frac = min(max((o.cursor - o.vs) / o.vspan, 0.1), 0.9) if o.vspan else 0.5
            o.vspan = tr.vspan
            o.vs = o.cursor - frac * o.vspan
            o.redraw()
        tr.redraw()

    def zoom_key(self, f):
        k = self.active
        self.zoom(k, f, self.tr[k].cursor)

    def fit_all(self):
        for k, t in self.tr.items():
            m = self.media[k]
            if m:
                t.vs = min(0.0, m.a_origin)
                t.vspan = max(m.end - t.vs, 1.0)
                t.redraw()

    # ---------- プレビュー / 再生 ----------
    def schedule_preview(self, k):
        if self.pv_job.get(k):
            self.after_cancel(self.pv_job[k])
        self.pv_job[k] = self.after(120, lambda: self.update_preview(k))

    def update_preview(self, k):
        m = self.media[k]
        if not m:
            return
        self.pv_token[k] += 1
        tok, t = self.pv_token[k], self.tr[k].cursor

        def work():
            png = m.frame_png(t)
            if tok == self.pv_token[k]:
                self.q.put(lambda: self._show_frame(k, png))
        threading.Thread(target=work, daemon=True).start()

    def _show_frame(self, k, png):
        if not png:
            self.pv[k].config(image="", text="(映像なし)")
            return
        img = tk.PhotoImage(data=base64.b64encode(png))
        self.pv_img[k] = img
        self.pv[k].config(image=img, text="", width=img.width(), height=img.height())

    def _stop_sound(self):
        """再生中(または再生の準備中)なら止めて True を返す。"""
        if os.name == "nt" and time.time() < getattr(self, "_sound_until", 0):
            import winsound
            winsound.PlaySound(None, winsound.SND_PURGE)
            self._sound_until = 0
        elif self.play_proc and self.play_proc.poll() is None:
            self.play_proc.terminate()
            self.play_proc = None
        elif getattr(self, "_playing", False):
            self._playing = False
        else:
            return False
        self.say("再生を止めました")
        return True

    def play_join(self, t=None, span=2.0):
        """出来上がりの音(合成したときに入る日本語の音)を、英語側のカーソルの前後2秒だけ再生する。
        線を動かしたあと・つなぎ目を、合成せずに耳で確かめるためのもの (もう一度押すと停止)。"""
        if self._stop_sound():
            return
        if not all(self.media.values()) or not self.segs:
            self.say("先に、自動で合わせるか、『同じ場面』を登録してください")
            return
        if t is None:
            t = self.tr["en"].cursor
        c0, c1 = max(0.0, t - span), min(self.media["en"].end, t + span)
        if c1 - c0 < 0.2:
            return
        proj = self.project_dict()
        wav = str(Path(tempfile.gettempdir()) / "syncdub_play_join.wav")
        self.say(f"出来上がりの音を作っています… ({tc(c0)[3:]} 〜 {tc(c1)[3:]})")
        self._playing = True

        def work():
            try:
                render_preview(proj, c0, c1, wav)
                ok, err = True, ""
            except Exception as ex:  # noqa: BLE001
                ok, err = False, str(getattr(ex, "stderr", "") or ex)[-80:]
            self.q.put(lambda: (self._play_ready(ok, wav, err, c1 - c0 + 0.3),
                                self.say(f"出来上がりの音を再生中… 英語版の {tc(c0)[3:]} 〜 {tc(c1)[3:]} (P でもう一度 / 再生中に押すと止まります)") if ok else None))
        threading.Thread(target=work, daemon=True).start()

    def play(self, k):
        """カーソル位置から約20秒の音を再生 (もう一度押すと停止)。"""
        if self._stop_sound():
            return
        m = self.media[k]
        if not m:
            return
        t = max(0.0, self.tr[k].cursor + m.voff)
        self.say("再生中… (もう一度押すと止まります)")
        wav = str(Path(tempfile.gettempdir()) / f"syncdub_play_{k}.wav")
        self._playing = True

        def work():
            try:
                run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.3f}", "-t", "20", "-i", m.path,
                     "-map", f"0:a:{m.astream}", "-vn", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le",
                     *(["-af", m.pan] if m.pan else []), wav, *keep_streams(m.path)],
                    timeout=60, stdin=subprocess.DEVNULL)
                ok, err = True, ""
            except Exception as ex:  # noqa: BLE001
                ok, err = False, str(getattr(ex, "stderr", "") or ex)[-80:]
            self.q.put(lambda: self._play_ready(ok, wav, err))
        threading.Thread(target=work, daemon=True).start()

    def _play_ready(self, ok, wav, err, dur=20.0):
        """再生用の音ができたあと、メインスレッドで再生を始める (別スレッドからの再生で固まるのを避ける)。"""
        playing, self._playing = self._playing, False
        if not playing:
            return  # 準備中にもう一度押された = 取り消し
        if not ok:
            self.say(f"再生用の音を作れませんでした: {err}")
            return
        try:
            if os.name == "nt":
                import winsound
                self._sound_until = time.time() + dur
                winsound.PlaySound(wav, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            else:
                self.play_proc = subprocess.Popen(["ffplay", "-v", "quiet", "-nodisp", "-autoexit", wav], **NOWIN)
        except Exception as ex:  # noqa: BLE001
            self.say(f"再生できませんでした: {ex}")

    # ---------- 指定 (同じ場面 / CM / 暗転・長さ違い / カット) ----------
    KIND_JA = {"pt": "同じ場面", "cm": "CM", "dim": "暗転・長さ違い", "cut": "カット"}

    def on_range(self, k):
        """波形をドラッグして範囲を選んだとき。"""
        self.set_active(k)
        self.update_sel_label()

    def update_sel_label(self):
        parts = []
        for k, name in (("en", "英語"), ("jp", "日本語")):
            r = self.tr[k].selr
            if r:
                parts.append(f"{name} {tc(r[0])[3:]} 〜 {tc(r[1])[3:]} ({r[1] - r[0]:.2f}秒)")
            self.tr[k].redraw()
        self.sel_lbl.config(text="選択中の範囲: " + (" / ".join(parts) if parts else "なし"))

    def clear_ranges(self):
        for t in self.tr.values():
            t.selr = None
            t.redraw()
        self.update_sel_label()

    def _unfocus(self):
        try:
            self.tr[self.active].focus_set()
        except Exception:  # noqa: BLE001
            pass

    # ---------- 波形の上で、境目をつまんで動かす ----------
    LINK = 0.03   # これより近い端どうしは「同じ境目」として一緒に動かす

    def _linked(self, items, pt):
        """『同じ場面』の点 pt に、終わりがくっついているカット・CM(= 区間の境目を作っている組)。"""
        cuts = [i for i in items if i["k"] == "cut" and abs(i["en1"] - pt["en"]) < self.LINK]
        cms = [i for i in items if i["k"] == "cm" and abs(i["jp1"] - pt["jp"]) < self.LINK]
        return cuts, cms

    def drag_handles(self, k):
        """波形 k (en / jp) の上で、つまんで動かせる境目の一覧 [(時刻, つまみ)]。
        つまみ = ("pt", 番号) / ("edge", 番号, 項目名)"""
        out = []
        pts = [i for i in self.items if i["k"] == "pt"]
        for n, it in enumerate(self.items):
            kind = it["k"]
            if kind == "pt":
                out.append((it[k], ("pt", n)))
            elif kind == "dim":
                out += [(it[k + "0"], ("edge", n, k + "0")), (it[k + "1"], ("edge", n, k + "1"))]
            elif (kind == "cut" and k == "en") or (kind == "cm" and k == "jp"):
                # 終わりが『同じ場面』の点にくっついている(自動でできた境目)ときは、点のほうをつまんで動かす
                if not any(abs(it[k + "1"] - p[k]) < self.LINK for p in pts):
                    out += [(it[k + "0"], ("edge", n, k + "0")), (it[k + "1"], ("edge", n, k + "1"))]
        return out

    def drag_hint(self, h):
        if h[0] == "pt":
            return "ドラッグ: この線だけ動かす(合わせる位置を直す) / Shift+ドラッグ: 上下の線を一緒に動かす(区間の境目だけ動かす) / ダブルクリック: 数字で直す / 右クリック: メニュー"
        return "ドラッグ: この範囲の端を動かす / ダブルクリック: 数字で直す / 右クリック: メニュー"

    # ---------- 波形の上の右クリックメニュー ----------
    def _pair_of(self, it):
        """CM(またはカット)と同じ境目にある、相方のカット(またはCM)。自動合わせは、見つからなかった場面を
        「英語側のカット + 日本語側のCM」の組にすることがある。"""
        for p in (i for i in self.items if i["k"] == "pt"):
            cuts, cms = self._linked(self.items, p)
            if any(c is it for c in cuts + cms):
                return [c for c in (cms if it["k"] == "cut" else cuts)]
        return []

    def track_menu(self, k, t, h, x_root, y_root):
        n = h[1] if h else None
        if n is None:      # 線の上でなければ、その時刻にかかっている範囲(CM・カット・暗転)
            for q, it in enumerate(self.items):
                a, b = (("en0", "en1") if k == "en" else ("jp0", "jp1"))
                if a in it and min(it[a], it[b]) <= t <= max(it[a], it[b]):
                    n = q
                    break
        mnu = tk.Menu(self, tearoff=0)
        if n is not None:
            it = self.items[n]
            self.select_item(n)
            kind = it["k"]

            def remove(extra=()):
                ids = {id(it)} | {id(x) for x in extra}
                self.items = [i for i in self.items if id(i) not in ids]
                self.auto_flags = None
                self.rebuild()
                msg = f"{self.KIND_JA[kind]}の指定を消しました (Ctrl+Z で元に戻せます)"
                if self.warns:
                    msg += "。前後のつながりを確かめてください"
                self.say(msg)
            if kind == "cm":
                pair = self._pair_of(it)
                mnu.add_command(label="CMではない (この範囲も使う)" + ("  ※英語側のカットも一緒に消します" if pair else ""),
                                command=lambda: remove(pair))
            elif kind == "cut":
                pair = self._pair_of(it)
                mnu.add_command(label="カットではない (ここにも日本語の音を入れる)" + ("  ※日本語側のCMも一緒に消します" if pair else ""),
                                command=lambda: remove(pair))
                eng = it.get("audio") == "english"

                def toggle():
                    it["audio"] = "silence" if eng else "english"
                    self.auto_flags = None
                    self.rebuild()
                mnu.add_command(label="この範囲の音声: 無音にする" if eng else "この範囲の音声: 英語版の音声を流す", command=toggle)
            elif kind == "pt":
                mnu.add_command(label="この『同じ場面』の点を消す", command=remove)
            else:
                mnu.add_command(label="この「暗転・長さ違い」の指定を消す", command=remove)
            mnu.add_command(label="数字で直す…", command=self.edit_item)
            mnu.add_separator()
        tr = self.tr[k]
        if all(self.media.values()):
            o = "日本語" if k == "en" else "英語"

            def add_here():
                self.set_cursor(k, t)
                self.add_point()
            mnu.add_command(label=f"ここに『同じ場面』を追加 ({o}側は赤いカーソルの位置)", command=add_here)
        t_en = self.items[n]["en"] if n is not None and self.items[n]["k"] == "pt" else (t if k == "en" else None)
        if t_en is not None and self.segs:
            mnu.add_command(label="この前後2秒を試聴 (出来上がりの音)", command=lambda: self.play_join(t_en))
        mnu.add_command(label="ここを拡大", command=lambda: self.zoom(k, 0.4, t))
        mnu.add_command(label="全体を表示", command=self.fit_all)
        mnu.add_command(label="ここに赤いカーソルを置く", command=lambda: self.set_cursor(k, t))
        if tr.selr:
            mnu.add_command(label="範囲の選択を解除", command=lambda: (setattr(tr, "selr", None), tr.redraw()))
        try:
            mnu.tk_popup(x_root, y_root)
        finally:
            mnu.grab_release()

    def select_item(self, n):
        try:
            self.itree.selection_set(str(n))
            self.itree.see(str(n))
        except tk.TclError:
            pass

    def _drag_apply(self, base, k, h, d, solo):
        """base(動かす前の指定)に、つまみ h を d 秒動かした結果を返す。成り立たない形(範囲が裏返るなど)なら None。"""
        import copy
        items = copy.deepcopy(base)
        it = items[h[1]]
        if h[0] == "edge":
            it[h[2]] += d
        else:
            cuts, cms = self._linked(items, it)
            if not solo:        # 境目を動かす: 英語側も日本語側も同じだけ動かす(時間差は変えない)
                first_en = min(i["en"] for i in items if i["k"] == "pt")
                first_jp = min(i["jp"] for i in items if i["k"] == "pt")
                for c in cuts:
                    if c["en0"] > first_en - self.LINK:   # 前に区間があるカットは、始まりも一緒に動かす(前の区間の終わりが動く)
                        c["en0"] += d
                    c["en1"] += d
                for c in cms:
                    if c["jp0"] > first_jp - self.LINK:
                        c["jp0"] += d
                    c["jp1"] += d
                it["en"] += d
                it["jp"] += d
            else:
                # こちら側だけ動かす = この点から始まる区間の時間差を変える(音のずれを直す)。
                # 区間の終わり(次の境目)も、伸び縮みが起きないように合わせて動かす
                later = sorted((i for i in items if i["k"] == "pt" and i["en"] > it["en"] + 1e-6), key=lambda i: i["en"])
                n_cuts, n_cms = self._linked(items, later[0]) if later else ([], [])
                if k == "jp":     # 日本語側: 直前のCMの終わりがついてくる
                    for c in cms:
                        c["jp1"] += d
                    it["jp"] += d
                    for c in n_cms:           # 次がCM: 使う日本語の終わりが、同じだけ動く
                        c["jp0"] += d
                    if not n_cms:
                        for c in n_cuts:      # 次が「英語だけ長い所」: 日本語の終わりは次の区間で決まっているので、英語側の終わりを動かす
                            c["en0"] -= d
                else:             # 英語側: 直前のカットの終わりと、CMの始まり(前の区間の終わり)がついてくる
                    for c in cuts:
                        c["en1"] += d
                    for c in cms:
                        c["jp0"] += d
                    it["en"] += d
                    for c in n_cms:
                        c["jp0"] -= d
                    if not n_cms:
                        for c in n_cuts:
                            c["en0"] += d
        m = self.media
        lim = {"en": (min(0.0, m["en"].a_origin), m["en"].end), "jp": (min(0.0, m["jp"].a_origin), m["jp"].end)} if all(m.values()) else None
        for i, i0 in zip(items, base):
            for a, b in (("en0", "en1"), ("jp0", "jp1")):
                # 範囲を0.02秒より短くはしない(はじめからそれより短い範囲は、そのままならよい)
                if a in i and i[b] - i[a] < min(0.02, i0[b] - i0[a]) - 1e-9:
                    return None
            if lim:
                for key, kk in (("en", "en"), ("jp", "jp"), ("en0", "en"), ("en1", "en"), ("jp0", "jp"), ("jp1", "jp")):
                    if key in i and not (lim[kk][0] - 1e-6 <= i[key] <= lim[kk][1] + 1e-6):
                        return None
        pts = sorted((i for i in items if i["k"] == "pt"), key=lambda i: i["en"])
        if any(b["en"] - a["en"] < 0.05 or b["jp"] - a["jp"] < 0.0 for a, b in zip(pts, pts[1:])):
            return None        # 『同じ場面』の点の順番が入れ替わる所までは動かさない
        return items

    def drag_begin(self, h):
        import copy
        self.select_item(h[1])
        self._drag0 = (copy.deepcopy(self.items), self._last)
        self._drag_pending = None

    def drag_move(self, k, h, d, solo):
        self._drag_args = (k, h, d, solo)
        if self._drag_pending is None:          # マウスの動きが続いても、描き直しは1回にまとめる
            self._drag_pending = self.after_idle(self._drag_flush)

    def _drag_flush(self):
        self._drag_pending = None
        if not getattr(self, "_drag0", None):
            return
        k, h, d, solo = self._drag_args
        new = self._drag_apply(self._drag0[0], k, h, d, solo)
        if new is None:
            return                               # それ以上は動かせない → 直前の位置のまま
        self.items = new
        it = new[h[1]]
        t_now = it[k] if h[0] == "pt" else it[h[2]]
        what = ("この線を" if solo else "上下一緒に") if h[0] == "pt" else "端を"
        note = f"{what} {d:+.2f}秒"
        if h[0] == "pt" and solo:        # この線から始まる区間の時間差(日本語 − 英語)がどう変わるか
            b0 = self._drag0[0][h[1]]
            note += f"  (時間差 {b0['jp'] - b0['en']:+.2f} → {it['jp'] - it['en']:+.2f}秒)"
        for kk, tr in self.tr.items():
            tr.drag_note = (t_now, note) if kk == k else None
        m = self.media
        if all(m.values()):
            self.segs, self.extra_segs, self.warns = build_from_items(
                self.items, (min(0.0, m["en"].a_origin), m["en"].end), (min(0.0, m["jp"].a_origin), m["jp"].end),
                SPEED_MODES[self.speed_key()][1])
        # 赤いカーソルを境目に合わせる(下のプレビュー画面で、境目の場面を見ながら動かせる)
        moved = {"en": it["en"], "jp": it["jp"]} if h[0] == "pt" else {k: t_now}
        for kk, t in moved.items():
            self.tr[kk].cursor = t
        # 動かしている最中は、波形はそのままにして、帯と線だけを描き直す(一覧の作り直しは、離したときに1回だけ)
        self._refresh_tracks(fast=True)
        for kk in moved:
            self.schedule_preview(kk)
        self.status.config(text=f"{note} 動かしています (離すと決まります。Esc で取り消し)")

    def drag_end(self, k, h, moved):
        if getattr(self, "_drag_pending", None) is not None:
            self.after_cancel(self._drag_pending)
            self._drag_flush()
        base = getattr(self, "_drag0", None)
        self._drag0 = None
        for tr in self.tr.values():
            tr.drag_note = None
        if not base:
            return
        if not moved or self.items == base[0]:
            self.items = base[0]
            self.refresh()
            self.select_item(h[1])
            return
        snap = ""
        args = getattr(self, "_drag_args", None)
        if h[0] == "pt" and args and args[1] == h and args[3] and self.refine_v.get() and all(self.media.values()):
            snap = self._drag_snap(base[0], k, h)
        self._last = base[1]                     # 元に戻す(Ctrl+Z)で、動かす前に戻れるようにする(音での微調整も込みで1回)
        self.auto_flags = None
        self.rebuild()
        self.select_item(h[1])
        it = self.items[h[1]]
        for kk in (("en", "jp") if h[0] == "pt" else (k,)):      # 時刻の表示欄も、動かした先に合わせる
            self.set_cursor(kk, it[kk] if h[0] == "pt" else it[h[2]])
        self.say("線を動かしました" + snap + " (Ctrl+Z で元に戻せます)")

    def _drag_snap(self, base, k, h):
        """こちら側だけ動かして離したとき、動かした側を音で微調整する(±0.3秒の中で、はっきり合う所があるときだけ)。
        戻り値はステータスに足す文字。"""
        it = self.items[h[1]]
        o = "jp" if k == "en" else "en"
        try:
            q = SPEED_MODES[self.speed_key()][1]        # 速さの違う版(PAL版)のときは、動かした側を、相手と同じ速さに読みかえて比べる
            r = xcorr_find(self.media[o], it[o], self.media[k], it[k], 2.0, 0.3, rate=q if k == "jp" else 1.0 / q)
        except Exception:
            r = None
        # 探す幅が ±0.3秒と狭いので、突出度は当てにならない(正しい位置でも 3 前後)。相関の高さだけで決める
        if not (r and r[1] >= 0.35):
            return "。音では寄せられませんでした(無音・声だけの場面など)"
        dd = r[0] - it[k]
        if abs(dd) < 0.002:
            return "。音とも合っています"
        new = self._drag_apply(base, k, h, it[k] - base[h[1]][k] + dd, True)
        if new is None:
            return "。音では寄せられませんでした"
        self.items = new
        return f"。音で {dd:+.2f}秒 寄せました"

    def drag_cancel(self):
        """動かしている最中の Esc: 動かす前に戻してやめる。"""
        if getattr(self, "_drag_pending", None) is not None:
            self.after_cancel(self._drag_pending)
            self._drag_pending = None
        base, self._drag0 = self._drag0, None
        for tr in self.tr.values():
            tr.drag_note = None
            tr._grab = None
        self.items = base[0]
        self.refresh()
        self.say("動かすのをやめました")

    # ---------- 選んでいる『同じ場面』の線を、キーで少しずつ動かす ----------
    def nudge_target(self):
        if len(self.itree.selection()) != 1 or not all(self.media.values()):
            return None
        n = self.item_idx()
        return n if n is not None and n < len(self.items) and self.items[n]["k"] == "pt" else None

    def nudge_hint(self, _ev=None):
        """一覧で『同じ場面』を選んでいるとき、←→ でどちら側の線が動くかを知らせる。"""
        if self.nudge_target() is None or self.focus_get() is not self.itree:
            return
        side, other = ("英語", "日本語") if self.active == "en" else ("日本語", "英語")
        self.say(f"←→ で、{side}側の線を1コマ動かせます (Shift: 0.1秒 / Tab: {other}側に切り替え)。動く側は、黄色い枠の波形です")

    def nudge(self, d):
        import copy, time
        n, k = self.nudge_target(), self.active
        h = ("pt", n)
        now = time.time()
        g = getattr(self, "_nudge", None)
        # 同じ線・同じ側を2秒以内に続けて動かしたら、Ctrl+Z では1回分として戻る
        cont = bool(g and g["key"] == (n, k) and now - g["t"] < 2.0 and g["after"] == self.items)
        if not cont:
            g = {"key": (n, k), "base": copy.deepcopy(self.items), "d": 0.0}
        new = self._drag_apply(g["base"], k, h, g["d"] + d, True)
        if new is None:
            self.say("これ以上は動かせません")
            return
        g["d"] += d
        self.items = new
        self.auto_flags = None
        self.rebuild(track=not cont)
        g["after"], g["t"] = copy.deepcopy(self.items), now
        self._nudge = g
        self.select_item(n)
        try:
            self.itree.focus(str(n))
        except tk.TclError:
            pass
        it, b0 = self.items[n], g["base"][n]
        self.tr[k].cursor = it[k]
        self.set_cursor(k, it[k])
        side = "英語" if k == "en" else "日本語"
        self.say(f"{side}側の線を {g['d']:+.3f}秒  (時間差 {b0['jp'] - b0['en']:+.2f} → {it['jp'] - it['en']:+.2f}秒)  Tab で動かす側を切り替え")

    def add_point(self):
        if not all(self.media.values()):
            self.say("先に映像と録画を読み込んでください")
            return
        te, tj = self.tr["en"].cursor, self.tr["jp"].cursor
        if self.refine_v.get():
            r = xcorr_find(self.media["en"], te, self.media["jp"], tj, 2.0, 0.3, rate=SPEED_MODES[self.speed_key()][1])
            if r and r[2] > 8:
                tj = r[0]
                self.set_cursor("jp", tj)
        if any(i["k"] == "pt" and abs(i["en"] - te) < 0.02 and abs(i["jp"] - tj) < 0.02 for i in self.items):
            self.say("同じ場所はすでに登録されています")
            return
        self.items.append({"k": "pt", "en": te, "jp": tj, "note": ""})
        self.auto_flags = None
        self.rebuild()
        self.say(f"『同じ場面』を登録: 英語 {tc(te)[3:]} = 日本語 {tc(tj)[3:]}")

    def _need(self, k, what):
        r = self.tr[k].selr
        if not r:
            self.say(f"先に{what}の波形をドラッグして範囲を選んでください")
        return r

    def add_cm(self):
        r = self._need("jp", "日本語(下)")
        if not r:
            return
        self.items.append({"k": "cm", "jp0": r[0], "jp1": r[1]})
        self.after_add("日本語の選択範囲を CM にしました")

    def add_cut(self):
        r = self._need("en", "英語(上)")
        if not r:
            return
        ans = self.ask_choice("カットされた場面の音声",
                              "この範囲は日本語版でカットされています。\nこの間の音声はどうしますか?",
                              [("silence", "無音にする"), ("english", "英語版の音声をそのまま使う")])
        if not ans:
            return
        self.items.append({"k": "cut", "en0": r[0], "en1": r[1], "audio": ans})
        self.after_add("英語の選択範囲を カット にしました")

    def add_dim(self):
        re_, rj = self.tr["en"].selr, self.tr["jp"].selr
        if not (re_ and rj):
            self.say("英語(上)と日本語(下)の両方で、同じ場面の範囲をドラッグして選んでください")
            return
        ans = self.ask_choice("長さの違いの扱い",
                              f"英語 {re_[1] - re_[0]:.2f}秒 ↔ 日本語 {rj[1] - rj[0]:.2f}秒\n長さが違う分はどうしますか?",
                              [("stretch", "音の速さを少し変えて合わせる"), ("pad", "足りない所は無音で埋める"),
                               ("trim", "余った所は切る")])
        if not ans:
            return
        self.items.append({"k": "dim", "en0": re_[0], "en1": re_[1], "jp0": rj[0], "jp1": rj[1], "fit": ans})
        self.after_add("長さが違う場面を登録しました")

    def after_add(self, msg):
        self.auto_flags = None
        self.clear_ranges()
        self.rebuild()
        self.say(msg)

    def ask_choice(self, title, text, choices):
        d = tk.Toplevel(self)
        d.title(title)
        d.transient(self)
        d.grab_set()
        tk.Label(d, text=text, justify="left").pack(padx=12, pady=8)
        res = {"v": None}
        for val, lab in choices:
            ttk.Button(d, text=lab, width=34, command=lambda v=val: (res.__setitem__("v", v), d.destroy())).pack(padx=12, pady=2)
        ttk.Button(d, text="キャンセル", command=d.destroy).pack(pady=8)
        self.wait_window(d)
        return res["v"]

    # ---------- 指定 → 区間 ----------
    def reset_history(self):
        """元に戻す・やり直すの履歴を空にして、いまの状態を出発点にする。
        ファイルを読み込んだとき・設定ファイルを開いたとき・何もない所に自動合わせの結果が入ったときに呼ぶ
        (前のファイルの区間や、空の状態が、Ctrl+Z で戻ってこないように)。"""
        import copy
        self.undo_st.clear()
        self.redo_st.clear()
        self._last = copy.deepcopy(self.items)
        self._last_flags = self.auto_flags

    def rebuild(self, track=True):
        import copy
        if track and self.items != self._last:
            # 「要確認」の情報も一緒に取っておく(手で直すと消えるが、元に戻したら、区間と一緒に戻るように)
            self.undo_st.append((self._last, self._last_flags))
            del self.undo_st[:-100]
            self.redo_st.clear()
        self._last = copy.deepcopy(self.items)
        self._last_flags = self.auto_flags
        m = self.media
        if all(m.values()):
            en_rng = (min(0.0, m["en"].a_origin), m["en"].end)
            jp_rng = (min(0.0, m["jp"].a_origin), m["jp"].end)
        else:
            en_rng = jp_rng = (0.0, 1e6)
        if self.items and all(m.values()):
            self.segs, self.extra_segs, self.warns = build_from_items(self.items, en_rng, jp_rng, SPEED_MODES[self.speed_key()][1])
        else:
            self.segs, self.extra_segs, self.warns = [], [], []
        self.refresh()

    def refresh(self):
        # 一覧
        self.itree.delete(*self.itree.get_children())
        for i, it in enumerate(self.items):
            k = it["k"]
            if k == "pt":
                en, jp, note = tc(it["en"]), tc(it["jp"]), "この2つは同じ場面"
            elif k == "cm":
                en, jp, note = "—", f"{tc(it['jp0'])[3:]} 〜 {tc(it['jp1'])[3:]}", f"CM ({it['jp1'] - it['jp0']:.1f}秒) は使わない"
            elif k == "cut":
                au = "英語版の音声を使う" if it.get("audio") == "english" else "無音"
                en, jp, note = f"{tc(it['en0'])[3:]} 〜 {tc(it['en1'])[3:]}", "—", f"日本語版でカット ({it['en1'] - it['en0']:.1f}秒) / 音声: {au}"
            else:
                en = f"{tc(it['en0'])[3:]} 〜 {tc(it['en1'])[3:]}"
                jp = f"{tc(it['jp0'])[3:]} 〜 {tc(it['jp1'])[3:]}"
                note = (f"長さ違い: 英語 {it['en1'] - it['en0']:.2f}秒 ↔ 日本語 {it['jp1'] - it['jp0']:.2f}秒 "
                        f"({FIT_JA.get(it.get('fit'), '')})")
            self.itree.insert("", "end", iid=str(i), tags=(k,), values=(self.KIND_JA[k], en, jp, note))
        more = f"  (ほか {len(self.warns) - 1} 件)" if len(self.warns) > 1 else ""
        self.warn_lbl.config(text=("⚠ " + self.warns[0] + more) if self.warns else "")
        self._refresh_tracks()
        self.refresh_easy()

    def _refresh_tracks(self, fast=False):
        """波形の上の表示(帯・範囲・点)を、いまの指定と区間から作り直す。"""
        en_pts, jp_pts, n = [], [], 0
        for it in self.items:
            if it["k"] == "pt":
                n += 1
                en_pts.append((it["en"], str(n)))
                jp_pts.append((it["jp"], str(n)))
            elif it["k"] == "dim":
                n += 1
                en_pts += [(it["en0"], f"{n}a"), (it["en1"], f"{n}b")]
                jp_pts += [(it["jp0"], f"{n}a"), (it["jp1"], f"{n}b")]
        te, tj = self.tr["en"], self.tr["jp"]
        te.pts, tj.pts = en_pts, jp_pts
        te.marks = [(min(i["en0"], i["en1"]), max(i["en0"], i["en1"]), i["k"]) for i in self.items if i["k"] in ("cut", "dim")]
        tj.marks = [(min(i["jp0"], i["jp1"]), max(i["jp0"], i["jp1"]), i["k"]) for i in self.items if i["k"] in ("cm", "dim")]
        te.bands = [(s["en_start"], s["en_end"], i) for i, s in enumerate(self.segs)]
        tj.bands = [(s["jp_start"], s["jp_end"] if s["jp_end"] is not None else s["jp_start"] + s["en_end"] - s["en_start"], i)
                    for i, s in enumerate(self.segs)]
        lv = [self._seg_level(s)[1] for s in self.segs] if self.auto_flags is not None else []
        te.levels = [(a, b, lv[i]) for a, b, i in te.bands] if lv else []
        tj.levels = [(a, b, lv[i]) for a, b, i in tj.bands] if lv else []
        for t in self.tr.values():
            t.sel = None
            t.redraw(fast)

    def undo(self):
        if not self.undo_st:
            self.say("これ以上、元に戻せません")
            return
        self.redo_st.append((self._last, self._last_flags))
        self.items, self.auto_flags = self.undo_st.pop()
        self.rebuild(track=False)
        self.say("元に戻しました (Ctrl+Z) / やり直し: Ctrl+Y")

    def redo(self):
        if not self.redo_st:
            self.say("やり直す操作がありません")
            return
        self.undo_st.append((self._last, self._last_flags))
        self.items, self.auto_flags = self.redo_st.pop()
        self.rebuild(track=False)
        self.say("やり直しました (Ctrl+Y)")

    def item_idx(self):
        s = self.itree.selection()
        return int(s[0]) if s else None

    def on_item_select(self, _):
        if getattr(self, "_drag0", None):
            return                 # 境目を動かしている最中は、表示位置を勝手に動かさない
        if len(self.itree.selection()) != 1:
            return
        i = self.item_idx()
        if i is None or not self.media["en"]:
            return
        it = self.items[i]
        if it["k"] == "pt":
            self.set_cursor("en", it["en"], scroll=True)
            self.set_cursor("jp", it["jp"], scroll=True)
        elif it["k"] == "cm":
            self.set_cursor("jp", it["jp0"], scroll=True)
        elif it["k"] == "cut":
            self.set_cursor("en", it["en0"], scroll=True)
        else:
            self.set_cursor("en", it["en0"], scroll=True)
            self.set_cursor("jp", it["jp0"], scroll=True)

    def del_item(self):
        sel = sorted((int(x) for x in self.itree.selection()), reverse=True)
        if not sel:
            return
        for i in sel:
            del self.items[i]
        self.auto_flags = None
        self.rebuild()
        self.say(f"{len(sel)}件を削除しました (Ctrl+Z で元に戻せます)")

    def clear_items(self):
        if not self.items:
            return
        if not messagebox.askyesno("全部削除", f"指定 {len(self.items)} 件をすべて削除しますか?\n(Ctrl+Z で元に戻せます)"):
            return
        self.items = []
        self.auto_flags = None
        self.rebuild()

    def edit_item(self):
        i = self.item_idx()
        if i is None:
            return
        it = self.items[i]
        keys = {"pt": [("英語の時刻", "en", "en"), ("日本語の時刻", "jp", "jp")],
                "cm": [("CM 開始 (日本語)", "jp0", "jp"), ("CM 終了 (日本語)", "jp1", "jp")],
                "cut": [("カット 開始 (英語)", "en0", "en"), ("カット 終了 (英語)", "en1", "en")],
                "dim": [("英語 開始", "en0", "en"), ("英語 終了", "en1", "en"),
                        ("日本語 開始", "jp0", "jp"), ("日本語 終了", "jp1", "jp")]}[it["k"]]
        d = tk.Toplevel(self)
        d.title(f"{self.KIND_JA[it['k']]} を編集")
        d.transient(self)
        vs = {}
        for r, (lab, key, tk_) in enumerate(keys):
            ttk.Label(d, text=lab).grid(row=r, column=0, sticky="w", padx=6, pady=3)
            v = tk.StringVar(value=tc(it[key]))
            ent = ttk.Entry(d, textvariable=v, width=18)
            ent.grid(row=r, column=1, padx=6)
            if r == 0:
                first = ent
            vs[key] = (v, tk_)

        def ok(_ev=None):
            try:
                new = dict(it)
                for key, (v, tk_) in vs.items():
                    new[key] = parse_tc(v.get().strip(), self.fps(tk_))
            except ValueError as ex:
                messagebox.showerror("入力エラー", str(ex), parent=d)
                return
            for a_, b_, name in (("en0", "en1", "英語"), ("jp0", "jp1", "日本語")):
                if a_ in new and new[b_] - new[a_] < 0.02:
                    messagebox.showerror("入力エラー", f"{name}の終わりが、始まりより前(または同じ)になっています。", parent=d)
                    return
            d.destroy()
            if new == it:
                return
            self.items[i] = new
            self.auto_flags = None
            self.rebuild()
        bf = ttk.Frame(d)
        bf.grid(row=len(keys), column=0, columnspan=2, pady=8)
        ttk.Button(bf, text="OK", command=ok).pack(side="left", padx=4)
        ttk.Button(bf, text="キャンセル", command=d.destroy).pack(side="left", padx=4)
        d.bind("<Return>", ok)
        d.bind("<KP_Enter>", ok)
        d.bind("<Escape>", lambda e: d.destroy())
        # 開いているあいだは、本体を操作できないようにする(一覧の行が入れ替わると、別の行を書きかえてしまうため)
        d.grab_set()
        first.focus_set()
        first.select_range(0, "end")

    # ---------- 自動吸着 / 検証 ----------
    def _params(self):
        try:
            return float(self.win_v.get()), float(self.srch_v.get())
        except ValueError:
            return 8.0, 60.0

    def auto_snap(self):
        en, jp = self.media["en"], self.media["jp"]
        if not (en and jp):
            return
        win, srch = self._params()
        t_en, t_jp = self.tr["en"].cursor, self.tr["jp"].cursor
        off = 0.0
        rate = SPEED_MODES[self.speed_key()][1]
        self.say("解析中…")

        def work():
            r = xcorr_find(en, t_en - off, jp, t_jp - off, win, srch, rate=rate)
            if r:
                r = (r[0] + off, r[1], r[2])
            self.q.put(lambda: self._snap_done(r))
        threading.Thread(target=work, daemon=True).start()

    def _snap_done(self, r):
        if r is None:
            self.say("英語側のその位置が無音か範囲外で、解析できません")
            return
        t, c, z = r
        self.set_cursor("jp", t, scroll=True)
        quality = "良好" if z > 10 and c > 0.3 else "要確認" if z > 6 else "不確か (声だけの場面は合いにくい。BGM/効果音のある所で)"
        self.say(f"日本語側を {tc(t)} に吸着  相関 {c:.2f} / 突出度 {z:.1f}  → {quality}")

    # ---------- プロジェクト入出力 ----------
    def project_dict(self):
        segs = []
        for sg in self.segs:
            d = {"en_start": round(sg["en_start"], 4), "en_end": round(sg["en_end"], 4),
                 "jp_start": round(sg["jp_start"], 4), "fit": sg["fit"]}
            if sg["jp_end"] is not None:
                d["jp_end"] = round(sg["jp_end"], 4)
            segs.append(d)
        for e in self.extra_segs:
            segs.append({"type": "english", "en_start": round(e["en_start"], 4), "en_end": round(e["en_end"], 4)})
        segs.sort(key=lambda x: x["en_start"])
        d = {"en_video": self.en_var.get(), "jp_media": self.jp_var.get(),
             "jp_audio_stream": self.media["jp"].astream if self.media["jp"] else self._ast_want(),    # 合わせたときの音声(欄の数字ではなく)
             "output": self.out_path.get(),
             "keep_en_audio": True, "audio_codec": "aac", "audio_bitrate": "256k",
             "segments": segs, "items": self.items}
        ch = self.media["jp"].ch if self.media["jp"] else self._ch_want()
        if ch:
            d["jp_channel"] = ch
        if self.speed_key():
            d["speed"] = self.speed_key()
            if self.speed_key() == "jp_pal":     # PAL版の録画を元の速さに戻す: 回転数を変える方式(高さも一緒に戻る)
                d["jp_pitch"] = "follow"
        return d

    def save_project(self, ask=True):
        old_path = self.proj_path
        if ask or not self.proj_path:
            p = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("プロジェクト", "*.json")],
                                             initialfile=Path(self.proj_path).name if self.proj_path else "project.json")
            if not p:
                return None
            self.proj_path = p
        text = json.dumps(self.project_dict(), ensure_ascii=False, indent=1)
        try:
            json.loads(text)
            write_text_safely(self.proj_path, text)
        except (OSError, ValueError) as e:
            messagebox.showerror("syncdub", f"設定を保存できませんでした。\n{self.proj_path}\n\n{e}")
            self.proj_path = old_path
            return None
        self.say(f"保存: {self.proj_path}")
        return self.proj_path

    def open_project(self):
        p = filedialog.askopenfilename(filetypes=[("プロジェクト", "*.json")])
        if p:
            self.load_project(p)

    def load_project(self, p):
        try:
            d = json.loads(Path(p).read_text(encoding="utf-8"))
            bad = check_project(d)
        except (OSError, ValueError) as e:
            bad = f"読み込めません ({e})"
        if bad:
            messagebox.showerror("syncdub", f"この設定ファイルは開けませんでした。\n{p}\n\n{bad}\n\n"
                                 "ファイルが壊れているか、syncdub の設定ファイルではありません。いまの作業内容は、そのままです。")
            return
        base = Path(p).parent
        self.proj_path = p
        self.en_var.set(str((base / d["en_video"])))
        self.jp_var.set(str((base / d["jp_media"])))
        self.jp_ast.set(d.get("jp_audio_stream", 0))
        self.jp_ch.set(JP_CH.get(d.get("jp_channel", ""), JP_CH[""]))
        self.speed_mode.set(SPEED_MODES.get(d.get("speed", ""), SPEED_MODES[""])[0])
        self.out_path.set(str(base / d["output"]) if d.get("output") else "")
        self.items = d.get("items", [])
        self.auto_flags = None
        self.rebuild(track=False)
        self.reset_history()        # 開いた設定が出発点(開く前の状態は、Ctrl+Z で戻らない)
        # このあと素材を読み込むと、区間はいったん空になる(_loaded)。読み込みが終わったら、この一覧を入れ直す
        self._proj_items = (json.loads(json.dumps(self.items)), self.en_var.get(), self.jp_var.get())
        if Path(self.en_var.get()).exists() and Path(self.jp_var.get()).exists():
            self.say("設定を読み込みました。素材の波形を読み込んでいます…")
            self._auto_after_load = False
            self.load_media()
        else:
            self.say("設定を読み込みました。素材のファイルが見つかりません。パスを確かめて「読み込む」を押してください")

    # ---------- 合成 ----------
    def render(self):
        if self._on:             # 読み込み・自動合わせ・合成の途中
            return
        if not self.segs:
            messagebox.showinfo("区間なし", "区間がありません。先に「自動で合わせる」を実行してください。")
            return
        if self._stale_media():
            messagebox.showwarning("ファイルが変わっています", "合わせたあとで、ファイルか、使う音声の番号・左右の選択が変わっています。\nもう一度「自動で合わせる」を押してから、合成してください。")
            return
        if not self.out_path.get():
            self.pick_out()
            if not self.out_path.get():
                return
        out = Path(self.out_path.get())
        # 保存先が、いま使っている英語版・日本語の録画そのものなら、合成しない(元のファイルを壊さないため)
        for src, what in ((self.en_var.get(), "英語版の映像"), (self.jp_var.get(), "日本語の録画")):
            try:
                same = bool(src) and os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(str(out)))
                same = same or (bool(src) and out.exists() and os.path.samefile(src, out))
            except OSError:
                same = False
            if same:
                messagebox.showwarning("保存先を使えません",
                                       f"保存先が、{what}と同じファイルになっています。\n元のファイルを上書きしてしまうので、合成できません。\n\n"
                                       "「変更」で、別の名前か別のフォルダにしてください。")
                return
        if out.exists() and not messagebox.askyesno("上書き確認", f"{out.name} は既にあります。上書きしますか?"):
            return
        if out.exists():      # 前に作った動画をプレーヤーなどで開いたままだと、上書きできずに失敗する → 始める前に知らせる
            try:
                with open(out, "r+b"):
                    pass
            except OSError:
                messagebox.showwarning("保存先を使えません",
                                       f"{out.name} は、ほかのアプリ(動画プレーヤーなど)で開かれているため、上書きできません。\n\n"
                                       "そのアプリを閉じてからもう一度「合成スタート」を押すか、「変更」で別の名前にしてください。")
                return
        lack = disk_shortage(out, self.en_var.get(), self.media["en"].end if self.media["en"] else 0.0)
        if lack and not messagebox.askyesno("空き容量が足りないかもしれません",
                                            f"保存先の空き容量は {lack[0] / 1e9:.1f}GB です。出来上がりは {lack[1] / 1e9:.1f}GB ほどになる見込みです。\n\n"
                                            "このまま合成しますか? (途中で足りなくなると、失敗します)"):
            return
        # 合成のあとのチェックと記録には、いまの中身を使う(合成の途中で、保存先やファイルを変えても食い違わないように)
        snap = self._snapshot(str(out))
        # 設定ファイルは一時フォルダに作り、合成が終わったら消す(出力の隣にゴミを残さない)
        tmpd = Path(tempfile.mkdtemp(prefix="syncdub_"))
        proj = str(tmpd / "project.json")
        Path(proj).write_text(json.dumps(self.project_dict(), ensure_ascii=False), encoding="utf-8")
        self._busy(True, "render")
        self.rbar.config(mode="indeterminate")
        self.rbar.start(12)
        self.open_btn.pack_forget()
        self.beta_btn.pack_forget()
        self.rec_btn.pack_forget()
        self.easy_done.config(text="合成しています…(動画の長さによって数分かかります)", fg="#333")
        self.say("合成中…")
        self.logw(f"--- 合成開始: {out.name}")

        # 前の自動チェックがまだ動いていたら止める(前の動画を読んでいる間は、同じ名前に置きかえられないため)
        self._job_cancel("check")
        chk = self._jobs.get("check")

        def work():
            buf = io.StringIO()
            ok = True
            try:
                if chk:
                    chk[1].join(10)
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    main([proj])
            except subprocess.CalledProcessError as ex:
                buf.write("ffmpegエラー:\n" + (ex.stderr or "")[-1500:])
                ok = False
            except PermissionError as ex:
                buf.write(f"保存先に書き込めません (Permission denied): {ex}")
                ok = False
            except (ValueError, KeyError, SystemExit) as ex:
                buf.write(f"エラー: {ex}")
                ok = False
            except Cancelled:
                buf.write("合成を中止しました")
                ok = None
            except FileNotFoundError as ex:
                buf.write(f"ffmpeg か、素材のファイルが見つかりません: {ex}")
                ok = False
            except Exception as ex:  # noqa: BLE001  想定外のエラーでも、画面を「合成中」のままにしない
                log_exception("合成", type(ex), ex, ex.__traceback__)
                buf.write(f"想定外のエラーで合成できませんでした ({type(ex).__name__}: {ex})\n記録: {error_log_path()}")
                ok = False
            finally:
                shutil.rmtree(tmpd, ignore_errors=True)
                self.q.put(lambda: self._render_done(buf.getvalue(), ok, snap))
        self._job_start("render", work)

    def _snapshot(self, out):
        """いまの合成に使うもの一式の控え。"""
        m = self.media
        return {"out": out, "segs": [dict(x) for x in self.segs], "media": dict(m), "en": self.en_var.get(), "jp": self.jp_var.get(),
                "ast": m["jp"].astream if m["jp"] else 0, "ch": m["jp"].ch if m["jp"] else "", "speed": self.speed_key(),
                "mode": getattr(self, "_align_mode", "?"), "hand": bool(self.auto_flags is None and self.items),
                "align_segs": [dict(x) for x in getattr(self, "_align_segs", None) or []], "unused": list(getattr(self, "_align_unused", None) or [])}

    def _render_done(self, text, ok, snap):
        self.logw(text)
        self.rbar.stop()
        self.rbar.config(mode="determinate", value=0)  # 止まっているときは空にする (緑のブロックを残さない)
        self._busy(False, "render")
        if ok is None:
            self.easy_done.config(text="合成を中止しました", fg="#b33")
            self.say("合成を中止しました")
            return
        if ok:
            self.easy_done.config(text=f"✔ 完成しました: {Path(snap['out']).name}", fg="#1f6f43")
            self._out_done = snap["out"]
            self.open_btn.pack(side="left", padx=8)
            self._beta_check(snap, text)      # 出来上がった動画を自動でチェックする
        else:
            self.easy_done.config(text="⚠ 合成に失敗しました (詳細は「手動調整」タブ下のログ)", fg="#b33")
            if "Permission denied" in text:
                messagebox.showerror("合成に失敗", "保存先に書き込めませんでした。\n\n"
                                     "同じ名前の動画をほかのアプリ(動画プレーヤーなど)で開いていないか、"
                                     "保存先のフォルダに書き込めるかを確かめてください。「変更」で別の名前や場所にもできます。")
            elif "No space left" in text:
                messagebox.showerror("合成に失敗", "保存先の空き容量が足りなくなりました。\n\n空きを増やすか、「変更」で別の場所にしてください。")
            else:
                messagebox.showerror("合成に失敗", text[-600:])
        self.say("合成完了" if ok else "合成に失敗しました")


def relaunch_without_console(argv=None, exe=None, platform=None, env=None, popen=subprocess.Popen, has_console=None, wait=1.5):
    """Windows で .pyw が「黒い画面つきの Python (python.exe)」で開かれたとき、黒い画面なしの pythonw.exe で開き直す。
    開き直せたら True(呼んだ側は、そのまま終わる。黒い画面も一緒に閉じる)。何もしない・できなかったら False(そのまま起動を続ける)。
    ・.pyw の関連付けが python.exe になっているパソコンがある(Microsoft Store 版の Python など)。ソフトの側では直せないので、開き直す
    ・開き直した先では、環境変数 SYNCDUB_NO_RELAUNCH で、もう一度開き直さないようにする(ぐるぐる回らないように)
    ・黒い画面を残したいとき(調べもの)は、SYNCDUB_NO_RELAUNCH=1 にして起動する
    引数は、動作確認のために差し替えられるようにしてあるだけ。"""
    argv = sys.argv if argv is None else argv
    exe = Path(sys.executable or "") if exe is None else Path(exe)
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    # python.exe のほか、python3.exe / python3.12.exe のような名前でも開かれる(Microsoft Store 版)。相手は、同じ場所の pythonw….exe
    if platform != "win32" or env.get("SYNCDUB_NO_RELAUNCH") or not re.fullmatch(r"python(3(\.\d+)?)?\.exe", exe.name.lower()):
        return False
    try:
        if has_console is None:
            import ctypes
            has_console = bool(ctypes.windll.kernel32.GetConsoleWindow())
        if not has_console:
            return False
        e2 = dict(env)
        e2["SYNCDUB_NO_RELAUNCH"] = "1"
        p = popen([str(exe.with_name("pythonw" + exe.name[6:]))] + list(argv), env=e2, close_fds=True)
        try:
            code = p.wait(timeout=wait)     # すぐ終わってしまったら、開き直しは失敗(pythonw.exe が壊れている、など)
        except subprocess.TimeoutExpired:
            return True                     # 動き続けている = 開き直せた
        return code == 0
    except Exception:  # noqa: BLE001  (pythonw.exe がない、起動できない、など。あきらめて、このまま起動する)
        return False


if __name__ == "__main__":
    if relaunch_without_console():
        sys.exit(0)
    install_exception_log()
    set_taskbar_identity()
    app = App()
    app.after(800, app._notify_error_log)
    app.after(500, lambda: set_window_taskbar_identity(app))
    if len(sys.argv) > 1:
        app.load_project(sys.argv[1])
    app.mainloop()
