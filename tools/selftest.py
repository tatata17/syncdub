#!/usr/bin/env python3
"""実物の素材なしで回せる、答えの分かっている自動テスト。

  python tools/selftest.py            … 全部のケース
  python tools/selftest.py 2 5        … 番号を指定したケースだけ
  python tools/selftest.py --official … syncdub.pyw (正式版) を試す。省くと beta/syncdub_beta.pyw
  14番は、合成を中止・失敗したときに前の動画が残り、書きかけが残らないか、1つの中止がほかの処理を止めないかのテスト
  15番は、長い区間をわずかに伸び縮みさせたとき、終わりの方までずれないかのテスト
  16番は、日本語の録画の左だけ・右だけを使う合成のテスト
  17番は、PAL版の結果の記録を、いまの版で比べ直せるかのテスト
  13番は、速さの違う版(PAL版)で、合成後の自動チェックと「音で微調整」が働くかのテスト
  12番は、映像を時刻で読み出す関数が、どの入れもの(mkv / ts / m2ts)でも言われた時刻のコマを返すかのテスト
  11番は自動合わせではなく、時刻の基準のテスト(音声と映像の開始時刻がちがう mkv / ts / m2ts で、読みこみと合成の位置がそろうか)

人工の音(場面ごとに違う雑音と和音)で英語版と日本語版の組を作り、「かんたん」の自動合わせ(音)にかけて、
できた区間が仕込んだ答えと合っているかを確かめる。NG が1つでもあれば、終了コードは 1
(いまは通らないと分かっているケース KNOWN_NG は「既知のNG」と表示して、数えない)。
人工の音は本物の吹き替えとは性質が違うので、これが通っても実物で合うとは限らない。
実物の素材での回帰チェック(tools/regress.py)の代わりではなく、併用する。
"""
import importlib.util
import re
import subprocess
import sys
import tempfile
import time
import wave
from importlib.machinery import SourceFileLoader
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SR = 16000
TOL = 0.05        # 区間のずれの許容差(秒)。本体の自動チェックが「ずれ」とみなす 0.1秒の半分
MARGIN = 1.5      # 境目の前後は、この秒数だけ採点しない(境目をどこに置くかは、音の切れ目しだいで動くため)
COVER = 0.9       # 合うはずの所のうち、区間に入っているべき割合


def sound(rng, dur):
    """場面ごとに違う「番組らしい音」。0.2〜1.2秒ごとに雑音か和音が変わり、ときどき無音が入る。"""
    n = int(dur * SR)
    x = np.zeros(n)
    t = 0
    while t < n:
        m = min(int(rng.uniform(0.2, 1.2) * SR), n - t)
        kind = rng.random()
        tt = np.arange(m) / SR
        if kind < 0.12:
            ev = np.zeros(m)                                   # 無音
        elif kind < 0.55:
            ev = rng.standard_normal(m)                        # 帯域のちがう雑音(効果音のかわり)
            k = int(rng.integers(2, 40))
            ev = np.convolve(ev, np.ones(k) / k, mode="same") * np.sqrt(k)
            ev *= np.exp(-tt * rng.uniform(0.5, 6))
        else:
            ev = sum(np.sin(2 * np.pi * f * tt + rng.uniform(0, 6)) for f in rng.uniform(150, 2500, 3))   # 和音(曲のかわり)
            ev *= 0.5 + 0.5 * np.sin(2 * np.pi * rng.uniform(1, 6) * tt) ** 2
        fade = min(160, m // 2)
        if fade:
            ev[:fade] *= np.linspace(0, 1, fade)
            ev[-fade:] *= np.linspace(1, 0, fade)
        x[t:t + m] = ev * rng.uniform(0.3, 1.0)
        t += m
    return x


def stretch(x, r):
    """長さを r 倍にする(r > 1 で遅くなる = あとの方ほど遅れる)。"""
    n = int(len(x) * r)
    return np.interp(np.arange(n) / r, np.arange(len(x)), x)


def write_media(path, x):
    """音を wav にして、黒い映像を付けた mkv にする。"""
    wav = str(path) + ".wav"
    pk = np.abs(x).max() or 1.0
    with wave.open(wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((x / pk * 0.7 * 32767).astype("<i2").tobytes())
    dur = len(x) / SR
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=black:s=160x90:r=30000/1001:d={dur:.3f}",
                        "-i", wav, "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le", "-shortest", str(path)],
                       capture_output=True, text=True)
    Path(wav).unlink(missing_ok=True)
    if r.returncode:
        raise RuntimeError("ffmpeg で素材を作れませんでした: " + r.stderr[-300:])


