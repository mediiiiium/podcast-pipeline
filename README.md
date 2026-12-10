# podcast-pipeline

> **このリポジトリについて**
> 自分のポッドキャスト制作ワークフロー用に作ったスクリプトです。特定のツール構成（PodTrak P4 / DeepFilterNet / Google Drive / rclone / faster-whisper）に依存しており、そのまま動かすにはそれなりのセットアップが必要です。同じ構成の人はほぼいないと思うので、**フォークして自分の環境に合わせて改造する前提**で参考にしてください。

PodTrak P4 などのマルチトラック収録音声を、ノイズ除去・レベル調整・ミックスダウン → 間を詰める → イントロ/アウトロ結合 → 文字起こしまで一括で処理する自動化スクリプトです。

複数番組に対応しており、番組ごとにディレクトリを分けて管理します。

## 版ごとの変更

| 版 | 内容 |
|---|---|
| 2.2 | `transcribe` が Kaggle の GPU を直接使うようにした（上げる・待つ・受け取るまで自動）。GPU の順番待ちが15分を超えたら Mac に切り替える。Kaggle を設定していなければ従来どおり Mac |
| 2.1 | 文字起こしを Kaggle の無料 GPU（T4）で回せるようにした（`kaggle/`）。88分の音声で、Mac（M2・8GB）の約42分が約3分になる |
| 2.0 | 音声の後処理を Auphonic から無料のローカル処理（DeepFilterNet + ffmpeg）に切り替え。間を詰める `gaps`、サウンドパッド対応、配信済みにする `archive`、通し聴き前の自動チェックを追加。文字起こしを日本語特化の kotoba-whisper にし、中断からの再開に対応 |
| 1.0 | 最初の公開版（Auphonic で後処理） |

---

## 必要なもの

