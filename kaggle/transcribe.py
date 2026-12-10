# transcribe.py — ポッドキャストの文字起こし（Kaggle GPU）
# 入力: privateデータセット podcast-audio の音声ファイル（mp3/wav/m4a）
# 出力: /kaggle/working/<名前>.transcript.txt（pipeline.py と同じ [HH:MM:SS] 形式）と
#       <名前>.segments.json、所要時間の表示
# Mac側 pipeline.py との比較用に、モデルは kotoba-whisper-v2.0-faster、beam 5。
import glob
import json
import os
import subprocess
import sys
import time

# PyAV 19.0.0 で av.open() の metadata_errors 引数が消え、faster-whisper の decode_audio が落ちる
# （2026-12 時点）。faster-whisper が追従するまで av<19 に固定する
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "faster-whisper", "av<19"], check=True)

# Kaggle の GPU イメージは CUDA 13 で、CTranslate2（CUDA 12 向け）が libcublas.so.12 を
# 見つけられない。CUDA 12 用の cuBLAS / cuDNN を pip で入れ、import 前に読み込んでおく
# （LD_LIBRARY_PATH は起動後に変えても効かないので ctypes で先に載せる）
subprocess.run([sys.executable, "-m", "pip", "install", "-q",
                "nvidia-cublas-cu12", "nvidia-cudnn-cu12==9.*"], check=True)
import ctypes
import importlib.util

pending = []
for pkg in ("nvidia.cublas", "nvidia.cudnn"):
    lib_dir = os.path.join(importlib.util.find_spec(pkg).submodule_search_locations[0], "lib")
    pending += sorted(glob.glob(os.path.join(lib_dir, "lib*.so*")))
for _ in range(len(pending)):  # 依存順がわからないので、載らなかったものを繰り返し試す
    failed = []
    for lib in pending:
        try:
            ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
        except OSError:
            failed.append(lib)
    if not failed or len(failed) == len(pending):
        break
    pending = failed
if pending and failed:
    print("読み込めなかったライブラリ:", failed)

from faster_whisper import WhisperModel

OUT_DIR = "/kaggle/working"
MODEL = "kotoba-tech/kotoba-whisper-v2.0-faster"

# データセットの置き場所は Kaggle 側で変わる（/kaggle/input/<slug> や
# /kaggle/input/datasets/<user>/<slug>）ので、/kaggle/input の下を全部探す
audios = sorted(
    p for ext in ("mp3", "wav", "m4a")
    for p in glob.glob(f"/kaggle/input/**/*.{ext}", recursive=True)
)
print("入力:", audios)
if not audios:
    subprocess.run(["find", "/kaggle/input", "-maxdepth", "4"])
    raise SystemExit("音声が見つかりません: /kaggle/input")

# pipeline.py は音声と一緒に run.json（実行ごとの ID）を上げてくる。出力へそのまま写し、
# Mac 側が「今回上げた音声の結果か」を確かめられるようにする（前回の出力や、
# 反映前の古いデータセット版を掴んだ実行を取り違えないため）
import shutil
for run_json in glob.glob("/kaggle/input/**/run.json", recursive=True):
    shutil.copy(run_json, os.path.join(OUT_DIR, "run.json"))
    print("run.json:", open(run_json).read().strip())

t0 = time.time()
model = WhisperModel(MODEL, device="cuda", compute_type="float16")
print(f"モデル読み込み: {time.time() - t0:.1f}秒")

for path in audios:
    name = os.path.splitext(os.path.basename(path))[0]
    t1 = time.time()
    # chunk_length=15 + condition_on_previous_text=False は kotoba（蒸留モデル）の公式推奨で、
    # Mac 側 pipeline.py と同じ。これがないと出だし数十秒だけ出て残りが抜ける（v5 で 88分→8行）。
    # Mac との違いは beam_size（Mac は速度のため 2）だけにする
    segments, info = model.transcribe(path, language="ja", beam_size=5,
                                      chunk_length=15, condition_on_previous_text=False)
    rows = [
        {"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()}
        for s in segments
    ]
    elapsed = time.time() - t1
    with open(os.path.join(OUT_DIR, f"{name}.transcript.txt"), "w", encoding="utf-8") as f:
        for r in rows:
            # pipeline.py の transcript.txt と同じ形式にして、play / find-start でそのまま使えるようにする
            t = int(r["start"])
            f.write(f"[{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}] {r['text']}\n")
    with open(os.path.join(OUT_DIR, f"{name}.segments.json"), "w", encoding="utf-8") as f:
        json.dump({"audio": name, "duration_sec": info.duration, "segments": rows},
                  f, ensure_ascii=False, indent=1)
    print(f"{name}: 音声 {info.duration / 60:.1f}分 / 文字起こし {elapsed:.1f}秒 "
          f"（{info.duration / max(elapsed, 0.1):.1f}倍速）")

print(f"合計: {time.time() - t0:.1f}秒")
