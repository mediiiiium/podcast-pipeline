# podcast-pipeline

> **このリポジトリについて**
> 自分のポッドキャスト制作ワークフロー用に作ったスクリプトです。特定のツール構成（Auphonic / Google Drive / rclone / faster-whisper）に依存しており、そのまま動かすにはそれなりのセットアップが必要です。同じ構成の人はほぼいないと思うので、**フォークして自分の環境に合わせて改造する前提**で参考にしてください。

PodTrak P4などのマルチトラック収録音声を、Auphonic（ノイズ除去・レベル調整・ミックスダウン）→ イントロ/アウトロ結合 → 文字起こしまで一括で処理する自動化スクリプトです。

複数番組に対応しており、番組ごとにディレクトリを分けて管理します。

---

## 必要なもの

- Python 3.9+
- [ffmpeg](https://ffmpeg.org/)（`ffmpeg` と `ffplay` と `ffprobe` が PATH にあること）
- [rclone](https://rclone.org/)（Google Driveアップロードを使う場合）
- [Auphonicアカウント](https://auphonic.com/)（Small プランで月9時間まで無料）
- [faster-whisper](https://github.com/SYSTRAN/faster-whisper)（文字起こしを使う場合）

```bash
pip install requests faster-whisper
```

---

## セットアップ

### 1. リポジトリをクローン

```bash
git clone https://github.com/mediiiiium/podcast-pipeline.git
cd podcast-pipeline
```

### 2. .env を作成

```bash
cp .env.example .env
# .env を編集して AUPHONIC_TOKEN を設定
```

Auphonicのトークンは https://auphonic.com/api/info/ で取得できます。

### 3. 番組ディレクトリを作成

```
my-podcast/
├── config.txt          # 番組設定（下記参照）
├── assets/
│   ├── intro.wav       # イントロ音声
│   └── outro.wav       # アウトロ音声
├── inbox/              # 収録WAVをここに入れる
├── episodes/           # 自動生成される
└── next_episode.txt    # "001" などエピソード番号の初期値
```

**config.txt** の内容（`config.txt.example` を参照）:

```
show_name=あなたの番組名
show_id=your-show-id
```

**next_episode.txt** の初期内容:

```
001
```

---

## 使い方

```bash
# ステップ個別実行
python pipeline.py <番組ディレクトリ名> intake       # inbox/ のWAVを取り込み
python pipeline.py <番組ディレクトリ名> auphonic     # Auphonicで処理
python pipeline.py <番組ディレクトリ名> concat       # イントロ/アウトロ結合
python pipeline.py <番組ディレクトリ名> confirm      # Google Driveアップロード + 連絡文面出力
python pipeline.py <番組ディレクトリ名> transcribe   # 文字起こし（承認済み後）

# 一括実行（intake → auphonic → concat → confirm）
python pipeline.py <番組ディレクトリ名> all

# エピソード指定
python pipeline.py <番組ディレクトリ名> auphonic --episode 005
```

### 各ステップの詳細

| ステップ | 内容 |
|---|---|
| `intake` | `inbox/` のWAVを `episodes/{NNN}/raw/{YYYYMMDD}/` へ移動。収録日はファイル作成日から自動取得 |
| `auphonic` | マイクトラックをAuphonicに送信（ノイズ除去・音量正規化・ミックスダウン）。完了後 `mixdown.wav` をダウンロード |
| `concat` | `intro.wav + mixdown.wav + outro.wav` をクロスフェードで結合 → `final.mp3` |
| `confirm` | `final.mp3` をGoogle Driveにアップロードして共有リンクと連絡文面を出力 |
| `transcribe` | `final.mp3` をfaster-whisperで文字起こし → `transcript.txt` |

### 編集用コマンド

```bash
# 文字起こしを見ながら指定時間付近を再生
python pipeline.py <番組ディレクトリ名> play --at 00:45:12

# 冒頭の「始まりました」を自動検出してイントロ前の無音をカット
python pipeline.py <番組ディレクトリ名> find-start
```

---

## フォルダ構成（自動生成される部分）

```
my-podcast/
└── episodes/
    └── 001/
        ├── raw/
        │   └── 20260601/   # 収録日フォルダ
        │       ├── MIC1.WAV
        │       ├── MIC2.WAV
        │       └── MIC3.WAV
        ├── mixdown.wav     # Auphonic出力
        ├── final.mp3       # イントロ/アウトロ結合済み
        ├── status.txt      # 状態管理
        └── transcript.txt  # Whisper文字起こし
```

### status.txt の状態遷移

`processing` → `確認待ち` → `承認済み` → `配信済み`

---

## Auphonic の設定について

スクリプト内でデフォルトとして設定しているアルゴリズム：

- **音量正規化**: EBU R128、-16 LUFS（Spotify / Apple Podcasts推奨）
- **ノイズ除去・フィルタリング・レベラー**: ON
- **サイレンスカット**: OFF（雰囲気を残すため）
- **フィラー除去**: OFF（友達トーク感を残すため）

用途に応じて `pipeline.py` 内の `algorithms` を編集してください。

---

## Google Drive アップロードについて

`confirm` ステップでは [rclone](https://rclone.org/) を使ってGoogle Driveにアップロードします。

事前に rclone の設定が必要です：

```bash
rclone config
# リモート名 "gdrive" で Google Drive を設定
```

---

## ライセンス

MIT
