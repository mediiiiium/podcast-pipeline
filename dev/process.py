#!/usr/bin/env python3
"""ローカル音声処理パイプライン（Auphonic代替・無料）

マルチトラックWAV → highpass → DeepFilterNet denoise（チャンク並列）
→ dynaudnorm レベラー → amix → loudnorm 2-pass (-16 LUFS / -1.5 dBTP)
→ mixdown.wav 互換の 48kHz WAV を出力。

出力は pipeline.py の concat 以降（confirm / transcribe / ショーノート生成）に
そのまま渡せる形式。Auphonic ステップの差し替えのみで下流は無変更。

使い方:
  .venv/bin/python process.py MIC1.WAV MIC2.WAV MIC3.WAV -o out/mixdown_local.wav
"""
import argparse
import gc
import json
import multiprocessing as mp
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

CHUNK_SEC = 180          # 3分。denoiseのピークメモリはチャンク長に比例するため、
                         # 8GB RAM機では短めに保つ（10分×複数並列はスワップ地獄でMacが固まる）
HIGHPASS_HZ = 80         # 低域ゴロつき・机振動の除去
ATTEN_LIM_DB = 18.0      # denoise の最大抑圧量。かけすぎ防止（雰囲気温存）
BLEND_RAW = 0.25         # wet/dry: raw を25%混ぜ戻す（立ち上がりの引っ込み・環境音の消失を緩和）
LOUDNESS_I = -16.0       # EBU R128 ポッドキャスト標準
LOUDNESS_TP = -1.5
LOUDNESS_LRA = 11.0
LEVELER = "dynaudnorm=f=500:g=31:p=0.9:m=8"  # 控えめなレベラー（ゲートなし・雰囲気優先）


def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode != 0:
        sys.exit(f"コマンド失敗: {' '.join(map(str, cmd))}\n{r.stderr[-2000:]}")
    return r


def ffprobe_duration(path):
    r = run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)])
    return float(r.stdout.strip())


def denoise_worker_init():
    os.nice(5)
    import torch
    torch.set_num_threads(2)
    global _MODEL, _STATE, _SR
    from df.enhance import init_df
    _MODEL, _STATE, _ = init_df(log_level="WARNING")
    _SR = _STATE.sr()


