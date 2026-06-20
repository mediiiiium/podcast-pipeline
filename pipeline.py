#!/usr/bin/env python3
"""ポッドキャスト後処理パイプライン

使い方:
  python pipeline.py <show> <step> [options]

  show:  craft-beer | dig-us-out
  step:  intake | auphonic | concat | confirm | all

例:
  python pipeline.py craft-beer intake
  python pipeline.py craft-beer auphonic   # トークンは .env から自動読み込み
  python pipeline.py craft-beer concat
  python pipeline.py craft-beer confirm
  python pipeline.py craft-beer all
"""

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

PODCAST_ROOT = Path(__file__).parent
AUPHONIC_API = "https://auphonic.com/api"
CROSSFADE_DUR = 2.0  # イントロ↔本編・本編↔アウトロ クロスフェード秒数


def load_env() -> None:
    env_file = PODCAST_ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

load_env()


# ── ユーティリティ ────────────────────────────────────────────────────────────

def load_config(show_dir: Path) -> dict:
    config = {}
    for line in (show_dir / "config.txt").read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            config[k.strip()] = v.strip()
    return config


def get_next_episode(show_dir: Path) -> str:
    return (show_dir / "next_episode.txt").read_text().strip()


def bump_episode(show_dir: Path, current: str) -> None:
    next_num = str(int(current) + 1).zfill(len(current))
    (show_dir / "next_episode.txt").write_text(next_num + "\n")


def latest_episode_dir(show_dir: Path) -> Path:
    episodes = sorted(
        d for d in (show_dir / "episodes").iterdir()
        if d.is_dir() and d.name.isdigit()
    )
    if not episodes:
        sys.exit("episodes/ にフォルダがありません。先に intake を実行してください")
    return episodes[-1]


# ── Step 1: intake ────────────────────────────────────────────────────────────

def _birthtime(f: Path) -> float:
    """ファイル作成時刻を返す（Linux では mtime にフォールバック）"""
    st = f.stat()
    return getattr(st, "st_birthtime", st.st_mtime)


def _file_date(f: Path) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(_birthtime(f)).strftime("%Y%m%d")


def normalize_wav_name(name: str) -> str:
    """「MIC1のコピー.WAV」→「MIC1.WAV」のようにコピー suffix を除去"""
    import re
    return re.sub(r'のコピー(\d*)', '', name)


def cmd_intake(show_dir: Path) -> Path:
    """inbox/ の WAV ファイルを 1 エピソードとして episodes/{NNN}/raw/ へ移動"""
    inbox = show_dir / "inbox"
    wav_files = sorted(inbox.glob("*.WAV")) + sorted(inbox.glob("*.wav"))

    if not wav_files:
        sys.exit("inbox/ に WAV ファイルが見つかりません")

    rec_date = _file_date(min(wav_files, key=_birthtime))

    print(f"\n収録ファイル（{len(wav_files)} 本）:")
    for f in wav_files:
        print(f"  {f.name}  [{_file_date(f)}]")

    answer = input(f"\n1エピソードとして取り込みますか？ 日付: {rec_date} [Y/n/日付変更(d)]: ").strip().lower()
    if answer == "n":
        sys.exit("中止しました")
    if answer == "d":
        rec_date = input("日付を入力してください（例: 20260609）: ").strip()

    episode_num = get_next_episode(show_dir)
    episode_dir = show_dir / "episodes" / episode_num
    raw_dir = episode_dir / "raw" / rec_date
    raw_dir.mkdir(parents=True, exist_ok=True)

    for wav in wav_files:
        dest_name = normalize_wav_name(wav.name)
        shutil.move(str(wav), str(raw_dir / dest_name))

    (episode_dir / "status.txt").write_text("processing\n")
    bump_episode(show_dir, episode_num)

    print(f"取り込み完了: {episode_dir.relative_to(PODCAST_ROOT)}/raw/{rec_date}/ ({len(wav_files)} ファイル)")
    return episode_dir


# ── Step 2: Auphonic ──────────────────────────────────────────────────────────