def cases():
    """[(番号, 名前, 作り方)]。作り方は (英語の音, 日本語の音, 答え, 区間の数[, 境目の前後で採点しない秒数]) を返す。
    答え = [(英語の開始, 英語の終了, 日本語の開始, 速さ)] … 英語の時刻 t は、日本語の 開始 + (t − 英語の開始) × 速さ に当たる。"""
    def mk(seed):
        rng = np.random.default_rng(seed)
        prog = lambda d: sound(rng, d)                            # noqa: E731  両方に入る音(曲・効果音)
        both = lambda p: p + 0.3 * voice(rng, len(p))             # noqa: E731  その言語だけの「声」を重ねる
        return rng, prog, both

    def voice(rng, n):
        """言語ごとに違う「声」のかわり(英語版と日本語版で一致しない音)。"""
        v = rng.standard_normal(n)
        return np.convolve(v, np.ones(12) / 12, mode="same") * (np.sin(2 * np.pi * 3.1 * np.arange(n) / SR + rng.uniform(0, 6)) > 0.2)

    def c1():
        rng, prog, both = mk(1)
        a = prog(60)
        return both(a), np.concatenate([sound(rng, 5), both(a)]), [(0, 60, 5.0, 1.0)], 1

    def c2():
        rng, prog, both = mk(2)
        a, b = prog(40), prog(40)
        return (np.concatenate([both(a), both(b)]), np.concatenate([sound(rng, 5), both(a), sound(rng, 30), both(b)]),
                [(0, 40, 5.0, 1.0), (40, 80, 75.0, 1.0)], 2)

    def c3():
        rng, prog, both = mk(3)
        a, b = prog(40), prog(40)
        return (np.concatenate([both(a), sound(rng, 8), both(b)]), np.concatenate([sound(rng, 5), both(a), both(b)]),
                [(0, 40, 5.0, 1.0), (48, 88, 45.0, 1.0)], 2)

    def c4():
        rng, prog, both = mk(4)
        a = prog(120)
        r = 1.001      # 日本語側が 0.1% 遅い(2分で 0.12秒ずれる)
        return both(a), np.concatenate([sound(rng, 5), stretch(both(a), r)]), [(0, 120, 5.0, r)], None

    def c5():
        rng, prog, both = mk(5)
        a, b = prog(40), prog(40)
        return (np.concatenate([both(a), both(b)]), np.concatenate([sound(rng, 5), both(a), sound(rng, 8), both(b)]),
                [(0, 40, 5.0, 1.0), (40, 80, 53.0, 1.0)], 2)
    def c6():      # 日本語版で、場面が2か所カットされている
        rng, prog, both = mk(6)
        a, b, c = prog(30), prog(30), prog(30)
        return (np.concatenate([both(a), sound(rng, 6), both(b), sound(rng, 10), both(c)]),
                np.concatenate([sound(rng, 5), both(a), both(b), both(c)]),
                [(0, 30, 5.0, 1.0), (36, 66, 35.0, 1.0), (76, 106, 65.0, 1.0)], 3)

    def c7():      # 途中の15秒は、どちらも「声」だけ(合う音がない)。場面は続いているので、切り出してはいけない
        rng, prog, both = mk(7)
        a = prog(70)
        a[int(30 * SR):int(45 * SR)] = 0
        return both(a), np.concatenate([sound(rng, 5), both(a)]), [(0, 70, 5.0, 1.0)], 1

    def c8():      # 音が鳴り続けている途中で、英語側だけ 0.4秒長い。無音をはさまず、前後を少し伸ばしてつなぐ(区間は 3つ)
        rng, prog, both = mk(8)
        n = int(90 * SR)
        t = np.arange(n) / SR
        a = prog(90) + 0.4 * np.sin(2 * np.pi * 220 * t) * (1 + 0.5 * np.sin(2 * np.pi * 0.7 * t)) + 0.15 * rng.standard_normal(n)
        k = int(45 * SR)
        extra = a[k - int(0.4 * SR):k][::-1]
        return (np.concatenate([both(a[:k]), extra, both(a[k:])]), np.concatenate([sound(rng, 5), both(a)]),
                [(0, 45, 5.0, 1.0), (45.4, 90.4, 50.0, 1.0)], 3, 9.0)

    PAL = 25.0 / (24000.0 / 1001.0)

    def c9():      # 英語版が PAL版(約4%速い)。日本語側に CM (30秒)。答えの英語の時刻は 1/PAL 倍、日本語は PAL 倍の速さで進む
        en_x, jp_x, truth, _n = c2()
        return (stretch(en_x, 1 / PAL), jp_x, [(s / PAL, e / PAL, j, PAL) for s, e, j, _r in truth], 2, MARGIN, PAL)

    def c10():     # 日本語の録画が PAL版(約4%速い)。日本語側に CM
        en_x, jp_x, truth, _n = c2()
        return (en_x, stretch(jp_x, 1 / PAL), [(s, e, j / PAL, 1 / PAL) for s, e, j, _r in truth], 2, MARGIN, 1 / PAL)

    return [(1, "一定のずれだけ", c1), (2, "日本語側だけ CM (30秒) が入る", c2), (3, "英語側だけの場面 (8秒)", c3),
            (4, "後半ほどずれる (0.1% のドリフト)", c4), (5, "12秒未満の短い CM (8秒)", c5),
            (6, "英語側だけの場面が2か所 (6秒と10秒)", c6), (7, "途中が声だけの場面 (15秒。切り出さない)", c7),
            (8, "音の途中で、英語側だけ 0.4秒長い (伸ばしてつなぐ)", c8),
            (9, "英語版が PAL版 (約4%速い)", c9), (10, "日本語の録画が PAL版 (約4%速い)", c10)]