def denoise_chunk(paths):
    src, dst = paths
    from df.enhance import enhance, load_audio, save_audio
    audio, _ = load_audio(str(src), sr=_SR)
    enhanced = enhance(_MODEL, _STATE, audio, atten_lim_db=ATTEN_LIM_DB)
    n = min(enhanced.shape[-1], audio.shape[-1])
    blended = (1.0 - BLEND_RAW) * enhanced[..., :n] + BLEND_RAW * audio[..., :n]
    # DFN出力はフルスケールを僅かに超えることがあり、df.io.save_audio の
    # int16変換 `(x * 32768).to(int16)` がオーバーフローで折り返して
    # 全振幅スパイク（バチバチ音）になる。保存前のクランプが必須
    blended = blended.clamp(-1.0, 32767 / 32768)
    save_audio(str(dst), blended, _SR)
    del audio, enhanced, blended
    gc.collect()
    return dst


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tracks", nargs="+", help="入力WAV（トラックごと）")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--workdir", default=None, help="中間ファイル置き場（既定: 出力先/work）")
    ap.add_argument("--jobs", type=int, default=2,
                    help="denoise並列プロセス数（8GB RAM機では2まで。増やすとスワップでMacが固まる）")
    ap.add_argument("--keep-work", action="store_true", help="中間ファイルを残す")
    ap.add_argument("--pad", action="append", default=[],
                    help="P4 のサウンドパッド（効果音・BGM）トラック。denoise・レベラーを通さず"
                         "そのままミックスに足す（音楽に DeepFilterNet をかけると崩れるため）")
    args = ap.parse_args()

    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(args.workdir).resolve() if args.workdir else out.parent / "work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    tracks = [Path(t).resolve() for t in args.tracks]
    for t in tracks:
        if not t.exists():
            sys.exit(f"入力が見つからない: {t}")
    total_dur = ffprobe_duration(tracks[0])
    t0 = time.time()
    stage_times = {}

    # 1) highpass + 48kHz 変換
    print(f"[1/5] highpass {HIGHPASS_HZ}Hz + 48kHz変換 ({len(tracks)}トラック)", flush=True)
    t = time.time()
    prepped = []
    for i, src in enumerate(tracks, 1):
        dst = work / f"track{i}_48k.wav"
        run(["ffmpeg", "-y", "-i", str(src),
             "-af", f"highpass=f={HIGHPASS_HZ}",
             "-ar", "48000", "-c:a", "pcm_s16le", str(dst)])
        prepped.append(dst)
    stage_times["prep"] = time.time() - t

    # 2) チャンク分割
    print(f"[2/5] チャンク分割 ({CHUNK_SEC}秒単位)", flush=True)
    t = time.time()
    jobs = []          # (chunk_src, chunk_dst)
    track_chunks = []  # トラックごとの denoise 済みチャンクリスト
    for i, src in enumerate(prepped, 1):
        cdir = work / f"track{i}_chunks"
        cdir.mkdir()
        run(["ffmpeg", "-y", "-i", str(src), "-f", "segment",
             "-segment_time", str(CHUNK_SEC), "-c", "copy",
             str(cdir / "c%04d.wav")])
        chunks = sorted(cdir.glob("c*.wav"))
        dsts = [cdir / f"dn_{c.name}" for c in chunks]
        jobs += list(zip(chunks, dsts))
        track_chunks.append(dsts)
    stage_times["split"] = time.time() - t

    # 3) DeepFilterNet denoise（並列）
    print(f"[3/5] denoise: {len(jobs)}チャンクを{args.jobs}並列で処理"
          f"（atten_lim={ATTEN_LIM_DB}dB, raw {int(BLEND_RAW*100)}%ブレンド）", flush=True)
    t = time.time()
    done = 0
    # maxtasksperchild: 数チャンクごとにワーカーを作り直し、torchが溜め込んだ
    # メモリをOSへ返させる（モデル再ロード数秒 << スワップによる全体停止）
    with mp.Pool(args.jobs, initializer=denoise_worker_init,
                 maxtasksperchild=6) as pool:
        for _ in pool.imap_unordered(denoise_chunk, jobs):
            done += 1
            el = time.time() - t
            print(f"  {done}/{len(jobs)} チャンク完了 ({el/60:.1f}分経過)", flush=True)
    stage_times["denoise"] = time.time() - t

    # 4) チャンク結合 → レベラー
    print(f"[4/5] チャンク結合 + レベラー ({LEVELER.split('=')[0]})", flush=True)
    t = time.time()
    leveled = []
    for i, dsts in enumerate(track_chunks, 1):
        lst = work / f"track{i}_concat.txt"
        lst.write_text("".join(f"file '{d}'\n" for d in dsts))
        joined = work / f"track{i}_dn.wav"
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst),
             "-c", "copy", str(joined)])
        lvl = work / f"track{i}_lvl.wav"
        run(["ffmpeg", "-y", "-i", str(joined), "-af", LEVELER,
             "-c:a", "pcm_s16le", str(lvl)])
        leveled.append(lvl)
    stage_times["leveler"] = time.time() - t

    # サウンドパッドは加工せず 48kHz モノラルに揃えるだけ（ミックスがモノラルのため）
    for i, src in enumerate(args.pad, 1):
        dst = work / f"pad{i}_48k.wav"
        run(["ffmpeg", "-y", "-i", str(Path(src).resolve()), "-ac", "1",
             "-ar", "48000", "-c:a", "pcm_s16le", str(dst)])
        leveled.append(dst)
        print(f"  サウンドパッド: {Path(src).name}（加工なしでミックス）", flush=True)

    # 5) ミックス → loudnorm 2-pass
    print(f"[5/5] ミックス + loudnorm 2-pass ({LOUDNESS_I} LUFS / {LOUDNESS_TP} dBTP)", flush=True)
    t = time.time()
    mixed = work / "mixed_f32.wav"
    inputs = []
    for l in leveled:
        inputs += ["-i", str(l)]
    run(["ffmpeg", "-y", *inputs,
         "-filter_complex", f"amix=inputs={len(leveled)}:normalize=0:duration=longest",
         "-c:a", "pcm_f32le", str(mixed)])  # float32でクリップ回避、正規化はloudnormに委ねる

    ln = f"loudnorm=I={LOUDNESS_I}:TP={LOUDNESS_TP}:LRA={LOUDNESS_LRA}"
    r = subprocess.run(["ffmpeg", "-y", "-i", str(mixed),
                        "-af", f"{ln}:print_format=json", "-f", "null", "-"],
                       capture_output=True, text=True)
    j = r.stderr[r.stderr.rfind("{"):r.stderr.rfind("}") + 1]
    m = json.loads(j)
    pass2 = (f"{ln}:measured_I={m['input_i']}:measured_TP={m['input_tp']}"
             f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
             f":offset={m['target_offset']}:linear=true")
    run(["ffmpeg", "-y", "-i", str(mixed), "-af", pass2,
         "-ar", "48000", "-c:a", "pcm_s16le", str(out)])
    stage_times["mix_loudnorm"] = time.time() - t

    if not args.keep_work:
        shutil.rmtree(work)

    total = time.time() - t0
    print("\n=== 完了 ===", flush=True)
    print(f"出力: {out}", flush=True)
    print(f"素材長: {total_dur/60:.1f}分 x {len(tracks)}トラック", flush=True)
    for k, v in stage_times.items():
        print(f"  {k}: {v/60:.1f}分", flush=True)
    print(f"合計: {total/60:.1f}分（実時間比 {total_dur/total:.2f}x）", flush=True)


if __name__ == "__main__":
    main()