def auphonic_request(method: str, path: str, token: str, **kwargs):
    try:
        import requests
    except ImportError:
        sys.exit("requests が必要です: pip install requests")

    headers = {"Authorization": f"Bearer {token}"}
    resp = getattr(requests, method)(
        f"{AUPHONIC_API}{path}", headers=headers, **kwargs
    )
    resp.raise_for_status()
    return resp.json()


def cmd_auphonic(episode_dir: Path, token: str) -> None:
    """raw/ のマイクトラックを Auphonic に送信し mixdown.wav を取得"""
    raw_subdirs = sorted(d for d in (episode_dir / "raw").iterdir() if d.is_dir())
    if not raw_subdirs:
        sys.exit("raw/ が空です")

    # 日付フォルダ内のWAVを収集
    raw_dir = raw_subdirs[0]
    wav_files = sorted(raw_dir.glob("*.WAV")) + sorted(raw_dir.glob("*.wav"))
    if not wav_files:
        sys.exit(f"WAVファイルが見つかりません: {raw_dir}")

    print(f"トラック数: {len(wav_files)}")
    for f in wav_files:
        print(f"  {f.name}")

    # プロダクション作成
    payload = {
        "output_basename": "mixdown",
        "output_files": [{"format": "wav"}],
        "algorithms": {
            "normloudness": True,
            "loudnesstarget": -16,    # EBU R128 (Spotify / Apple Podcasts)
            "denoise": True,
            "filtering": True,
            "leveler": True,
            "silence_cutter": False,  # サイレンスカットOFF（雰囲気を優先）
            "filler_cutter": False,   # フィラー除去OFF（友達トーク雰囲気を優先）
        },
        "multi_input_files": [
            {"id": f.stem, "identifier": f.stem, "type": "multitrack"}
            for f in wav_files
        ],
    }
    prod = auphonic_request("post", "/productions.json", token, json=payload)
    uuid = prod["data"]["uuid"]
    print(f"\nプロダクション作成: {uuid}")

    # ファイルアップロード（マルチトラックはtrack IDをフィールド名に使う）
    try:
        import requests
    except ImportError:
        sys.exit("requests が必要です: pip install requests")

    for wav in wav_files:
        print(f"アップロード中: {wav.name} ...", end=" ", flush=True)
        with open(wav, "rb") as f:
            auphonic_request(
                "post", f"/production/{uuid}/upload.json", token,
                files={wav.stem: (wav.name, f)}
            )
        print("完了")

    # 処理開始
    auphonic_request("post", f"/production/{uuid}/start.json", token)
    print("\nAuphonic 処理開始... (完了まで数分〜数十分かかります)")

    # 完了待ちポーリング（最大120分）
    # status codes: 0=File Upload, 1=Waiting, 2=Error, 3=Done, 4=Audio Processing,
    #   5=Encoding, 6=Transfer, 7=Mono Mixdown, 8=Split, 9=Incomplete, 12=Incoming Transfer, ...
    MAX_ATTEMPTS = 240  # 30秒 × 240 = 120分
    for _ in range(MAX_ATTEMPTS):
        data = auphonic_request("get", f"/production/{uuid}.json", token)["data"]
        st = data["status"]
        label = data.get("status_string", st)
        print(f"  [{label}]")
        if st == 3:  # Done
            break
        if st == 2:  # Error
            sys.exit(f"Auphonic エラー: {data.get('error_message', '不明')}")
        time.sleep(30)
    else:
        sys.exit("タイムアウト: 120分以内に Auphonic が完了しませんでした")

    # mixdown.wav ダウンロード
    out_files = data.get("output_files", [])
    wav_out = next((f for f in out_files if f.get("format") == "wav"), None)
    if not wav_out:
        sys.exit("出力WAVファイルが見つかりません")

    print("mixdown.wav ダウンロード中...")
    dest = episode_dir / "mixdown.wav"
    with requests.get(
        wav_out["download_url"],
        headers={"Authorization": f"Bearer {token}"},
        stream=True
    ) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8 * 1024 * 1024):
                f.write(chunk)
    print(f"完了 → {dest.relative_to(PODCAST_ROOT)}")


# ── Step 3: concat ────────────────────────────────────────────────────────────