# いまの自動合わせでは通らないと分かっているケースの番号。NG でも終了コードには数えない(通るようになったら、ここから外す)。
KNOWN_NG = set()

TB_NUM = 11       # 時刻の基準のテストの番号(自動合わせのケースの続き)
TB_TOL = 0.001    # 波形の読みこみ・合成・試聴・部分読みこみの、時刻のくいちがいの許容差(秒)


PC_NUM = 13       # PAL版の、合成後のチェックと音での微調整のテストの番号


def pal_check(mod, tmp):
    """速さの違う版(PAL版)で、合成後の自動チェックと、手動調整の「音で微調整」が働くかを確かめる。9番・10番と同じ音を使う。
      (1) 音で微調整(xcorr_find の rate): 日本語の位置を 0.12秒・0.2秒ずらしたところから、正しい位置(0.002秒以内)に戻るか
      (2) 合成後のチェック(output_check の alt): 正しく合わせた出来上がりで「問題なし」、かつ、ずれを測れているか
      (3) 同じく、後ろの区間をわざと 0.3秒ずらした出来上がりで、ずれを見つけるか(測れていないだけの「問題なし」ではないことの確認)"""
    import contextlib
    import io
    import json
    ok, lines = True, []
    for num, name, mk in cases():
        if num not in (9, 10):
            continue
        en_x, jp_x, truth, _n, _m, q = mk()
        pe, pj = tmp / f"pc_en{num}.mkv", tmp / f"pc_jp{num}.mkv"
        write_media(pe, en_x)
        write_media(pj, jp_x)
        en, jp = mod.Media(str(pe)), mod.Media(str(pj))
        errs = []
        for s, e, j, r in truth:
            te = s + 4.0
            tj = j + (te - s) * r
            for d in (0.12, -0.2):
                a = mod.xcorr_find(en, te, jp, tj + d, 2.0, 0.3, rate=q)
                b = mod.xcorr_find(jp, tj, en, te + d, 2.0, 0.3, rate=1.0 / q)
                errs += [abs(a[0] - tj) if a and a[1] >= 0.35 else 9.0, abs(b[0] - te) if b and b[1] >= 0.35 else 9.0]
        res = [f"音で微調整 {max(errs) * 1000:.1f}ms"]
        bad = max(errs) > 0.002
        segs, _info = mod.align_speed(en, jp, False, q)
        for label, shift in (("正しい出来上がり", 0.0), ("0.3秒ずらした出来上がり", 0.3)):
            out = tmp / f"pc_out{num}.mkv"
            rows = [dict(en_start=x["en_start"], en_end=x["en_end"], jp_start=x["jp_start"], jp_end=x["jp_end"], fit="stretch") for x in segs]
            rows[-1]["jp_start"] += shift * q
            rows[-1]["jp_end"] += shift * q
            proj = {"en_video": str(pe), "jp_media": str(pj), "output": str(out), "segments": rows}
            if q < 1.0:                         # 日本語の録画が PAL版: 画面と同じく、高さも一緒に戻す。英語版が PAL版: 高さは変えない(英語と高さが違う出来上がり)
                proj["jp_pitch"] = "follow"
            (tmp / "pc_p.json").write_text(json.dumps(proj), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                mod.main([str(tmp / "pc_p.json")])
            cuts = sorted({v for x in rows for v in (x["en_start"], x["en_end"])})
            issues, notes = mod.output_check(str(out), cuts=cuts, ramps=mod.stretch_ramps(rows, q), alt=q)
            m = re.search(r"ずれを測れた所 (\d+) か所", " ".join(notes))
            n_meas = int(m.group(1)) if m else 0
            lag = [x for x in (issues or []) if "遅れて" in x or "早く" in x]
            if shift:
                bad |= not lag
                res.append(f"{label}: ずれの指摘 {len(lag)} 件" + (f" ({lag[0][:40]}…)" if lag else ""))
            else:
                bad |= bool(issues) or n_meas < 4
                res.append(f"{label}: 問題 {len(issues or [])} 件・測れた所 {n_meas} か所")
        ok &= not bad
        lines.append(f"    {'OK' if not bad else 'NG'}: {name}  " + " / ".join(res))
    return ok, lines


VT_NUM = 12       # 映像の読み出し位置のテストの番号
VT_TOL = 0.034    # 許容差(秒)。1コマ(1/29.97秒)まで


def video_time_check(mod, tmp):
    """映像を時刻で読み出す関数(_thumbs_fps / _thumbs_box / Media.frame_png)が、どの入れものでも、言われた時刻のコマを返すかを確かめる。
    明るい縦の帯が 120コマ(約4秒)で左から右へ動く映像を作り、返ってきた画像の帯の位置から、何コマ目かを読む。
    見るもの: 最初から全部読む / 途中から続けて読む(最初・0.2秒後・0.8秒後のコマ) / 1コマだけ読む。"""
    FPS, PER = 30000 / 1001, 120

    def ff(*a):
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, a)], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("ffmpeg: " + r.stderr[-200:])

    def vt(row):
        img = np.asarray(row, dtype=np.float64).reshape(36, 48).mean(0)
        w = np.clip(img - img.min(), 0, None) ** 2
        c = np.angle((w * np.exp(1j * np.arange(48) * 2 * np.pi / 48)).sum()) % (2 * np.pi)
        return ((c * 48 / (2 * np.pi) + 0.5) / 48 * PER - 0.5) / FPS

    def d(got, at):         # 帯は約4秒で1周するので、ずれは ±2秒の範囲で見る
        return (got - at + PER / FPS / 2) % (PER / FPS) - PER / FPS / 2

    BIAS = 0.015            # 帯の位置の読み取りのかたより(どの入れものでも同じだけ出る)
    V = ["-f", "lavfi", "-i", f"color=black:s=160x90:r=30000/1001:d=14,geq=lum='if(lt(abs(X-(mod(N\\,{PER})+0.5)*W/{PER})\\,8)\\,235\\,16)':cb=128:cr=128"]
    A = ["-f", "lavfi", "-i", "anoisesrc=d=14:c=pink:r=48000:a=0.1"]
    M = ["-c:v", "mpeg2video", "-g", "15", "-bf", "2", "-q:v", "2"]
    made = [("映像が0.5秒遅れて始まる mkv", "vt1.mkv", ["-itsoffset", "0.5", *V, *A, "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "pcm_s16le"]),
            ("音声が0.3秒遅れて始まる ts", "vt2.ts", [*V, "-itsoffset", "0.3", *A, *M, "-c:a", "aac"]),
            ("映像が0.25秒遅れて始まる ts", "vt3.ts", ["-itsoffset", "0.25", *V, *A, *M, "-c:a", "mp2"]),
            ("ふつうの m2ts", "vt4.m2ts", [*V, *A, *M, "-c:a", "ac3"])]
    ok, lines = True, []
    for name, fn, args in made:
        p = str(tmp / fn)
        ff(*args, p)
        m = mod.Media(p)
        res = {}
        X, _ = mod._thumbs_fps(p, 30)
        res["全部読む"] = max(abs(d(vt(X[k]), k / 30) - BIAS) for k in (60, 200))
        e_seq, e_box, e_one = [], [], []
        for t in (2.3, 5.4, 9.1):
            X, _ = mod._thumbs_fps(p, 30, t + m.voff, 1.0)
            e_seq += [abs(d(vt(X[k]), t + k / 30) - BIAS) for k in (0, 6, 24) if k < len(X)] + ([] if abs(len(X) - 30) <= 1 else [9.0])
            Xb, _ = mod._thumbs_box(p, 30, None, t + m.voff, 0.02)
            e_box.append(abs(d(vt(Xb[0]), t) - BIAS) if len(Xb) else 9.0)
            raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "image2pipe", "-i", "-", "-vf", "scale=48:36,format=gray", "-f", "rawvideo", "-"],
                                 input=m.frame_png(t), capture_output=True).stdout
            e_one.append(abs(d(vt(np.frombuffer(raw[:48 * 36], np.uint8)), t) - BIAS) if len(raw) >= 48 * 36 else 9.0)
        res["途中から続けて"], res["途中から1コマ(枠つき)"], res["1コマだけ"] = max(e_seq), max(e_box), max(e_one)
        bad = {k: v for k, v in res.items() if v > VT_TOL}
        ok &= not bad
        lines.append(f"    {'OK' if not bad else 'NG'}: {name}  (映像の頭 +{m.voff:.3f}秒)  " + " / ".join(f"{k} {v * 1000:.0f}ms" for k, v in res.items()))
    return ok, lines