- Python 3.9+
- [ffmpeg](https://ffmpeg.org/)（`ffmpeg` と `ffplay` と `ffprobe` が PATH にあること）
- [rclone](https://rclone.org/)（Google Drive へのアップロードを使う場合）
- [faster-whisper](https://github.com/SYSTRAN/faster-whisper)（文字起こしを使う場合）
- [Auphonic アカウント](https://auphonic.com/)（任意。ローカル処理で対処できない素材用の予備）

```bash
pip install requests faster-whisper

# 音声の後処理（local / gaps）用の環境。torch を含むので数GBになります
python3 -m venv dev/.venv
dev/.venv/bin/pip install -r dev/requirements.txt
```

---

## セットアップ

### 1. リポジトリをクローン

```bash
git clone https://github.com/mediiiiium/podcast-pipeline.git
cd podcast-pipeline
```

### 2. .env を作成（Auphonic を使う場合だけ）

```bash
cp .env.example .env
# .env を編集して AUPHONIC_TOKEN を設定
```

### 3. 番組ディレクトリを作成

```
my-podcast/
├── config.txt          # 番組設定（config.txt.example を参照）
├── assets/
│   ├── intro.wav       # イントロ音声
│   └── outro.wav       # アウトロ音声
├── inbox/              # 収録WAVをここに入れる
├── episodes/           # 自動生成される
└── next_episode.txt    # "001" などエピソード番号の初期値
```

---

## 使い方

```bash
# ステップ個別実行
python pipeline.py <番組> intake       # inbox/ のWAVを取り込み
python pipeline.py <番組> local        # ローカルで音声後処理（1時間の素材で10〜15分）→ 自動で gaps
python pipeline.py <番組> gaps         # 間を詰め直す（gaps_keep.txt を直したとき）
python pipeline.py <番組> concat       # イントロ/アウトロ結合 → 自動チェック
python pipeline.py <番組> confirm      # Google Drive にアップロード + 連絡文面を出力
python pipeline.py <番組> transcribe   # 文字起こし
python pipeline.py <番組> archive      # 配信済みにして Drive のアーカイブへ移動

# 一括実行（intake → local → gaps → concat）
python pipeline.py <番組> all

# エピソード指定
python pipeline.py <番組> concat --episode 005

# 予備: Auphonic で後処理（無料プランはマルチトラック20分までなので、長い回はクレジット購入が必要）
python pipeline.py <番組> auphonic
```

### 各ステップの詳細

| ステップ | 内容 |
|---|---|
| `intake` | `inbox/` のWAVを `episodes/{NNN}/raw/{YYYYMMDD}/` へ移動。収録日はファイル作成日から自動取得 |
| `local` | マイクトラックごとに highpass → DeepFilterNet でノイズ除去 → レベラー → ミックス → -16 LUFS に正規化。`SOUND_PAD*.WAV`（効果音・BGM）はノイズ除去をかけずにミックスする。詳しくは [dev/README.md](dev/README.md) |
| `gaps` | 誰も喋っていない2秒以上の間を0.8秒に詰めて `mixdown.wav` を作る。判定はミックス前の各マイクで行う。残したい間（乾杯で注ぐ音など）は `gaps_keep.txt` に時刻を書く。詰めたくない回は `--no-gaps` |
| `concat` | `intro.wav + mixdown.wav + outro.wav` をクロスフェードで結合 → `final.mp3`。収録中にサウンドパッドでイントロ/アウトロを流した回は自動で外す（`--intro` / `--no-intro` などで上書き可）。最後に全編を走査して、長い無音・音割れ・ラウドネスの異常を `audio_scan.txt` に書く |
| `confirm` | `final.mp3` を Google Drive の確認用フォルダにアップロードし、共有リンクと連絡文面を出力 |
| `transcribe` | `final.mp3` を kotoba-whisper で文字起こし → `transcript.txt`。Kaggle を設定していれば GPU で回す（[kaggle/README.md](kaggle/README.md)）。Mac で回すとき（`--local` か Kaggle 未設定）は、途中で止まっても次に実行すると続きから再開する（`--restart` で最初から） |
| `archive` | `final.mp3` / `transcript.txt` / `shownotes.md` を Drive のアーカイブにコピーし、サイズが一致したらローカルから消す |

### 編集用コマンド

```bash
# 文字起こしを見ながら指定時間付近を再生
python pipeline.py <番組> play --at 00:45:12

# 冒頭の「始まりました」を自動検出してイントロ前の無音をカット
python pipeline.py <番組> find-start
```

### gaps_keep.txt

詰めたくない間の時刻（`mixdown_詰め前.wav` での時刻）を1行に1つ書きます。`#` 以降はコメントです。

```
3:02   # 乾杯で注ぐ音
```

---

## フォルダ構成（自動生成される部分）

```
my-podcast/
└── episodes/
    └── 001/
        ├── raw/
        │   └── 20260601/        # 収録日フォルダ
        │       ├── MIC1.WAV
        │       ├── MIC2.WAV
        │       └── SOUND_PAD.WAV
        ├── mixdown_詰め前.wav   # local / auphonic の出力
        ├── mixdown.wav          # 間を詰めたもの
        ├── final.mp3            # イントロ/アウトロ結合済み
        ├── audio_scan.txt       # 自動チェックの結果
        ├── status.txt           # 状態管理
        └── transcript.txt       # 文字起こし
```

### status.txt の状態遷移

`processing` → `音声チェック待ち`（concat 後。自分で通しで聴く）→ `承認済み`（confirm 後。ゲスト確認がある番組は `ゲスト確認待ち` を挟む）→ `配信済み`（archive 後）

---

## 音声の後処理について

`local` は Auphonic と同じ工程を、公開の OSS と公開標準（DeepFilterNet・ffmpeg・EBU R128）だけで行います。

- **音量正規化**: EBU R128、-16 LUFS / トゥルーピーク -1.5 dBTP
- **ノイズ除去**: 抑えすぎないよう、最大18dB・元の音を25%混ぜ戻す（笑い声や環境音を残すため）
- **サイレンスカット・フィラー除去**: しない（会話の雰囲気を残すため。長い間だけ `gaps` で詰める）
- メモリ8GBの Mac でも固まらないよう、3分ごとに区切って1並列で処理する

---

## 文字起こしを Kaggle の GPU で回す（2.1〜）

Mac の CPU だと、88分の音声の文字起こしに約42分かかります。Kaggle の無料 GPU（T4）なら約3分で、精度を上げる設定（beam 5）にもできます。2.2 から `transcribe` が Kaggle との往復を自動でやります。ただし GPU の順番待ちが長い日があり（夕方に46分待ったことがある）、15分を超えたら Mac に切り替えます。手順と、動くまでにつまずいた点は [kaggle/README.md](kaggle/README.md) にあります。

| | Mac（M2・8GB、CPU） | Kaggle T4 |
|---|---|---|
| 設定 | int8・4スレッド・beam 2 | float16・beam 5 |
| 88分の音声 | 約42分（2.1倍速） | 約3分（27倍速） |

---

## Google Drive アップロードについて

`concat` / `confirm` / `archive` は [rclone](https://rclone.org/) で Google Drive にアップロードします。

```bash
rclone config
# リモート名 "gdrive" で Google Drive を設定
```

アップロード先のフォルダ ID は `config.txt` に書きます（`config.txt.example` を参照）。書いていない項目のアップロードは行いません（`check_folder_id` が無ければ通し聴き用のアップロードを飛ばす、など）。

---

## ライセンス

MIT
