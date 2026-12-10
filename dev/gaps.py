#!/usr/bin/env python3
"""マイクごとの raw トラックから「誰も喋っていない間」を検出して詰める。

ミックス後の音では環境音（-24dB）に埋もれて無音が見えない（README【不採用】参照）。
raw は各マイクが話者の口元にあるので、全トラックが同時に自分の声レベルを
下回っている区間＝誰も喋っていない、と判定できる。

    dev/.venv/bin/python dev/gaps.py dig-us-out 031 --stats   # レベル分布だけ見る
    dev/.venv/bin/python dev/gaps.py dig-us-out 031           # 間の一覧（mixdown 基準の時刻）

通常は pipeline.py の local の最後に自動で呼ばれる（mixdown_詰め前.wav → mixdown.wav）。
"""
import argparse
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
FRAME = 0.02        # 20ms ごとの RMS
HANG = 0.15         # 発話判定の前後に足す余白（語尾を間に含めない）
MIN_SPEECH = 0.3    # これより短い音は物音（息・口の音・身じろぎ）として無視する
PAD_THRESHOLD_DB = -60.0  # サウンドパッドが鳴っているとみなすレベル
LOUD_RATIO = 0.75   # 短くてもこれを超える音は相づちとして残す（床と声の間の位置）
HEAD_CHECK = 300.0  # この秒数までに詰めた間は別に一覧する（乾杯の注ぐ音の確認用）


def frame_db(path: Path):
    info = sf.info(str(path))
    n = int(info.samplerate * FRAME)
    out = []
    # 8GB機なので1分ずつ読む
    for block in sf.blocks(str(path), blocksize=n * 3000, dtype="float32", always_2d=True):
        x = block.mean(axis=1)
        k = len(x) // n
        if k == 0:
            continue
        r = np.sqrt(np.mean(x[: k * n].reshape(k, n) ** 2, axis=1) + 1e-12)
        out.append(20 * np.log10(r))
    return np.concatenate(out)