def write_wav(path, chans, sr=48000):
    """chans: チャンネルごとの音(-1〜1)の一覧。"""
    x = np.stack([np.clip(c, -1, 1) for c in chans], 1)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(x.shape[1])
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((x * 32767).astype("<i2").tobytes())


def read_out(path, sr=48000, ch=2):
    """動画の1本目の音声を、チャンネルごとの配列にして返す。"""
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", str(ch), "-ar", str(sr), "-f", "f32le", "-"],
                       capture_output=True, check=True)
    return np.frombuffer(r.stdout, np.float32).reshape(-1, ch).T.astype(np.float64)


def run_main(mod, tmp, proj):
    import contextlib
    import io
    import json
    p = tmp / "x_project.json"
    p.write_text(json.dumps(proj), encoding="utf-8")
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        mod.main([str(p)])


def safe_output_check(mod, tmp):
    """合成の中止と失敗で、前に作った動画が壊れず、書きかけも残らないか。中止が、ほかの処理に及ばないか。"""
    import threading
    d = tmp / "safe"
    d.mkdir()
    en, jp, out = tmp / "so_en.mkv", tmp / "so_jp.wav", d / "出来上がり.mkv"
    rng = np.random.default_rng(14)
    write_media(en, sound(rng, 600))
    write_wav(jp, [rng.standard_normal(600 * 48000) * 0.1] * 2)
    proj = {"en_video": str(en), "jp_media": str(jp), "output": str(out), "segments": [{"en_start": 0, "en_end": 600, "jp_start": 0}]}
    res = {}
    job, end = mod.Job(), []

    def render():
        job.use()
        try:
            run_main(mod, tmp, proj)
            end.append("完了")
        except mod.Cancelled:
            end.append("中止")
        except Exception as e:
            end.append(f"{type(e).__name__}: {e}")
    try:
        out.write_bytes(b"before")
        th = threading.Thread(target=render)
        th.start()
        t0 = time.time()
        while th.is_alive() and len(list(d.iterdir())) < 2 and time.time() - t0 < 30:       # 書きかけができるまで待つ
            time.sleep(0.005)
        job.cancel()
        th.join(30)
        res["中止すると Cancelled になる"] = end == ["中止"]
        res["中止しても前の動画が残る"] = out.read_bytes() == b"before"
        res["書きかけが残らない"] = [p.name for p in d.iterdir()] == [out.name]
        res["中止のあとも、ほかの処理は動く"] = mod.Media(str(en)).end > 599
        try:
            run_main(mod, tmp, dict(proj, audio_bitrate="でたらめ"))
            res["失敗を知らせる"] = False
        except Exception:
            res["失敗を知らせる"] = True
        res["失敗しても前の動画が残る"] = out.read_bytes() == b"before" and len(list(d.iterdir())) == 1
        run_main(mod, tmp, dict(proj, segments=[{"en_start": 0, "en_end": 20, "jp_start": 0}]))
        res["最後までできたら置きかわる"] = out.stat().st_size > 10000 and len(list(d.iterdir())) == 1
    finally:
        for f in d.iterdir():
            f.unlink()
        d.rmdir()
    return all(res.values()), [f"    {'OK' if v else 'NG'}: {k}" for k, v in res.items()]


