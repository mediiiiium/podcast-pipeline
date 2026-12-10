#!/usr/bin/env python3
"""ポッドキャスト後処理パイプライン

使い方:
  python pipeline.py <show> <step> [options]

  show:  craft-beer | dig-us-out
  step:  intake | local | auphonic | gaps | concat | confirm | transcribe | archive | all
         ※ all は intake→local→gaps→concat まで実行（confirm・transcribe・archive は別途実行）
         ※ local / auphonic のあとは自動で gaps（2秒以上の間を0.8秒に詰める）が走る。
            詰めたくない回は --no-gaps。注ぐ音などを戻すときは gaps_keep.txt を書いて gaps だけ再実行
         ※ 音声後処理は local（無料・ローカル）がデフォルト。auphonic は
            ローカルで対処できない難素材用の保険（実行前にクレジット購入が必要）

例:
  python pipeline.py craft-beer intake
  python pipeline.py craft-beer local      # ローカルで denoise→mix→loudnorm→間を詰める
  python pipeline.py craft-beer gaps       # gaps_keep.txt を直したあとの詰め直し
  python pipeline.py craft-beer concat
  python pipeline.py craft-beer confirm
  python pipeline.py craft-beer all
"""

import argparse
import atexit
import os
import re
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
    dest = episode_dir / PRE_GAPS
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


def cmd_local(episode_dir: Path) -> None:
    """raw/ のマイクトラックをローカル処理（dev/process.py）で mixdown.wav に変換。
    Auphonic と同等の工程（denoise→レベラー→ミックス→-16 LUFS）を無料で実行する。
    詳細・メモリ制約・ハマりどころは dev/README.md 参照"""
    dev_dir = PODCAST_ROOT / "dev"
    script = dev_dir / "process.py"
    python = dev_dir / ".venv" / "bin" / "python"
    if not script.exists() or not python.exists():
        sys.exit("ローカル処理環境が見つかりません（dev/process.py と dev/.venv が必要）")

    raw_subdirs = sorted(d for d in (episode_dir / "raw").iterdir() if d.is_dir())
    if not raw_subdirs:
        sys.exit("raw/ が空です")
    raw_dir = raw_subdirs[0]
    wav_files = sorted(raw_dir.glob("*.WAV")) + sorted(raw_dir.glob("*.wav"))
    if not wav_files:
        sys.exit(f"WAVファイルが見つかりません: {raw_dir}")

    # P4 のサウンドパッド（効果音・BGM）は声と別扱い。denoise をかけると音楽が崩れる
    pads = [f for f in wav_files if f.stem.upper().startswith("SOUND_PAD")]
    wav_files = [f for f in wav_files if f not in pads]

    print(f"トラック数: {len(wav_files)}（ローカル処理: 1時間素材で10〜15分程度）")
    for f in wav_files:
        print(f"  {f.name}")
    for f in pads:
        print(f"  {f.name}（サウンドパッド・加工なしでミックス）")

    dest = episode_dir / PRE_GAPS
    # jobs=1: 8GB RAM機で安全な並列数（dev/README.md の技術知見参照）
    r = subprocess.run([
        str(python), str(script), *[str(f) for f in wav_files],
        *[a for f in pads for a in ("--pad", str(f))],
        "--jobs", "1", "--workdir", str(dev_dir / "out" / "work"),
        "-o", str(dest),
    ])
    if r.returncode != 0:
        sys.exit("ローカル処理が失敗しました（Auphonicで代替する場合は auphonic ステップを実行）")
    print(f"完了 → {dest.relative_to(PODCAST_ROOT)}")


PRE_GAPS = "mixdown_詰め前.wav"   # local / auphonic の出力。間を詰めた結果が mixdown.wav


def cmd_gaps(episode_dir: Path, enabled: bool = True) -> None:
    """mixdown_詰め前.wav の「誰も喋っていない2秒以上の間」を0.8秒に詰めて mixdown.wav を作る。
    検出は raw の各マイクで行う（ミックス後は環境音に埋もれて見えない）。
    聞かせたい物音（乾杯で注ぐ音など）は gaps_keep.txt に時刻を書けば詰めない。
    詳細は dev/README.md「間を詰める」参照"""
    src = episode_dir / PRE_GAPS
    dest = episode_dir / "mixdown.wav"
    if not src.exists():
        if not dest.exists():
            sys.exit("mixdown が見つかりません（先に local を実行）")
        # 詰める仕組みより前に作った回。今の mixdown を詰める前の版として退避する
        os.replace(dest, src)
    if not enabled:
        shutil.copyfile(src, dest)
        print(f"間は詰めません（--no-gaps）→ {dest.relative_to(PODCAST_ROOT)}")
        return
    dev_dir = PODCAST_ROOT / "dev"
    print("間を詰め中（2秒以上 → 0.8秒）...")
    r = subprocess.run([
        str(dev_dir / ".venv" / "bin" / "python"), str(dev_dir / "gaps.py"),
        episode_dir.parent.parent.name, episode_dir.name,
        "--src", str(src), "--apply", str(dest),
    ])
    if r.returncode != 0:
        sys.exit("間を詰める処理が失敗しました（--no-gaps で詰めずに進められます）")