def fmt(t):
    t = float(t)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("show")
    ap.add_argument("episode")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--ratio", type=float, default=0.5,
                    help="ノイズ床(p10)と声(p90)の間のどこに閾値を置くか（0=床, 1=声）。"
                         "床+12dB固定だと物音（-34〜-47dB）を声と誤判定した（EP031 36:48）")
    ap.add_argument("--min-gap", type=float, default=2.0)
    ap.add_argument("--keep", type=float, default=0.8, help="詰めた後に残す間の長さ")
    ap.add_argument("--apply", metavar="OUT", help="--src の間を詰めて OUT に書き出す")
    ap.add_argument("--src", help="詰める元の音声（省略時は mixdown.wav）")
    ap.add_argument("--window", help="--apply を一部だけにする。秒で 開始-終了（例: 2190-2370）")
    a = ap.parse_args()

    raw_dir = ROOT / a.show / "episodes" / a.episode / "raw"
    raws = sorted(raw_dir.glob("*/*.WAV")) + sorted(raw_dir.glob("*/*.wav"))
    if not raws:
        sys.exit("raw がありません")
    levels = {p.stem: frame_db(p) for p in raws}
    n = min(len(v) for v in levels.values())

    active = np.zeros(n, dtype=bool)
    for name, db in levels.items():
        db = db[:n]
        if name.upper().startswith("SOUND_PAD"):
            # 効果音・BGM が鳴っている間は詰めない。無音部分はデジタル無音なので固定閾値で足りる
            active |= db > PAD_THRESHOLD_DB
            print(f"{name}: サウンドパッド（{PAD_THRESHOLD_DB:g} dB 超を鳴っている扱い・"
                  f"{np.mean(db > PAD_THRESHOLD_DB) * 100:.1f}%）")
            continue
        p = {q: np.percentile(db, q) for q in (5, 10, 25, 50, 75, 90, 99)}
        floor = p[10]
        thr = floor + a.ratio * (p[90] - floor)
        print(f"{name}: " + " ".join(f"p{q}={v:.1f}" for q, v in p.items())
              + f"  → 閾値 {thr:.1f} dB / 相づち {floor + LOUD_RATIO * (p[90] - floor):.1f} dB")
        loud = floor + LOUD_RATIO * (p[90] - floor)
        hit = db > thr
        # 短い音の塊は物音として捨てる。ただし大きい音は相づち（「うん」）として残す
        m = int(MIN_SPEECH / FRAME)
        edges = np.flatnonzero(np.diff(np.r_[0, hit.astype(np.int8), 0]))
        for s0, e0 in zip(edges[::2], edges[1::2]):
            if e0 - s0 < m and db[s0:e0].max() < loud:
                hit[s0:e0] = False
        active |= hit

    if a.stats:
        return

    # 発話フレームの前後に余白を足す（膨張）
    h = int(HANG / FRAME)
    idx = np.flatnonzero(active)
    grown = np.zeros(n, dtype=bool)
    for d in range(-h, h + 1):
        j = np.clip(idx + d, 0, n - 1)
        grown[j] = True

    # 非発話の連続区間を拾う
    gaps, start = [], None
    for i, v in enumerate(grown):
        if not v and start is None:
            start = i
        elif v and start is not None:
            gaps.append((start * FRAME, i * FRAME))
            start = None
    if start is not None:
        gaps.append((start * FRAME, n * FRAME))
    gaps = [(s, e) for s, e in gaps if e - s >= a.min_gap]

    # 人が「残す」と決めた間を除く。声以外の聞かせたい音（注ぐ音など）は
    # 音量では息・物音と区別できなかった（EP032 3:02 の注ぐ音は床+9〜10dB、
    # EP031 で詰めてよかった沈黙は床+10dB 前後）ので、耳で見つけて指定する
    keep_file = ROOT / a.show / "episodes" / a.episode / "gaps_keep.txt"
    if keep_file.exists():
        marks = []
        for line in keep_file.read_text().splitlines():
            t = line.split("#")[0].strip()
            if t:
                marks.append(sum(float(x) * m for x, m in zip(reversed(t.split(":")), (1, 60, 3600))))
        kept = [(s, e) for s, e in gaps if any(s - 0.5 <= t <= e + 0.5 for t in marks)]
        gaps = [g for g in gaps if g not in kept]
        for s, e in kept:
            print(f"残す（gaps_keep.txt）: {fmt(s)} → {fmt(e)}")

    total = sum(e - s for s, e in gaps)
    print(f"\n{a.min_gap:g}秒以上の間: {len(gaps)}件・合計 {total:.1f}秒"
          f"（0.8秒に詰めると {total - 0.8 * len(gaps):.1f}秒短縮）\n")
    removed = 0.0
    for i, (s, e) in enumerate(gaps, 1):
        # 右端は詰めた後の時刻（通し聴きで位置を探す用）
        print(f"{i:3d}  {fmt(s)} → {fmt(e)}  {e - s:5.2f}s   詰めた後 {fmt(s - removed)}")
        removed += e - s - a.keep

    # 乾杯で注ぐ音は冒頭に入る。そこだけ耳で確かめれば済むように別に出す
    head = [(s, e) for s, e in gaps if s < HEAD_CHECK]
    if head:
        print(f"\n冒頭{HEAD_CHECK / 60:g}分で詰めた間（乾杯の注ぐ音が消えていないか聴く）:")
        removed = 0.0
        for s, e in gaps:
            if s >= HEAD_CHECK:
                break
            print(f"  詰めた後 {fmt(s - removed)}（元 {fmt(s)}・{e - s:.1f}秒 → {a.keep:g}秒）")
            removed += e - s - a.keep
        print("  消えていたら gaps_keep.txt に元の時刻を書いて詰め直す（final ではイントロの長さぶん後ろ）")

    if a.apply:
        win = tuple(map(float, a.window.split("-"))) if a.window else None
        src = Path(a.src) if a.src else ROOT / a.show / "episodes" / a.episode / "mixdown.wav"
        apply(src, gaps, a.keep,
              Path(a.apply), win)


XFADE = 0.2    # つなぎ目のクロスフェード。0.03秒では環境音の切り替わりが耳に残った（EP031試聴）


def apply(src: Path, gaps, keep: float, out: Path, window=None):
    """各間の真ん中を抜き、前後に keep/2 ずつ残して繋ぐ。
    クロスフェードで重なる分だけ余分に残し、聴感上の間が keep になるようにする"""
    import subprocess
    total = sf.info(str(src)).duration
    pos = 0.0
    if window:   # 試聴用に一部だけ書き出す
        pos, total = window
        gaps = [(s, e) for s, e in gaps if s >= pos and e <= total]
    keeps = []
    for s, e in gaps:
        pad = (keep + XFADE) / 2
        keeps.append((pos, s + pad))
        pos = e - pad
    keeps.append((pos, total))
    parts = [f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[k{i}]"
             for i, (s, e) in enumerate(keeps)]
    cur = "k0"
    for i in range(1, len(keeps)):
        nxt = "out" if i == len(keeps) - 1 else f"x{i}"
        parts.append(f"[{cur}][k{i}]acrossfade=d={XFADE}:c1=tri:c2=tri[{nxt}]")
        cur = nxt
    script = out.with_suffix(".filter.txt")
    script.write_text(";\n".join(parts))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src),
                    "-filter_complex_script", str(script), "-map", "[out]", str(out)],
                   check=True)
    script.unlink()
    print(f"\n書き出し: {out}（{(total - (window[0] if window else 0)) / 60:.1f}分 → "
          f"{sf.info(str(out)).duration / 60:.1f}分）")


if __name__ == "__main__":
    main()