def drift_check(mod, tmp):
    """長い区間(18分)をわずかに伸び縮みさせたとき、終わり近くの音が、計算どおりの位置にあるか(±0.5ms)。"""
    S, D, t = 48000, 1100.0, 1095.0
    x = np.random.default_rng(15).standard_normal(1200 * S) * 0.1
    write_wav(tmp / "dr.wav", [x])
    ok, lines = True, []
    for r in (1.0003107, 1.001, 0.99931):
        segs = [mod.Seg(0, D, 5.0, 5.0 + D * r), mod.Seg(D, D + 10, 5.0 + D * r, None)]
        f, *_ = mod.build_filter(segs, 0.0, 0, S, "mono", 0.003)
        (tmp / "dr.txt").write_text(f, encoding="utf-8")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp / "dr.wav"), "-filter_complex_script", str(tmp / "dr.txt"), "-map", "[aout]",
                        str(tmp / "dr_o.wav")], check=True, capture_output=True)
        with wave.open(str(tmp / "dr_o.wav")) as w:
            w.setpos(int(t * S))
            y = np.frombuffer(w.readframes(8192), "<i2").astype(np.float64)
        pos = np.arange(-2000, 8192 + 2000) * r + (5 + t * r) * S
        i0 = int(pos[0]) - 2
        want = np.interp(pos - i0, np.arange(int(pos[-1]) + 4 - i0), x[i0:int(pos[-1]) + 4])
        ms = (2000 - int(np.argmax(np.abs(np.correlate(want, y, "valid"))))) / S * 1000
        ok &= abs(ms) <= 0.5
        lines.append(f"    {'OK' if abs(ms) <= 0.5 else 'NG'}: 長さ {r} 倍の18分の所で {ms:+.2f}ms")
    return ok, lines


def channel_check(mod, tmp):
    """左=音A・右=音B の録画から、左だけ・右だけを選んで合成すると、出来上がりの左右の両方が、選んだ音だけになるか。"""
    S = 48000
    rng = np.random.default_rng(16)
    a, b = rng.standard_normal(20 * S) * 0.1, rng.standard_normal(20 * S) * 0.1
    write_media(tmp / "ch_en.mkv", sound(rng, 20))
    write_wav(tmp / "ch_jp.wav", [a, b])
    ok, lines = True, []
    corr = lambda u, v: abs(float(np.corrcoef(u[S:15 * S], v[S:15 * S])[0, 1]))  # noqa: E731
    for ch, want in (("", (a, b)), ("left", (a, a)), ("right", (b, b))):
        out = tmp / f"ch_out{ch}.mkv"
        run_main(mod, tmp, {"en_video": str(tmp / "ch_en.mkv"), "jp_media": str(tmp / "ch_jp.wav"), "output": str(out), "jp_channel": ch,
                            "audio_codec": "pcm_s16le", "segments": [{"en_start": 0, "en_end": 20, "jp_start": 0}]})
        y = read_out(out)
        c = [corr(y[k], want[k]) for k in (0, 1)]
        good = min(c) > 0.95
        ok &= good
        lines.append(f"    {'OK' if good else 'NG'}: {ch or 'そのまま'}  出来上がりの左 {c[0]:.2f}・右 {c[1]:.2f} (選んだ音との一致。1 で同じ)")
    m = mod.Media(str(tmp / "ch_jp.wav"), 0, ch="right")
    bad = m.ch != "right" or not m.pan
    return ok and not bad, lines