def cmd_concat(show_dir: Path, episode_dir: Path) -> None:
    """intro.wav + mixdown.wav + outro.wav → final.mp3"""
    intro   = show_dir / "assets" / "intro.wav"
    outro   = show_dir / "assets" / "outro.wav"
    mixdown = episode_dir / "mixdown.wav"
    final   = episode_dir / "final.mp3"

    for f in [intro, outro, mixdown]:
        if not f.exists():
            sys.exit(f"ファイルが見つかりません: {f}")

    subprocess.run([
        "ffmpeg", "-y",
        "-i", str(intro),
        "-i", str(mixdown),
        "-i", str(outro),
        "-filter_complex",
        "[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a0];"
        "[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a1];"
        "[2:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a2];"
        f"[a0][a1]acrossfade=d={CROSSFADE_DUR}:c1=tri:c2=tri[cf1];"
        f"[cf1][a2]acrossfade=d={CROSSFADE_DUR}:c1=tri:c2=tri[out]",
        "-map", "[out]",
        "-c:a", "libmp3lame", "-b:a", "128k",
        str(final)
    ], check=True)
    print(f"final.mp3 生成完了: {final.relative_to(PODCAST_ROOT)}")


# ── Step 4: confirm ───────────────────────────────────────────────────────────

def gdrive_upload(local_path: Path, remote_folder: str) -> str:
    """Google Drive にアップロードして共有リンクを返す"""
    remote = f"gdrive:{remote_folder}/{local_path.name}"

    print(f"Google Drive にアップロード中: {remote} ...", end=" ", flush=True)
    result = subprocess.run(
        ["rclone", "copy", str(local_path), f"gdrive:{remote_folder}"],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        sys.exit(f"アップロード失敗:\n{result.stderr}")
    print("完了")

    # 共有リンクを取得
    result = subprocess.run(
        ["rclone", "link", remote],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        sys.exit(f"リンク取得失敗:\n{result.stderr}")
    return result.stdout.strip()


def cmd_confirm(show_dir: Path, episode_dir: Path) -> None:
    """final.mp3 を _confirmation/ にコピー・Drive アップロードし、連絡文面を出力"""
    config    = load_config(show_dir)
    show_name = config["show_name"]
    ep_num    = episode_dir.name

    # raw/ 内の日付フォルダ名から収録日を取得
    raw_subdirs = sorted(d for d in (episode_dir / "raw").iterdir() if d.is_dir())
    rec_date = raw_subdirs[0].name[:8] if raw_subdirs else "unknown"

    filename = f"{show_name}_第{ep_num}回_確認用_{rec_date}.mp3"

    # ローカルにコピー
    dest = PODCAST_ROOT / "_confirmation" / filename
    shutil.copy(str(episode_dir / "final.mp3"), str(dest))

    # Google Drive にアップロードして共有リンク取得
    drive_url = gdrive_upload(dest, "_confirmation")

    (episode_dir / "status.txt").write_text("確認待ち\n")

    print(f"\n共有リンク: {drive_url}")
    print("\n" + "=" * 60)
    print("連絡文面（そのままコピーして送信）")
    print("=" * 60)
    print(f"""
お疲れさまです！第{ep_num}回の確認用ファイルをGoogleドライブにアップしました。

{drive_url}

内容確認の上、OKであればその旨ご連絡ください。
修正箇所があれば、時間（例: 12:34）と内容を教えていただければ対応します。
""")


# ── Step 5: transcribe ───────────────────────────────────────────────────────

def cmd_transcribe(episode_dir: Path, force: bool = False) -> None:
    """final.mp3 を Whisper で文字起こし → transcript.txt"""
    final = episode_dir / "final.mp3"
    if not final.exists():
        sys.exit(f"final.mp3 が見つかりません: {final}")

    status = (episode_dir / "status.txt").read_text().strip()
    if status not in ("承認済み", "配信済み") and not force:
        print(f"警告: status が '{status}' です（通常は承認済み後に実行）")
        answer = input("続けますか？ [y/N]: ").strip().lower()
        if answer != "y":
            sys.exit("中止しました")

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        sys.exit("faster-whisper が必要です: pip3 install faster-whisper")

    print("Whisper モデルを読み込み中... (初回はダウンロードが発生します)")
    model = WhisperModel("large-v3", device="auto", compute_type="auto")

    print("文字起こし中...")
    segments, info = model.transcribe(str(final), language="ja", beam_size=5)

    print(f"検出言語: {info.language} (確信度: {info.language_probability:.0%})")

    transcript_path = episode_dir / "transcript.txt"
    with open(transcript_path, "w") as f:
        for segment in segments:
            start = int(segment.start)
            h, m, s = start // 3600, (start % 3600) // 60, start % 60
            timestamp = f"[{h:02d}:{m:02d}:{s:02d}]"
            line = f"{timestamp} {segment.text.strip()}"
            print(line)
            f.write(line + "\n")

    print(f"\n文字起こし完了: {transcript_path.relative_to(PODCAST_ROOT)}")


# ── Step 6: play ─────────────────────────────────────────────────────────────

def cmd_play(episode_dir: Path, at) -> None:
    """transcript.txt を表示しながら指定時間の前後1分を ffplay で再生"""
    final = episode_dir / "final.mp3"
    transcript = episode_dir / "transcript.txt"

    if not final.exists():
        sys.exit(f"final.mp3 が見つかりません: {final}")

    if at is None:
        sys.exit("--at で時間を指定してください（例: --at 00:45:12）")

    # HH:MM:SS → 秒に変換
    parts = at.split(":")
    if len(parts) == 3:
        total_sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    elif len(parts) == 2:
        total_sec = int(parts[0]) * 60 + int(parts[1])
    else:
        sys.exit("時間の形式が不正です（例: 00:45:12 または 45:12）")

    start_sec = max(0, total_sec - 30)
    duration = 120  # 前後合わせて2分再生

    # 周辺のトランスクリプトを表示
    if transcript.exists():
        print("\n─── 周辺トランスクリプト ───")
        for line in transcript.read_text().splitlines():
            # [HH:MM:SS] を秒に変換して範囲内だけ表示
            if line.startswith("[") and "]" in line:
                ts = line[1:9]
                try:
                    p = ts.split(":")
                    t = int(p[0]) * 3600 + int(p[1]) * 60 + int(p[2])
                    if start_sec <= t <= start_sec + duration:
                        print(line)
                except (ValueError, IndexError):
                    pass
        print("────────────────────────────\n")

    print(f"再生: {at} の前後1分")
    print("  操作: ← 10秒戻る  → 10秒進む  ↑ 1分進む  ↓ 1分戻る  Space 一時停止  q 停止")
    subprocess.run([
        "ffplay", "-nodisp", "-autoexit",
        "-ss", str(start_sec),
        "-t", str(duration),
        str(final)
    ])


# ── Step 7: find-start ───────────────────────────────────────────────────────

def cmd_find_start(show_dir: Path, episode_dir: Path) -> None:
    """transcript.txt から冒頭の「始まりました」を探し、前を丸ごとカット"""
    import re

    final = episode_dir / "final.mp3"
    transcript = episode_dir / "transcript.txt"

    if not transcript.exists():
        sys.exit("transcript.txt が見つかりません。先に transcribe を実行してください")
    if not final.exists():
        sys.exit("final.mp3 が見つかりません")

    candidates = []
    for line in transcript.read_text().splitlines():
        m = re.match(r'\[(\d{2}):(\d{2}):(\d{2})\]', line)
        if not m:
            continue
        h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
        ts = h * 3600 + mi * 60 + s
        if ts > 300:  # 5分以降は検索しない
            break
        if "始まりました" in line:
            candidates.append((ts, line))

    if not candidates:
        print("最初の5分以内に「始まりました」が見つかりませんでした。")
        print("手動で --at を指定して play コマンドで確認してください。")
        return

    print(f"\n「始まりました」が {len(candidates)} 件見つかりました:")
    for i, (ts, line) in enumerate(candidates, 1):
        mark = "  ← 採用（最後）" if i == len(candidates) else ""
        print(f"  {i}. {line}{mark}")

    cut_ts, _ = candidates[-1]

    # イントロ尺を取得
    intro = show_dir / "assets" / "intro.wav"
    intro_dur = float(subprocess.check_output([
        "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(intro)
    ], text=True).strip())

    # 「始まりました」直前の無音部分を検出してタイトにカット
    print("\n無音部分を検出中...")
    silence_result = subprocess.run([
        "ffmpeg", "-i", str(final),
        "-t", str(cut_ts + 3),
        "-af", "silencedetect=noise=-40dB:duration=0.2",
        "-f", "null", "-"
    ], capture_output=True, text=True)

    silence_ends = [
        float(m.group(1))
        for m in re.finditer(r"silence_end: ([\d.]+)", silence_result.stderr)
        if intro_dur < float(m.group(1)) < cut_ts
    ]

    if silence_ends:
        cut_from = silence_ends[-1]
        print(f"無音終端を検出: {cut_from:.1f}秒")
    else:
        cut_from = max(intro_dur, cut_ts - 2)
        print(f"無音が見つからないため2秒前でカット: {cut_from:.1f}秒")

    print(f"カット: {cut_from:.1f}秒から本編開始（イントロとクロスフェード {CROSSFADE_DUR}秒）")

    answer = input("\nこの内容で final.mp3 を上書きしますか？ [y/N]: ").strip().lower()
    if answer != "y":
        print("中止しました")
        return

    # intro.wav を直接使い、final.mp3 の cut_from 以降とクロスフェード
    # （final.mp3 の同一ストリームを2回参照するバグを回避）
    tmp = episode_dir / "final_trimmed.mp3"
    subprocess.run([
        "ffmpeg", "-y",
        "-i", str(intro),
        "-ss", str(cut_from), "-i", str(final),
        "-filter_complex",
        "[0:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a0];"
        "[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a1];"
        f"[a0][a1]acrossfade=d={CROSSFADE_DUR}:c1=tri:c2=tri[out]",
        "-map", "[out]",
        "-c:a", "libmp3lame", "-b:a", "128k",
        str(tmp)
    ], check=True)

    backup = episode_dir / "final_backup.mp3"
    shutil.copy(str(final), str(backup))
    shutil.move(str(tmp), str(final))

    print(f"\n完了: {final.relative_to(PODCAST_ROOT)}")
    print(f"1つ前に戻す場合: cp {backup.relative_to(PODCAST_ROOT)} {final.relative_to(PODCAST_ROOT)}")


# ── エントリーポイント ────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="ポッドキャスト後処理パイプライン",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    parser.add_argument("show", help="番組ディレクトリ名（例: my-podcast）")
    parser.add_argument(
        "step",
        choices=["intake", "auphonic", "concat", "confirm", "transcribe", "play", "find-start", "all"],
        help="実行するステップ"
    )
    parser.add_argument("--token", help="Auphonic APIトークン")
    parser.add_argument("--episode", help="エピソード番号（省略時は最新）")
    parser.add_argument("--at", help="再生開始時間 例: 00:45:12（playコマンド用）")
    parser.add_argument("--force", action="store_true", help="ステータス確認をスキップ（transcribe用）")
    args = parser.parse_args()

    show_dir = PODCAST_ROOT / args.show
    if not show_dir.is_dir():
        sys.exit(f"番組ディレクトリが見つかりません: {show_dir}")

    # intake は episode_dir を生成するので先に実行
    if args.step in ("intake", "all"):
        episode_dir = cmd_intake(show_dir)
    else:
        ep = args.episode or latest_episode_dir(show_dir).name
        episode_dir = show_dir / "episodes" / ep

    if args.step in ("auphonic", "all"):
        token = args.token or os.environ.get("AUPHONIC_TOKEN")
        if not token:
            sys.exit("Auphonic トークンが必要です（.env に AUPHONIC_TOKEN を設定するか --token で指定）")
        cmd_auphonic(episode_dir, token)

    if args.step in ("concat", "all"):
        cmd_concat(show_dir, episode_dir)

    if args.step in ("confirm", "all"):
        cmd_confirm(show_dir, episode_dir)

    if args.step in ("transcribe",):
        cmd_transcribe(episode_dir, force=args.force)

    if args.step in ("play",):
        cmd_play(episode_dir, args.at)

    if args.step in ("find-start",):
        cmd_find_start(show_dir, episode_dir)


if __name__ == "__main__":
    main()
