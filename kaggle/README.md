# 文字起こしを Kaggle の GPU で回す

Mac（M2・メモリ8GB）では faster-whisper が CPU で動くので、`pipeline.py transcribe` は速さのために beam を 2 に落としています。Kaggle の無料 GPU（T4、週およそ30時間まで）に回すと、beam 5 にしても大幅に速くなります。

## 実測（88分の音声、同じ mp3）

| | Mac（M2・8GB、CPU） | Kaggle T4 |
|---|---|---|
| 設定 | int8・4スレッド・beam 2 | float16・beam 5 |
| 文字起こし | 2518秒（約42分、2.1倍速） | 195秒（約3分、27倍速） |
| モデルの読み込み | 4秒（キャッシュ済み） | 18秒 |

- 固有名詞の誤りは、どちらかがはっきり少ないということはなかった。得られるのは主に待ち時間の短さ
- モデルはどちらも [kotoba-whisper-v2.0-faster](https://huggingface.co/kotoba-tech/kotoba-whisper-v2.0-faster)

## 回し方

1. [Kaggle CLI](https://github.com/Kaggle/kaggle-api) を入れて、API トークンを設定する
2. 音声（mp3 / wav / m4a）を **private** のデータセットとして上げる
   ```bash
   kaggle datasets create -p <音声を入れたフォルダ>   # 初回は dataset-metadata.json が必要（kaggle datasets init）
   ```
3. `kernel-metadata.json.example` を `kernel-metadata.json` にコピーし、`id` と `dataset_sources` を自分のものにする
4. 実行して、結果を取ってくる
   ```bash
   kaggle kernels push -p kaggle
   kaggle kernels status <Kaggleユーザー名>/podcast-transcribe
   kaggle kernels output <Kaggleユーザー名>/podcast-transcribe -p kaggle/out
   ```
5. `<名前>.transcript.txt` を `episodes/{NNN}/transcript.txt` に置けば、`play` / `find-start` でそのまま使える（形式は `pipeline.py` と同じ `[HH:MM:SS] 本文`）

出演者の声をクラウドに上げることになるので、配信前の収録を上げるかどうかは出演者と決めておいてください。

## 動くまでにつまずいた点（2026-12 時点）

- **データセットのマウント先が変わる。** `/kaggle/input/<slug>/` のこともあれば `/kaggle/input/datasets/<user>/<slug>/` のこともあった → `/kaggle/input` の下を再帰的に探す
- **PyAV 19.0.0 で faster-whisper が音声を読めない。** `av.open()` の `metadata_errors` 引数が無くなったため → `av<19` に固定
- **GPU イメージが CUDA 13 で、CTranslate2 が `libcublas.so.12` を見つけられない。** → `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` を pip で入れ、faster-whisper を import する前に ctypes で読み込む（`LD_LIBRARY_PATH` は起動後に変えても効かない）
- **`vad_filter=True` だけで回すと、88分の音声が冒頭の8行しか出なかった。** → kotoba-whisper の公式推奨の `chunk_length=15, condition_on_previous_text=False` にする（`pipeline.py` と同じ）