def pal_record_check(mod, tmp):
    """PAL版として合わせた結果の記録を、同じ版で比べ直すと「変化なし」になるか。"""
    en_x, jp_x, _t, _n, _m, q = next(mk for num, _name, mk in cases() if num == 9)()
    pe, pj = tmp / "pr_en.mkv", tmp / "pr_jp.mkv"
    write_media(pe, en_x)
    write_media(pj, jp_x)
    en, jp = mod.Media(str(pe)), mod.Media(str(pj))
    segs = mod.align_for_record(en, jp, "音", speed="en_pal")
    rec = {"en": str(pe), "jp": str(pj), "jp_ast": 0, "mode": "音", "speed": "en_pal", "segs": mod.segs_to_rows(segs), "virtual": mod.measure_segs(en, jp, segs, q)}
    v, *_ = mod.compare_record(rec)
    return v == "変化なし", [f"    {'OK' if v == '変化なし' else 'NG'}: PAL版の記録を比べ直した結果 = {v}"]


EXTRA = [(14, "合成の中止・失敗で、前の動画が残るか", safe_output_check, lambda m: hasattr(m, "Job")),
         (15, "長い区間の伸び縮みが、終わりまでずれないか", drift_check, lambda m: hasattr(m, "resample_chain")),
         (16, "日本語の録画の左だけ・右だけを使う", channel_check, lambda m: hasattr(m, "channel_pan")),
         (17, "PAL版の記録を比べ直す", pal_record_check, lambda m: hasattr(m, "record_speed"))]     # 最後の欄: その対処が入っている版か


