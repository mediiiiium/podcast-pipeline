# ローカル音声処理（local / gaps）

`pipeline.py` の `local` と `gaps` から呼ばれるスクリプトです。単体でも動きます。

| ファイル | 役割 |
|---|---|
| `process.py` | マルチトラックWAV → ノイズ除去・レベラー・ミックス・-16 LUFS → `mixdown_詰め前.wav` |
| `gaps.py` | 各マイクの音量から「誰も喋っていない2秒以上の間」を見つけ、0.8秒に詰めて `mixdown.wav` を作る |
| `requirements.txt` | 上の2つが使うライブラリ（`dev/.venv` に入れる） |

## 処理の流れ（process.py）

```
raw WAV (MIC1〜4)
  → [ffmpeg] highpass 80Hz + 48kHz 変換        # 低域のゴロつき・机の振動を落とす
  → [DeepFilterNet3] ノイズ除去                 # 最大18dB、元の音を25%混ぜ戻して雰囲気を残す
  → [ffmpeg dynaudnorm] トラックごとのレベラー
  → [ffmpeg amix] ミックスダウン（SOUND_PAD はノイズ除去せずに混ぜる）
  → [ffmpeg loudnorm 2-pass] -16 LUFS / -1.5 dBTP
```

## つまずいた点

- **DeepFilterNet の出力をそのまま int16 で保存すると音が割れる。** 出力はフルスケールをわずかに超えることがあり（実測で最大 1.0076）、int16 に変換するときにクランプしないと値が反対側へ折り返して「バチバチ」という音になる。保存前に `clamp(-1.0, 32767/32768)` が必要（`process.py` で対応済み）
- **メモリ8GBでは並列にしすぎると Mac ごと固まる。** ノイズ除去のピークメモリは区切りの長さに比例するので、3分ずつに区切り、`pipeline.py` からは1並列で呼んでいる
- **ミックス後の音では無音を見つけられない。** 環境音に埋もれるので、`gaps.py` は各マイクの raw で「全員が自分の声の大きさを下回っている区間」を間とみなす。乾杯で注ぐ音のような聞かせたい物音は音量では見分けられなかったので、`gaps_keep.txt` に人が時刻を書く

## 単体で使う

```bash
dev/.venv/bin/python dev/process.py MIC1.WAV MIC2.WAV MIC3.WAV -o out.wav
dev/.venv/bin/python dev/gaps.py <番組> <エピソード番号> --stats   # 音量の分布だけ見る
dev/.venv/bin/python dev/gaps.py <番組> <エピソード番号>           # 詰める間の一覧
```