# ── Step 3: concat ────────────────────────────────────────────────────────────

def _audio_scan(final: Path, episode_dir: Path) -> None:
    """final.mp3 を全編走査して音の事故（長い無音・音割れ・ラウドネス異常）を検知する。
    通し聴き（G0）前の保険。結果は audio_scan.txt にも保存する"""
    print("音声スキャン中（無音・音割れ・ラウドネス）...")
    result = subprocess.run(
        ["ffmpeg", "-nostats", "-i", str(final),
         "-af", "silencedetect=noise=-45dB:d=8,ebur128=peak=true",
         "-f", "null", "-"],
        capture_output=True, text=True,
    )
    stderr = result.stderr
    lines, warns = [], []
    for m in re.finditer(r"silence_start: ([\d.]+)", stderr):
        t = int(float(m.group(1)))
        warns.append(f"8秒以上の無音: {t//3600:02d}:{t%3600//60:02d}:{t%60:02d} 付近")
    # ebur128 はフレーム毎にも同形式のログを吐くので、最後の一致＝サマリー値を採る
    tail = stderr[-3000:]
    lufs = re.findall(r"I:\s+(-?[\d.]+) LUFS", tail)
    lra = re.findall(r"LRA:\s+([\d.]+) LU", tail)
    peak = re.findall(r"Peak:\s+(-?[\d.]+) dBFS", tail)
    if lufs:
        v = float(lufs[-1])
        lines.append(f"ラウドネス: {v} LUFS（目標 -16）")
        if not -19.0 <= v <= -13.0:
            warns.append(f"ラウドネスが目標から大きくズレている: {v} LUFS")
    if peak:
        v = float(peak[-1])
        lines.append(f"トゥルーピーク: {v} dBTP（上限 -1.5）")
        if v > -0.5:
            warns.append(f"ピークが高く音割れの可能性: {v} dBTP")
    if lra:
        v = float(lra[-1])
        lines.append(f"ラウドネスレンジ: {v} LU")
        if v > 15.0:
            warns.append(f"音量差が大きい（レベラー不調の可能性）: LRA {v} LU")
    report = "\n".join(lines)
    if warns:
        report += "\n" + "\n".join(f"警告: {w}" for w in warns)
        report += "\n→ 通し聴きの際は上記の時刻・症状を重点的に確認"
    else:
        report += "\n警告なし（機械チェックはクリア）"
    (episode_dir / "audio_scan.txt").write_text(report + "\n")
    print(report)


PAD_EDGE_SEC = 180       # SOUND_PAD の頭/お尻のこの範囲で音が鳴っていたら、パッドでイントロ/アウトロを流したとみなす
PAD_ON_DB = -60.0        # SOUND_PAD が「鳴っている」とみなすレベル（無音部分はデジタル無音）