def timebase_check(mod, tmp):
    """音声と映像の開始時刻がちがう入れもの(mkv / ts / m2ts)で、本体の時刻の扱いがそろっているかを確かめる。戻り値: (ok, [行])
    中身の分かっている雑音を日本語の録画の音声にして、
      (1) 波形の読みこみ(Media)が、その音を「映像の頭 = 0秒」でどこに置くか
      (2) 合成(音声だけ / 動画)・試聴・部分読みこみが、同じ位置の音を取り出すか
    を、相関の山の位置(1/48000秒きざみ)で比べる。(1) と (2) がくいちがうと、合わせた位置と合成の位置がずれる。"""
    import contextlib
    import io
    import json
    S = 48000
    rng = np.random.default_rng(7)
    s = rng.standard_normal(24 * S) * 0.2

    def wav(path, x):
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(S)
            w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())

    def rd(path):
        with wave.open(str(path)) as w:
            return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float64).reshape(-1, w.getnchannels())[:, 0]

    def ff(*a):
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, a)], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("ffmpeg: " + r.stderr[-200:])

    def find(ref, sr, y, at):
        """y の中で、中身の at 秒目から2秒ぶんが始まる時刻"""
        a = ref[int(at * sr):int((at + 2) * sr)]
        n = 1 << int(np.ceil(np.log2(len(y) + len(a))))
        c = np.fft.irfft(np.fft.rfft(y, n) * np.conj(np.fft.rfft(a, n)), n)[:max(len(y) - len(a) + 1, 1)]
        return int(np.argmax(np.abs(c))) / sr

    sw, ew = tmp / "tb_s.wav", tmp / "tb_e.wav"
    wav(sw, s)
    wav(ew, rng.standard_normal(20 * S) * 0.1)
    V = ["-f", "lavfi", "-i", "color=black:s=160x90:r=30000/1001:d=24"]
    en = tmp / "tb_en.mkv"
    ff(*V, "-i", ew, "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le", "-shortest", en)
    X = ["-c:v", "libx264", "-preset", "ultrafast"]
    M = ["-c:v", "mpeg2video"]
    made = [("音声が0.3秒遅れて始まる mkv", "tb1.mkv", [*V, "-itsoffset", "0.3", "-i", sw, *X, "-c:a", "pcm_s16le"]),
            ("映像が0.5秒遅れて始まる mkv", "tb2.mkv", ["-itsoffset", "0.5", *V, "-i", sw, *X, "-c:a", "pcm_s16le"]),
            ("音声が0.3秒遅れて始まる ts", "tb3.ts", [*V, "-itsoffset", "0.3", "-i", sw, *M, "-c:a", "aac", "-b:a", "192k"]),
            ("音声が0.25秒先に始まる ts", "tb4.ts", ["-itsoffset", "0.25", *V, "-i", sw, *M, "-c:a", "mp2", "-b:a", "192k"]),
            ("ふつうの m2ts", "tb5.m2ts", [*V, "-i", sw, *M, "-c:a", "ac3", "-b:a", "192k"]),
            ("音声が AAC の mkv", "tb6.mkv", [*V, "-i", sw, *X, "-c:a", "aac", "-b:a", "192k"]),     # 音声の頭が 0秒より前(-0.021秒)になる入れもの
            ("音声が AAC の mp4", "tb7.mp4", [*V, "-i", sw, *X, "-c:a", "aac", "-b:a", "192k"])]
    s16 = np.interp(np.arange(24 * mod.SR) * S / mod.SR, np.arange(len(s)), s)
    J, ok, lines = 3.0, True, []
    for name, fn, args in made:
        jp = tmp / fn
        ff(*args, jp)
        m = mod.Media(str(jp))
        t0 = m.a_origin + find(s16, mod.SR, np.asarray(m.x, dtype=np.float64), 5.0) - 5.0    # 中身の頭の時刻(映像の頭 = 0)
        want = J - t0                                                                       # 映像の頭から J 秒目にある、中身の時刻
        res = {}
        # 出来上がりの音声は、ここでは圧縮なし(pcm)にする。本体の時刻の扱いだけを見るため
        # (AAC で mkv に入れると、ffmpeg 6.1 で読み戻したときに 1024 サンプル = 21.3ミリ秒 遅れて出る。ffmpeg の側の性質で、本体の計算とは別の話)
        proj = {"en_video": str(en), "jp_media": str(jp), "sample_rate": S, "channel_layout": "mono", "output": str(tmp / "tb_out.mkv"),
                "audio_codec": "pcm_s16le", "segments": [{"en_start": 0.0, "en_end": 10.0, "jp_start": J, "fit": "pad"}]}
        pj = tmp / "tb_p.json"
        pj.write_text(json.dumps(proj), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            mod.main([str(pj), "--audio-only", str(tmp / "tb_o.wav")])
            mod.main([str(pj)])
            mod.render_preview(proj, 2.0, 8.0, str(tmp / "tb_pv.wav"))
        res["合成(音声だけ)"] = (6.0 - find(s, S, rd(tmp / "tb_o.wav"), 6.0)) - want
        ff("-i", tmp / "tb_out.mkv", "-map", "0:a:0", "-ac", "1", "-ar", S, "-c:a", "pcm_s16le", tmp / "tb_o2.wav")
        res["合成(動画)"] = (6.0 - find(s, S, rd(tmp / "tb_o2.wav"), 6.0)) - want
        res["試聴"] = (6.0 - find(s, S, rd(tmp / "tb_pv.wav"), 6.0)) - (want + 2.0)      # 試聴は、英語版の 2〜8秒目
        mp = mod.Media(str(jp), parts=[(8.0, 12.0)])        # 部分読みこみ: 映像の頭から 8〜12秒目
        i0, x = mp.chunks[0]
        res["部分読みこみ"] = (mp.a_origin + i0 / mod.SR + find(s16, mod.SR, np.asarray(x, dtype=np.float64), 9.0 - t0)) - 9.0
        bad = {k: v for k, v in res.items() if abs(v) > TB_TOL}
        ok &= not bad
        lines.append(f"    {'OK' if not bad else 'NG'}: {name}  (音声の頭 {m.a_origin:+.3f}秒)  "
                     + " / ".join(f"{k} {v * 1000:+.2f}ms" for k, v in res.items()))
    return ok, lines


def judge(segs, truth, n_exp, margin=MARGIN):
    """できた区間を答えと比べる。戻り値 (合格か, 説明の行のリスト)。"""
    out, ok = [], True
    segs = [s for s in segs if s.get("jp_start") is not None]

    def got(t):
        for s in segs:
            if s["en_start"] <= t < s["en_end"]:
                r = 1.0 if s.get("jp_end") is None else (s["jp_end"] - s["jp_start"]) / (s["en_end"] - s["en_start"])
                return s["jp_start"] + (t - s["en_start"]) * r
        return None
    worst, n_in, n_cov, bad_cov = 0.0, 0, 0, 0
    en_end = max(e for _s, e, _j, _r in truth)
    for t in np.arange(0.25, en_end, 0.5):
        tr = next(((s, e, j, r) for s, e, j, r in truth if s <= t < e), None)
        g = got(t)
        if tr is None:                       # 日本語版にない所: 区間に入っていてはいけない(境目の近くは見ない)
            if g is not None and all(abs(t - x) > margin for s, e, _j, _r in truth for x in (s, e)):
                bad_cov += 1
            continue
        s, e, j, r = tr
        if t - s < margin or e - t < margin:
            continue
        n_in += 1
        if g is not None:
            n_cov += 1
            worst = max(worst, abs(g - (j + (t - s) * r)))
    cov = n_cov / max(n_in, 1)
    out.append(f"    ずれの最大 {worst:.3f}秒 (許容 {TOL})  /  合うはずの所のうち区間に入った割合 {cov:.0%} (必要 {COVER:.0%})  /  区間 {len(segs)} 個"
               + (f" (答え {n_exp})" if n_exp else ""))
    if worst > TOL:
        ok = False
        out.append("    NG: ずれが許容差を超えています")
    if cov < COVER:
        ok = False
        out.append("    NG: 合うはずの所が、区間に入っていません")
    if bad_cov:
        ok = False
        out.append(f"    NG: 日本語版にない所が、区間に入っています ({bad_cov * 0.5:.1f}秒ぶん)")
    if n_exp and len(segs) != n_exp:
        ok = False
        out.append("    NG: 区間の数が答えと違います")
    if not ok:
        for s in segs:
            out.append(f"      英語 {s['en_start']:.2f}〜{s['en_end']:.2f} → 日本語 {s['jp_start']:.2f}"
                       + ("" if s.get("jp_end") is None else f"〜{s['jp_end']:.2f}"))
    return ok, out


def main():
    args = sys.argv[1:]
    official = "--official" in args
    want = {int(a) for a in args if a.isdigit()}
    src = ROOT / ("syncdub.pyw" if official else "beta/syncdub_beta.pyw")
    loader = SourceFileLoader("syncdub_selftest", str(src))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("syncdub_selftest", loader))
    loader.exec_module(mod)
    print(f"{src.relative_to(ROOT)}  v{mod.APP_VERSION}" + (f" ベータ{mod.BETA_BUILD}" if getattr(mod, "BETA_REVIEW", False) else ""))
    tmp = Path(tempfile.mkdtemp(prefix="syncdub_selftest_"))
    ng, fixed, t_all = 0, 0, time.time()
    try:
        for num, name, make in cases():
            if want and num not in want:
                continue
            t0 = time.time()
            try:
                en_x, jp_x, truth, n_exp, *more = make()
                pe, pj = tmp / f"en{num}.mkv", tmp / f"jp{num}.mkv"
                write_media(pe, en_x)
                write_media(pj, jp_x)
                if len(more) > 1:       # 速さの違う版: 速さの割合を指定して合わせる
                    segs, _info = mod.align_speed(mod.Media(str(pe)), mod.Media(str(pj)), False, more[1])
                else:
                    segs = mod.align_for_record(mod.Media(str(pe)), mod.Media(str(pj)), "音")
                ok, lines = judge(segs, truth, n_exp, *more[:1])
            except Exception as e:          # 合わせられなかった・素材を作れなかった、も NG として数える
                ok, lines = False, [f"    NG: {type(e).__name__}: {e}"]
            known = num in KNOWN_NG
            ng += (not ok) and not known
            fixed += ok and known
            print(f"[{'OK' if ok else '既知のNG' if known else 'NG'}] {num}. {name}  ({time.time() - t0:.1f}秒)"
                  + ("  ← 通るようになりました。KNOWN_NG から外してください" if ok and known else ""))
            print("\n".join(lines))
        if not want or PC_NUM in want:
            t0 = time.time()
            known = "rate" not in mod.xcorr_find.__code__.co_varnames     # この対処が入る前の版は、PAL版で測れない・寄せられない
            try:
                ok, lines = (False, ["    (この版は、PAL版でのチェックと微調整に対応していません)"]) if known else pal_check(mod, tmp)
            except Exception as e:
                ok, lines = False, [f"    NG: {type(e).__name__}: {e}"]
            ng += (not ok) and not known
            print(f"[{'OK' if ok else '既知のNG' if known else 'NG'}] {PC_NUM}. PAL版: 合成後のチェックと、音で微調整  ({time.time() - t0:.1f}秒)")
            print("\n".join(lines))
        if not want or VT_NUM in want:
            t0 = time.time()
            try:
                ok, lines = video_time_check(mod, tmp)
            except Exception as e:
                ok, lines = False, [f"    NG: {type(e).__name__}: {e}"]
            known = not hasattr(mod, "video_read_cmd")          # この対処が入る前の版は、ts で映像の読み出し位置がずれる
            ng += (not ok) and not known
            print(f"[{'OK' if ok else '既知のNG' if known else 'NG'}] {VT_NUM}. 映像の読み出し位置 (mkv / ts / m2ts)  ({time.time() - t0:.1f}秒)")
            print("\n".join(lines))
        if not want or TB_NUM in want:
            t0 = time.time()
            try:
                ok, lines = timebase_check(mod, tmp)
            except Exception as e:
                ok, lines = False, [f"    NG: {type(e).__name__}: {e}"]
            known = not hasattr(mod, "input_start_shift")       # この対処が入る前の版(正式版 v2026.11.21.45 まで)は、ts で合成がずれる
            ng += (not ok) and not known
            print(f"[{'OK' if ok else '既知のNG' if known else 'NG'}] {TB_NUM}. 音声と映像の開始時刻がちがう入れもの(時刻の基準)  ({time.time() - t0:.1f}秒)")
            print("\n".join(lines))
        for num, name, fn, has in EXTRA:
            if want and num not in want:
                continue
            t0 = time.time()
            known = not has(mod)
            try:
                ok, lines = (False, ["    (この版には、まだ入っていません)"]) if known else fn(mod, tmp)
            except Exception as e:
                ok, lines = False, [f"    NG: {type(e).__name__}: {e}"]
            ng += (not ok) and not known
            print(f"[{'OK' if ok else '既知のNG' if known else 'NG'}] {num}. {name}  ({time.time() - t0:.1f}秒)")
            print("\n".join(lines))
    finally:                                # 一時ファイルは、成功・失敗にかかわらず消す
        for f in tmp.glob("*"):
            f.unlink(missing_ok=True)
        tmp.rmdir()
    print(f"{'全部 OK' if not ng else f'NG が {ng} 件'}  (合計 {time.time() - t_all:.1f}秒)")
    sys.exit(1 if ng else 0)


if __name__ == "__main__":
    main()