def _pad_edges(episode_dir: Path):
    """raw の SOUND_PAD を見て (頭で鳴った, お尻で鳴った) を返す。SOUND_PAD が無ければ None。
    パッドを使う回は収録中にイントロ（今後はアウトロも）を生で流すので、
    concat で intro.wav / outro.wav を足すと二重になる（EP032 で判明）"""
    pads = sorted((episode_dir / "raw").glob("*/SOUND_PAD*.WAV"))
    if not pads:
        return None
    dur = float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
         str(pads[0])], text=True).strip())

    def peak(start: float) -> float:
        r = subprocess.run(
            ["ffmpeg", "-nostats", "-ss", str(max(0.0, start)), "-t", str(PAD_EDGE_SEC),
             "-i", str(pads[0]), "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True)
        m = re.search(r"max_volume:\s*(-?[\d.]+|-inf) dB", r.stderr)
        return float(m.group(1)) if m and m.group(1) != "-inf" else -200.0

    return peak(0) > PAD_ON_DB, peak(dur - PAD_EDGE_SEC) > PAD_ON_DB


def cmd_concat(show_dir: Path, episode_dir: Path, use_intro=None, use_outro=None) -> None:
    """intro.wav + mixdown.wav + outro.wav → final.mp3
    use_intro / use_outro が None のときは SOUND_PAD から自動判定する"""
    intro   = show_dir / "assets" / "intro.wav"
    outro   = show_dir / "assets" / "outro.wav"
    mixdown = episode_dir / "mixdown.wav"
    final   = episode_dir / "final.mp3"

    edges = _pad_edges(episode_dir)
    if use_intro is None:
        use_intro = not (edges and edges[0])
    if use_outro is None:
        use_outro = not (edges and edges[1])
    note = "（SOUND_PAD から自動判定）" if edges else ""
    print(f"イントロ: {'intro.wav を付ける' if use_intro else '付けない（パッドで生で流した）'}{note}")
    print(f"アウトロ: {'outro.wav を付ける' if use_outro else '付けない（パッドで生で流した）'}{note}")
    print("  違っていたら --intro / --no-intro / --outro / --no-outro で上書きできます")

    parts = ([intro] if use_intro else []) + [mixdown] + ([outro] if use_outro else [])
    for f in parts:
        if not f.exists():
            sys.exit(f"ファイルが見つかりません: {f}")

    inputs, fc = [], []
    for i, f in enumerate(parts):
        inputs += ["-i", str(f)]
        fc.append(f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo[a{i}]")
    cur = "a0"
    for i in range(1, len(parts)):
        nxt = "out" if i == len(parts) - 1 else f"cf{i}"
        fc.append(f"[{cur}][a{i}]acrossfade=d={CROSSFADE_DUR}:c1=tri:c2=tri[{nxt}]")
        cur = nxt
    if len(parts) == 1:
        fc.append("[a0]anull[out]")

    subprocess.run([
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(fc),
        "-map", "[out]",
        "-c:a", "libmp3lame", "-b:a", "128k",
        str(final)
    ], check=True)
    print(f"final.mp3 生成完了: {final.relative_to(PODCAST_ROOT)}")

    # 機械による全編チェック（人間の通し聴きの前の保険）
    _audio_scan(final, episode_dir)

    # 通し聴き（G0）用に Drive の check フォルダへ自動アップロード
    config = load_config(show_dir)
    check_id = config.get("check_folder_id")
    if check_id:
        print("通し聴き用ファイルをアップロード中...", end=" ", flush=True)
        r = subprocess.run(
            ["rclone", "copyto", str(final), f"gdrive:check_EP{episode_dir.name}.mp3",
             "--drive-root-folder-id", check_id],
            capture_output=True, text=True,
        )
        if r.returncode == 0:
            print("完了（スマホの Drive アプリ → 番組フォルダ/check から聴けます）")
        else:
            print(f"失敗（final.mp3 はローカルにあります）: {r.stderr.strip()[:150]}")

    # 自動処理はここまで。以降は自分で final.mp3 を通しで聴いて確認する段階。
    (episode_dir / "status.txt").write_text("音声チェック待ち\n")


# ── Step 4: confirm ───────────────────────────────────────────────────────────

def gdrive_upload(local_path: Path, folder_id: str, remote_name: str) -> str:
    """Google Drive の指定フォルダ（ID）へアップロードして共有リンクを返す"""
    remote = f"gdrive:{remote_name}"

    print(f"Google Drive にアップロード中: {remote_name} ...", end=" ", flush=True)
    result = subprocess.run(
        ["rclone", "copyto", str(local_path), remote,
         "--drive-root-folder-id", folder_id],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        sys.exit(f"アップロード失敗:\n{result.stderr}")
    print("完了")

    # 共有リンクを取得
    result = subprocess.run(
        ["rclone", "link", remote, "--drive-root-folder-id", folder_id],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        print(f"警告: リンク取得失敗（ファイルは Drive にあります）:\n{result.stderr}")
        return ""
    return result.stdout.strip()


def cmd_confirm(show_dir: Path, episode_dir: Path) -> None:
    """final.mp3 を確認用フォルダへ直接アップロードし、連絡文面を出力"""
    config    = load_config(show_dir)
    ep_num    = episode_dir.name
    has_guest = config.get("has_guest", "false").strip().lower() == "true"

    final = episode_dir / "final.mp3"
    if not final.exists():
        sys.exit(f"{final} がありません。先に concat を実行してください")

    status_file = episode_dir / "status.txt"
    current_status = status_file.read_text().strip() if status_file.exists() else ""
    if current_status in ("ゲスト確認待ち", "承認済み", "配信済み"):
        ans = input(f"status が '{current_status}' です。再アップロードしますか？ (y/N): ").strip().lower()
        if ans != "y":
            sys.exit("キャンセルしました")

    if has_guest:
        # ゲスト確認が必要な番組（craft-beer）: preview フォルダへ
        folder_id = config.get("preview_folder_id")
        if not folder_id:
            sys.exit("config.txt に preview_folder_id がありません")
        brewery_file = episode_dir / "brewery.txt"
        brewery = brewery_file.read_text().strip() if brewery_file.exists() else ""
        if not brewery:
            sys.exit(
                f"{brewery_file} にブルワリー名がありません。\n"
                f"ブルワリー名を1行で記載してください（例: Grandline Brewing）"
            )
        brewery_safe = brewery.replace("/", "-").replace("\\", "-")
        remote_name = f"preview_EP{ep_num} - {brewery_safe}.mp3"
    else:
        # ゲスト確認が不要な番組（dig-us-out）: 確認用フォルダへ
        folder_id = config.get("confirm_folder_id")
        if not folder_id:
            sys.exit("config.txt に confirm_folder_id がありません")
        remote_name = f"EP{ep_num}.mp3"

    # Google Drive の確認用フォルダへ直接アップロードして共有リンク取得
    drive_url = gdrive_upload(final, folder_id, remote_name)

    # craft-beer: ゲストへ送付済み → ゲスト確認待ち
    # dig-us-out: ゲストなしでホスト自身が確認済み → 承認済み（再確認防止マーカーを兼ねる）
    if has_guest:
        status_file.write_text("ゲスト確認待ち\n")
    else:
        status_file.write_text("承認済み\n")

    # 通し聴き用の check ファイルは役目を終えたので削除（無ければ何もしない）
    check_id = config.get("check_folder_id")
    if check_id:
        subprocess.run(
            ["rclone", "deletefile", f"gdrive:check_EP{ep_num}.mp3",
             "--drive-root-folder-id", check_id],
            capture_output=True,
        )

    print(f"\nアップロード先: {remote_name}")
    print(f"共有リンク: {drive_url if drive_url else '取得失敗（Drive フォルダを直接確認してください）'}")
    print("\n" + "=" * 60)
    print("連絡文面（そのままコピーして送信）")
    print("=" * 60)
    print(f"""
お疲れさまです！第{ep_num}回の確認用ファイルをGoogleドライブにアップしました。

{drive_url}

内容確認の上、OKであればその旨ご連絡ください。
修正箇所があれば、時間（例: 12:34）と内容を教えていただければ対応します。
""")


# ── Step 4.5: archive（配信済み化） ──────────────────────────────────────────

def _gdrive_verify(folder_id: str, sub: str, name: str, expect_size: int) -> bool:
    """archive 先に name が expect_size で存在するか確認（削除前の安全確認）"""
    result = subprocess.run(
        ["rclone", "lsf", f"gdrive:{sub}", "--drive-root-folder-id", folder_id,
         "--format", "sp", "--files-only"],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        sys.exit(f"Drive 検証コマンド失敗（ネットワーク/認証エラーの可能性）:\n{result.stderr}\nローカルは削除しません")
    for line in result.stdout.splitlines():
        # 形式: "size;name"
        size_str, _, fname = line.partition(";")
        if fname == name:
            try:
                return int(size_str) == expect_size
            except ValueError:
                return False
    return False


def _fmt_duration(total_seconds: float) -> str:
    """秒 → '1h03m' / '43m' 形式（planning.md の尺欄の表記に合わせる）"""
    total_min = round(total_seconds / 60)
    h, m = divmod(total_min, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


def _append_archive_row(show_dir: Path, ep_num: str, duration: str) -> None:
    """planning.md の『過去回アーカイブ』テーブルに配信済み回の行を追記する。

    ダッシュボードの「制作中」判定はこのテーブルへの掲載有無で行っているため、
    archive 後に追記しないと EP がいつまでも制作中に残ってしまう。
    """
    import datetime
    planning = show_dir / "planning.md"
    if not planning.exists():
        print(f"警告: {planning} が見つかりません。過去回アーカイブへの追記をスキップします")
        return

    lines = planning.read_text().splitlines()
    heading_idx = next(
        (i for i, l in enumerate(lines) if l.lstrip().startswith("#") and "過去回アーカイブ" in l),
        None,
    )
    if heading_idx is None:
        print("警告: planning.md に「過去回アーカイブ」見出しが見つかりません。追記をスキップします")
        return

    table_start = None
    for i in range(heading_idx + 1, len(lines)):
        if lines[i].strip().startswith("|"):
            table_start = i
            break
    if table_start is None:
        print("警告: 過去回アーカイブのテーブルが見つかりません。追記をスキップします")
        return

    table_end = table_start
    while table_end < len(lines) and lines[table_end].strip().startswith("|"):
        table_end += 1

    n_cols = len([c.strip() for c in lines[table_start].strip().strip("|").split("|")])
    date = datetime.date.today().strftime("%Y-%m-%d")
    ep_cell = f"{int(ep_num):02d}"  # 既存行の表記（01〜09, 10〜）に合わせて2桁にする（035 → 35）

    if n_cols == 4:  # craft-beer: EP | ブルワリー | 配信日 | 尺
        brewery_file = show_dir / "episodes" / ep_num / "brewery.txt"
        brewery = brewery_file.read_text().strip() if brewery_file.exists() else "—"
        row_cells = [ep_cell, brewery, date, duration]
        note = ""
    elif n_cols == 5:  # dig-us-out: EP | テーマ | ゲスト | 配信日 | 尺
        row_cells = [ep_cell, "—", "—", date, duration]
        note = "（テーマ/ゲストは手動で埋めてください）"
    else:
        print(f"警告: 過去回アーカイブの列数が想定外（{n_cols}列）。追記をスキップします")
        return

    lines.insert(table_end, "| " + " | ".join(row_cells) + " |")
    planning.write_text("\n".join(lines) + "\n")
    print(f"planning.md の過去回アーカイブに EP{ep_num} を追記しました{note}")


def cmd_archive(show_dir: Path, episode_dir: Path) -> None:
    """配信済みにし、final.mp3 / transcript.txt / shownotes.md を Drive アーカイブへ移動。

    アップロード成功＋サイズ一致を確認してからローカルを削除する（実質「移動」）。
    raw/ と mixdown.wav はアーカイブ対象外（容量大のため別途スキャンで削除）。
    """
    config    = load_config(show_dir)
    ep_num    = episode_dir.name

    folder_id = config.get("archive_folder_id")
    if not folder_id:
        sys.exit("config.txt に archive_folder_id がありません")

    status_file = episode_dir / "status.txt"
    current_status = status_file.read_text().strip() if status_file.exists() else ""
    if current_status not in ("承認済み", "配信済み"):
        print(f"警告: status が '{current_status}' です。archive は 承認済み 後に実行してください。")
        ans = input("続けますか？ (y/N): ").strip().lower()
        if ans != "y":
            sys.exit("キャンセルしました")

    final = episode_dir / "final.mp3"
    if not final.exists():
        sys.exit(f"{final} がありません。アーカイブする音声がありません")

    duration_sec = float(subprocess.check_output([
        "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(final)
    ], text=True).strip())
    duration = _fmt_duration(duration_sec)

    # アーカイブ対象: (ローカルファイル, Drive 上のファイル名, 必須か)
    targets = [
        (final,                          f"EP{ep_num}.mp3", True),
        (episode_dir / "transcript.txt", "transcript.txt",  False),
        (episode_dir / "shownotes.md",   "shownotes.md",    False),
    ]
    sub = f"EP{ep_num}/"  # archive_folder_id 配下の per-episode サブフォルダ

    uploaded = []  # 削除候補（アップ＋検証OKのもの）
    for local, remote_name, required in targets:
        if not local.exists():
            if required:
                sys.exit(f"{local} がありません")
            print(f"スキップ（存在しない）: {local.name}")
            continue

        size = local.stat().st_size
        print(f"アーカイブ中: {local.name} → EP{ep_num}/{remote_name} ...", end=" ", flush=True)
        result = subprocess.run(
            ["rclone", "copyto", str(local), f"gdrive:{sub}{remote_name}",
             "--drive-root-folder-id", folder_id],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            sys.exit(f"アップロード失敗:\n{result.stderr}")

        # 削除前にサイズ一致を確認（データ消失防止）
        if not _gdrive_verify(folder_id, sub, remote_name, size):
            sys.exit(f"検証失敗（サイズ不一致 or 未到達）: {remote_name}。ローカルは削除しません")
        print("完了・検証OK")
        uploaded.append(local)

    # 全ファイルのアップ＋検証が通ったのでローカルを削除
    # status は削除前に書く（削除途中で例外が起きても配信済みとして扱えるようにする）
    (episode_dir / "status.txt").write_text("配信済み\n")
    delete_errors = []
    for local in uploaded:
        try:
            local.unlink()
            print(f"ローカル削除: {local.name}")
        except OSError as e:
            delete_errors.append(local)
            print(f"ローカル削除失敗（手動削除してください）: {local.name} ({e})")

    _append_archive_row(show_dir, ep_num, duration)

    print(f"\nEP{ep_num} をアーカイブし、status を 配信済み にしました。")
    print("（raw/ と mixdown.wav はアーカイブ対象外。別途スキャンで削除されます）")
    if delete_errors:
        print("警告: 以下のローカルファイルの削除に失敗しました（Drive にはあります）:")
        for f in delete_errors:
            print(f"  {f}")


# ── Step 5: transcribe ───────────────────────────────────────────────────────

def _last_transcript_timestamp(transcript_path: Path):
    """transcript.txt の最終行から [HH:MM:SS] を秒数で返す"""
    lines = [l for l in transcript_path.read_text().splitlines() if l.strip()]
    if not lines:
        return None
    ts = lines[-1].split("]")[0].lstrip("[")
    h, m, s = map(int, ts.split(":"))
    return h * 3600 + m * 60 + s


def _kaggle_cli() -> str:
    """Kaggle CLI のパス。新方式のトークン（~/.kaggle/access_token）は CLI 2.x でしか読めず、
    PATH の先頭に古い 1.x が居ることがあるので、pipx の場所を優先する"""
    cands = [os.environ.get("KAGGLE_CLI"), str(Path.home() / ".local" / "bin" / "kaggle"),
             shutil.which("kaggle")]
    for c in cands:
        if c and Path(c).exists():
            return c
    sys.exit("Kaggle CLI が見つかりません（pipx install kaggle。--local で Mac で回せます）")


def _kaggle(*args, check=True) -> str:
    r = subprocess.run([_kaggle_cli(), *args], capture_output=True, text=True)
    out = (r.stdout + r.stderr).strip()
    if check and r.returncode != 0:
        sys.exit(f"kaggle {' '.join(args[:2])} が失敗しました:\n{out}\n（--local で Mac で回せます）")
    return out


KAGGLE_QUEUE_LIMIT_MIN = int(os.environ.get("KAGGLE_QUEUE_LIMIT_MIN", "15"))


def cmd_transcribe_kaggle(episode_dir: Path):
    """final.mp3 を Kaggle（GPU T4）で文字起こし → transcript.txt
    戻り値: True=完了 / False=順番待ちが KAGGLE_QUEUE_LIMIT_MIN 分を超えた /
    None=Kaggle の設定が無い（どちらも呼び出し側が Mac に切り替える）。
    手順: private データセットに音声を新しい版として上げる → カーネルを push →
    終わるまで待つ → 出力を落として transcript.txt に置く。
    カーネルの置き場は .env の KAGGLE_KERNEL_DIR（省略時は ./kaggle）。
    カーネル ID とデータセット ID はそこの kernel-metadata.json から読む。
    EP033（88分）で文字起こし約3分。アップロードと起動を含めた待ちは実測を README に"""
    import json
    import tempfile
    import uuid

    final = episode_dir / "final.mp3"
    kernel_dir = Path(os.environ.get("KAGGLE_KERNEL_DIR", PODCAST_ROOT / "kaggle")).expanduser()
    meta_path = kernel_dir / "kernel-metadata.json"
    if not meta_path.exists():
        # Kaggle を設定していない環境（公開リポをそのまま使う人など）は、従来どおり Mac で回す
        print(f"Kaggle の設定（{meta_path}）が無いので Mac で文字起こしします")
        return None
    meta = json.loads(meta_path.read_text())
    kernel_id, dataset_id = meta["id"], meta["dataset_sources"][0]

    show = episode_dir.parent.parent.name
    stem = f"{show}_ep{episode_dir.name}"
    run_id = uuid.uuid4().hex

    with tempfile.TemporaryDirectory(prefix="kaggle_transcribe_") as tmp:
        up = Path(tmp) / "upload"
        up.mkdir()
        # データセットの版は中身の丸ごと差し替え。今回の1本だけを置く
        try:
            os.link(final, up / f"{stem}.mp3")
        except OSError:
            shutil.copyfile(final, up / f"{stem}.mp3")
        (up / "run.json").write_text(json.dumps({"run_id": run_id, "audio": stem}))
        (up / "dataset-metadata.json").write_text(json.dumps({"id": dataset_id}))

        size_mb = final.stat().st_size / 1e6
        t_start = time.time()
        print(f"[1/4] 音声をアップロード中（{size_mb:.0f}MB → {dataset_id}）...")
        # -d: 古い版（前の回の音声）は消す。原本は手元と Drive にある
        _kaggle("datasets", "version", "-p", str(up), "-m", stem, "-d", "-q")

        print("[2/4] データセットの反映待ち...")
        for _ in range(60):
            if "ready" in _kaggle("datasets", "status", dataset_id, check=False).lower():
                break
            time.sleep(10)
        else:
            sys.exit("データセットが10分たっても ready になりません。少し待って再実行してください")

        print(f"[3/4] Kaggle で実行中（{kernel_id}）...")
        _kaggle("kernels", "push", "-p", str(kernel_dir))
        t0 = time.time()
        last = None
        while True:
            time.sleep(30)
            if time.time() - t0 > 60 * 60:
                sys.exit(f"1時間たっても終わりません。https://www.kaggle.com/code/{kernel_id} を確認してください")
            st = _kaggle("kernels", "status", kernel_id, check=False)
            if "KernelWorkerStatus" not in st:
                continue  # 通信の一時的な失敗（SSL の切断など）。次の問い合わせで取り直す
            state = st.rsplit(".", 1)[-1].strip('" ').lower()
            if state != last:
                print(f"  {int(time.time() - t0) // 60}分: {state}")
                last = state
            # push 直後に前回の COMPLETE が見えても、run.json の照合で取り違えは防げる
            if state in ("complete", "error", "cancel_acknowledged", "cancelled"):
                break
            # GPU の順番待ちは数分のこともあれば46分のこともあった（2026-12-10）。
            # Mac なら88分の回で約42分なので、待ちすぎたら Mac に切り替える。
            # CLI に取り消しが無いので Kaggle 側はそのまま走る（数分の GPU 消費で済む）
            if state == "queued" and time.time() - t0 > KAGGLE_QUEUE_LIMIT_MIN * 60:
                print(f"\nKaggle の順番待ちが{KAGGLE_QUEUE_LIMIT_MIN}分を超えたので、Mac での文字起こしに切り替えます")
                return False

        print("[4/4] 結果を取得中...")
        out = Path(tmp) / "out"
        _kaggle("kernels", "output", kernel_id, "-p", str(out), "-o", check=False)
        run_json = out / "run.json"
        got = json.loads(run_json.read_text()).get("run_id") if run_json.exists() else None
        result = out / f"{stem}.transcript.txt"
        if state != "complete" or got != run_id or not result.exists():
            log = next(out.glob("*.log"), None)
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-15:]) if log else ""
            sys.exit(f"Kaggle の結果が今回のものではないか、失敗しています（状態: {state}）。\n"
                     f"{tail}\nhttps://www.kaggle.com/code/{kernel_id} を確認。--local で Mac で回せます")

        dest = episode_dir / "transcript.txt"
        shutil.copyfile(result, dest)
        lines = [l for l in dest.read_text().splitlines() if l.strip()]
        print(f"\n文字起こし完了: {dest.relative_to(PODCAST_ROOT)}（{len(lines)}行、"
              f"最後 {lines[-1].split(']')[0]}]、全体 {int(time.time() - t_start) // 60}分）")
        return True


def cmd_transcribe(episode_dir: Path, force: bool = False, restart: bool = False,
                   local: bool = False) -> None:
    """final.mp3 を文字起こし → transcript.txt
    既定は Kaggle（GPU）。--local で Mac の faster-whisper を使う。
    Mac で中断（プロセス強制終了など）して途中までしか書けていない場合、
    次回 --local 実行時に続きから自動再開する（--restart で最初からやり直し）。
    """
    final = episode_dir / "final.mp3"
    if not final.exists():
        sys.exit(f"final.mp3 が見つかりません: {final}")

    # 二重起動防止: 同じ transcript.txt に2プロセスが書くと内容が混線して壊れる
    lock_path = episode_dir / ".transcribe.lock"
    if lock_path.exists():
        try:
            other_pid = int(lock_path.read_text().strip())
        except ValueError:
            other_pid = None
        if other_pid is not None:
            try:
                os.kill(other_pid, 0)  # 生存確認のみ（シグナルは送らない）
                sys.exit(f"transcribe が既に実行中です (PID {other_pid})。多重実行すると transcript が壊れます")
            except ProcessLookupError:
                pass  # プロセス消滅済みの残骸ロックは無視
    lock_path.write_text(str(os.getpid()))
    atexit.register(lambda: lock_path.unlink(missing_ok=True))

    status = (episode_dir / "status.txt").read_text().strip()
    if status not in ("承認済み", "配信済み") and not force:
        print(f"警告: status が '{status}' です（通常は承認済み後に実行）")
        answer = input("続けますか？ [y/N]: ").strip().lower()
        if answer != "y":
            sys.exit("中止しました")

    if not local:
        done = cmd_transcribe_kaggle(episode_dir)
        if done:
            return
        if done is False:
            # 順番待ちから切り替えた場合、前に作った transcript.txt を「中断分」と取り違えて
            # 続きから書かないよう、最初から作り直す
            restart = True

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        sys.exit("faster-whisper が必要です: pip3 install faster-whisper")

    transcript_path = episode_dir / "transcript.txt"

    if restart and transcript_path.exists():
        transcript_path.unlink()

    resuming = False
    resume_offset = 0.0
    audio_source = final
    tmp_clip = None
    if transcript_path.exists() and transcript_path.stat().st_size > 0:
        last_ts = _last_transcript_timestamp(transcript_path)
        if last_ts is not None:
            # 最後の1行は書きかけの可能性があるので捨て、少し手前から再開する
            lines = transcript_path.read_text().splitlines()[:-1]
            transcript_path.write_text("\n".join(lines) + ("\n" if lines else ""))
            resume_offset = max(0.0, last_ts - 10)
            resuming = True
            print(f"中断分を検知: {resume_offset:.0f}秒 地点から再開します")
            tmp_clip = episode_dir / "_resume_clip.mp3"
            subprocess.run(
                ["ffmpeg", "-y", "-ss", str(resume_offset), "-i", str(final), "-c", "copy", str(tmp_clip)],
                check=True, capture_output=True,
            )
            audio_source = tmp_clip

    # 他の作業を妨げないよう自プロセスの優先度を下げ、CPUを使い切らないようにする
    try:
        os.nice(10)
    except OSError:
        pass
    # RAM 8GB マシンでの操作感を守るため上限4スレッド
    cpu_threads = min(4, max(1, (os.cpu_count() or 4) - 2))

    # kotoba-whisper: large-v3 から日本語特化に蒸留されたモデル。
    # 日本語では large-v3 と同等の誤り率のまま約6倍速・メモリ約半分
    print("Whisper モデルを読み込み中... (初回はダウンロードが発生します)")
    model = WhisperModel("kotoba-tech/kotoba-whisper-v2.0-faster", device="auto",
                         compute_type="int8", cpu_threads=cpu_threads)

    print("文字起こし中...")
    # beam_size=2: 5 に比べ計算量ほぼ半減、日本語の精度低下はわずか
    # chunk_length=15 + condition_on_previous_text=False は kotoba(蒸留モデル)の公式推奨。
    # 無いと長尺音声で大量スキップが起きる
    segments, info = model.transcribe(str(audio_source), language="ja", beam_size=2,
                                      chunk_length=15, condition_on_previous_text=False)

    print(f"検出言語: {info.language} (確信度: {info.language_probability:.0%})")

    try:
        with open(transcript_path, "a" if resuming else "w") as f:
            for segment in segments:
                start = int(segment.start + resume_offset)
                h, m, s = start // 3600, (start % 3600) // 60, start % 60
                timestamp = f"[{h:02d}:{m:02d}:{s:02d}]"
                line = f"{timestamp} {segment.text.strip()}"
                print(line)
                f.write(line + "\n")
                f.flush()
    finally:
        if tmp_clip is not None and tmp_clip.exists():
            tmp_clip.unlink()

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
        choices=["intake", "local", "auphonic", "gaps", "concat", "confirm", "archive", "transcribe", "play", "find-start", "all"],
        help="実行するステップ"
    )
    parser.add_argument("--token", help="Auphonic APIトークン")
    parser.add_argument("--episode", help="エピソード番号（省略時は最新）")
    parser.add_argument("--at", help="再生開始時間 例: 00:45:12（playコマンド用）")
    parser.add_argument("--force", action="store_true", help="ステータス確認をスキップ（transcribe用）")
    parser.add_argument("--restart", action="store_true", help="transcript.txtを破棄して最初からやり直す（transcribe --local用）")
    parser.add_argument("--local", action="store_true", help="Kaggle を使わず Mac で文字起こしする（transcribe用）")
    # concat 用。省略時は SOUND_PAD の有無・鳴った位置から自動判定する
    parser.add_argument("--intro", dest="use_intro", action="store_true", default=None, help="intro.wav を付ける（concat用）")
    parser.add_argument("--no-intro", dest="use_intro", action="store_false", help="intro.wav を付けない（concat用）")
    parser.add_argument("--outro", dest="use_outro", action="store_true", default=None, help="outro.wav を付ける（concat用）")
    parser.add_argument("--no-outro", dest="use_outro", action="store_false", help="outro.wav を付けない（concat用）")
    parser.add_argument("--no-gaps", dest="gaps", action="store_false",
                        help="間を詰めない（local/auphonic/gaps用）")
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

    # 音声後処理: all はローカル処理を使う。auphonic は明示指定時のみ（保険用。
    # 無料プランはマルチトラック20分制限があるため、実行前にクレジット購入が必要）
    if args.step in ("local", "all"):
        cmd_local(episode_dir)

    if args.step in ("auphonic",):
        token = args.token or os.environ.get("AUPHONIC_TOKEN")
        if not token:
            sys.exit("Auphonic トークンが必要です（.env に AUPHONIC_TOKEN を設定するか --token で指定）")
        cmd_auphonic(episode_dir, token)

    # 音声後処理のあとは毎回間を詰める。gaps_keep.txt を直したときは gaps だけ再実行する
    if args.step in ("local", "auphonic", "all", "gaps"):
        cmd_gaps(episode_dir, args.gaps)

    if args.step in ("concat", "all"):
        cmd_concat(show_dir, episode_dir, args.use_intro, args.use_outro)

    # confirm は all に含めない。concat 後に自分で final.mp3 を聴いて
    # 手動カット確認（音声チェック待ち）してから、別途 confirm を実行する。
    if args.step in ("confirm",):
        cmd_confirm(show_dir, episode_dir)

    # archive は配信済みにした時点で手動実行。final.mp3/transcript/shownotes を
    # Drive アーカイブへ移動し status を 配信済み にする。all には含めない。
    if args.step in ("archive",):
        cmd_archive(show_dir, episode_dir)

    if args.step in ("transcribe",):
        cmd_transcribe(episode_dir, force=args.force, restart=args.restart, local=args.local)

    if args.step in ("play",):
        cmd_play(episode_dir, args.at)

    if args.step in ("find-start",):
        cmd_find_start(show_dir, episode_dir)


if __name__ == "__main__":
    main()
