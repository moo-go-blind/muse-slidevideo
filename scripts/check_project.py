#!/usr/bin/env python3
"""muse-slidevideo プロジェクト機械的照合ツール。

音声付きスライド動画の制作過程および完成後に、数値計算や機械的照合を
一括実行する「機械的な照合係」です。合否を機械が下すのではなく、
どこがどう収まっていないかを数値つきで注意書きとして出し、最終的な可否の
判断は製作者（人間）が行う運用を前提としています。

各チェック項目の判定区分（3種）:
    - 収まっている: 基準や照合条件の範囲内に収まっている
    - 注意: 基準や整合性との差異がある（対象箇所と差分の数値を具体的に出力）
    - チェック不可: 対象ファイルや前提ファイル・外部コマンドが見つからず照合できない
                    （何が見つからなかったので何を照合できなかったかを明記）

終了コード:
    引数エラーやプロジェクトフォルダ自体が存在しない場合（終了コード 2）を除き、
    常に 0 を返す（「注意」や「チェック不可」があっても 0）。

Python 標準ライブラリのみで動作する（MP4 検証のみ外部コマンド
ffprobe / ffmpeg を subprocess で呼び出す）。

使い方:
    python3 check_project.py <PROJECT_DIR> [オプション]

例:
    # 標準モード（1行上限 34 文字）で照合
    python3 check_project.py ./my-project --mode standard

    # ミニキャラ付きモード（1行上限 28 文字、クリップ上限 20 秒）で照合
    python3 check_project.py ./my-project --mode mini-chara --clip-max 20

    # 入力ファイルを手動指定して照合
    python3 check_project.py ./my-project \\
        --timing ./my-project/narration/timing.json \\
        --clips-dir ./my-project/clips \\
        --subtitles ./my-project/build/subs.ass \\
        --subtitles ./my-project/build/subs.srt \\
        --video ./my-project/final.mp4

主な引数:
    project_dir              プロジェクトフォルダのパス（必須）
    --mode {standard,mini-chara}
                             制作モード。字幕の1行文字数上限を決める
                             （standard: 34文字, mini-chara: 28文字。既定: standard）
    --clip-max SECONDS       動画生成モデルの1クリップ上限尺（秒。既定: 20.0）
    --max-chars N            字幕1行の文字数上限を明示上書き（省略時は --mode に従う）
    --timing PATH            timing.json のパスを明示指定
    --clips-dir PATH         クリップディレクトリを明示指定
    --subtitles PATH         字幕ファイル（.ass / .srt）を明示指定（複数回指定可）
    --video PATH             完成 MP4 のパスを明示指定
    --timing-tol SECONDS     時間表照合の許容誤差（秒。既定: 0.10）
    --duration-tol SECONDS   完成 MP4 と時間表合計尺の許容誤差（秒。既定: 1.0）
    --silence-max-db DB      無音判定の最大音量しきい値（dB。既定: -50.0）
    --silence-mean-db DB     無音判定の平均音量しきい値（dB。既定: -60.0）
    --json                   結果を JSON 形式で標準出力する

想定する入力ファイルと既定の自動探索先
（見つからない項目は「チェック不可」とし、何が見つからず何を照合できなかったかを明記する）:
    1. 時間表 (timing.json):
       既定探索: <PROJECT_DIR>/timing.json, <PROJECT_DIR>/narration/timing.json
       想定形式（hand-hygiene-org の narration/timing.json 準拠）:
       {
         "pauses": {
           "same_line": 0.3,
           "line_break": 0.7,
           "between_slides": 0.5
         },
         "total_seconds": 345.64,
         "slides": {
           "1": {
             "cumulative_start": 0.0,
             "slide_seconds": 18.72,
             "calc_seconds": 18.72,
             "sentences": [
               {"text": "...", "start": 0.0, "end": 1.24, "seconds": 1.24},
               ...
             ]
           }
         }
       }
       ※ slides が配列形式（[{"slide": 1, "duration": ..., "sentences": [...]}]）
         および gap_between_slides_seconds キーの旧形式も互換読み込みする。

    2. クリップディレクトリ (clips/):
       既定探索: <PROJECT_DIR>/clips
       想定ファイル: .mp4 / .mov / .mkv / .webm 等の動画クリップ
       ファイル名にスライド番号（例: seg-s01.mp4, seg-s02a.mp4, slide-03-1.mp4）が
       含まれる場合はスライド別に照合し、含まれない場合は総本数で比較する。
       実効尺の計算式:
         1本目 = clip_max - 1.0 秒（頭スキップ 1.0 秒）
         2本目以降の追加分 = clip_max - 1.45 秒（頭スキップ 1.0 秒 + クロスフェード 0.45 秒）

    3. 字幕データ (.ass / .srt):
       既定探索: <PROJECT_DIR> 直下、および build/, subtitles/, subs/ 配下の *.ass, *.srt
       ASS: [Events] の Dialogue 行を解析し、{...} 装飾タグを除いた上で \\N / \\n ごとに
            1行の文字数を照合する。
       SRT: タイムコード付きキューごとに各行（簡易 HTML タグ除去後）の文字数を照合する。
       timing.json が存在する場合は、総文数およびタイムスタンプに基づくスライド別文数の
       対応も照合する。

    4. 完成 MP4 (final.mp4):
       既定探索: <PROJECT_DIR>/final.mp4
       ffprobe で尺（timing.json の total_seconds との差が ±1秒以内）と音声ストリームの
       有無を確認し、ffmpeg の volumedetect フィルタで無音でないことを確認する。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

STATUS_OK = "収まっている"
STATUS_NOTICE = "注意"
STATUS_UNCHECKED = "チェック不可"

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm"}
MODE_CHAR_LIMITS = {
    "standard": 34,
    "mini-chara": 28,
}
HEAD_SKIP_SECONDS = 1.0
XFADE_SECONDS = 0.45

SLIDE_FILENAME_RE = re.compile(
    r"(?:^|[-_])(?:slide|s)[-_]?0*(\d+)(?=[a-z]?(?:[-_.]|$))",
    re.IGNORECASE,
)
ASS_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{1,3})$")
SRT_TIME_RANGE_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
ASS_TAG_RE = re.compile(r"\{[^}]*\}")
HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclasses.dataclass
class CheckResult:
    key: str
    title: str
    status: str  # "収まっている" | "注意" | "チェック不可"
    target: str
    summary: str
    details: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class SentenceEntry:
    index: int
    start: float
    end: float
    seconds: float
    text: str


@dataclasses.dataclass
class SlideTiming:
    slide_no: int
    cumulative_start: float
    slide_seconds: float
    calc_seconds: float | None
    sentences: list[SentenceEntry]


@dataclasses.dataclass
class TimingData:
    path: Path
    total_seconds: float
    between_slides: float
    allowed_intra_pauses: list[float]
    slides: list[SlideTiming]


@dataclasses.dataclass
class SubtitleCue:
    index: int
    start: float
    end: float
    lines: list[str]


def rel_display(path: Path, project_dir: Path) -> str:
    try:
        return str(path.resolve().relative_to(project_dir.resolve()))
    except ValueError:
        return str(path)


def discover_timing(project_dir: Path, explicit: Path | None) -> tuple[Path | None, bool]:
    """Return (path, is_explicit)."""
    if explicit is not None:
        return explicit, True
    candidates = [
        project_dir / "timing.json",
        project_dir / "narration" / "timing.json",
    ]
    for p in candidates:
        if p.is_file():
            return p, False
    return None, False


def discover_clips_dir(project_dir: Path, explicit: Path | None) -> tuple[Path | None, bool]:
    if explicit is not None:
        return explicit, True
    p = project_dir / "clips"
    if p.is_dir():
        return p, False
    return None, False


def discover_subtitles(project_dir: Path, explicit: list[Path] | None) -> tuple[list[Path], bool]:
    if explicit:
        return explicit, True
    search_dirs = [
        project_dir,
        project_dir / "build",
        project_dir / "subtitles",
        project_dir / "subs",
    ]
    found: list[Path] = []
    seen: set[Path] = set()
    for d in search_dirs:
        if not d.is_dir():
            continue
        for ext in ("*.ass", "*.srt"):
            for p in sorted(d.glob(ext)):
                rp = p.resolve()
                if p.is_file() and rp not in seen:
                    seen.add(rp)
                    found.append(p)
    return found, False


def discover_video(project_dir: Path, explicit: Path | None) -> tuple[Path | None, bool]:
    if explicit is not None:
        return explicit, True
    p = project_dir / "final.mp4"
    if p.is_file():
        return p, False
    return None, False


def parse_timing_json(path: Path) -> TimingData:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("timing.json のトップレベルは JSON オブジェクトである必要があります")

    if "total_seconds" not in raw or not isinstance(raw["total_seconds"], (int, float)):
        raise ValueError("total_seconds が見つからないか数値ではありません")
    total_seconds = float(raw["total_seconds"])

    pauses = raw.get("pauses")
    allowed_intra_pauses: list[float] = []
    if isinstance(pauses, dict):
        between_slides = float(pauses.get("between_slides", 0.5))
        for k, v in pauses.items():
            if k != "between_slides" and isinstance(v, (int, float)):
                allowed_intra_pauses.append(float(v))
    elif "gap_between_slides_seconds" in raw and isinstance(
        raw["gap_between_slides_seconds"], (int, float)
    ):
        between_slides = float(raw["gap_between_slides_seconds"])
    else:
        between_slides = 0.5

    raw_slides = raw.get("slides")
    slide_items: list[tuple[int, dict[str, Any]]] = []
    if isinstance(raw_slides, dict):
        for k, v in raw_slides.items():
            if not isinstance(v, dict):
                raise ValueError(f"slides[{k!r}] がオブジェクトではありません")
            try:
                slide_no = int(k)
            except ValueError as exc:
                raise ValueError(f"スライド番号 {k!r} を整数として解釈できません") from exc
            slide_items.append((slide_no, v))
        slide_items.sort(key=lambda x: x[0])
    elif isinstance(raw_slides, list):
        for idx, v in enumerate(raw_slides, start=1):
            if not isinstance(v, dict):
                raise ValueError(f"slides[{idx - 1}] がオブジェクトではありません")
            slide_no = int(v.get("slide", idx))
            slide_items.append((slide_no, v))
        slide_items.sort(key=lambda x: x[0])
    else:
        raise ValueError("slides が見つからないかオブジェクト/配列ではありません")

    if not slide_items:
        raise ValueError("slides が空です")

    slides: list[SlideTiming] = []
    for slide_no, sl in slide_items:
        if "cumulative_start" not in sl or not isinstance(sl["cumulative_start"], (int, float)):
            raise ValueError(f"スライド {slide_no}: cumulative_start が見つからないか数値ではありません")
        slide_sec_val = sl.get("slide_seconds", sl.get("duration"))
        if not isinstance(slide_sec_val, (int, float)):
            raise ValueError(
                f"スライド {slide_no}: slide_seconds（または duration）が見つからないか数値ではありません"
            )
        calc_sec_raw = sl.get("calc_seconds", sl.get("computed_from_sentences"))
        calc_sec = float(calc_sec_raw) if isinstance(calc_sec_raw, (int, float)) else None

        raw_sents = sl.get("sentences")
        if not isinstance(raw_sents, list):
            raise ValueError(f"スライド {slide_no}: sentences が配列ではありません")

        sentences: list[SentenceEntry] = []
        for s_idx, s in enumerate(raw_sents, start=1):
            if not isinstance(s, dict):
                raise ValueError(f"スライド {slide_no} 文#{s_idx}: オブジェクトではありません")
            for req_key in ("start", "end", "seconds"):
                if req_key not in s or not isinstance(s[req_key], (int, float)):
                    raise ValueError(
                        f"スライド {slide_no} 文#{s_idx}: {req_key} が見つからないか数値ではありません"
                    )
            sentences.append(
                SentenceEntry(
                    index=s_idx,
                    start=float(s["start"]),
                    end=float(s["end"]),
                    seconds=float(s["seconds"]),
                    text=str(s.get("text", "")),
                )
            )
        slides.append(
            SlideTiming(
                slide_no=slide_no,
                cumulative_start=float(sl["cumulative_start"]),
                slide_seconds=float(slide_sec_val),
                calc_seconds=calc_sec,
                sentences=sentences,
            )
        )

    return TimingData(
        path=path,
        total_seconds=total_seconds,
        between_slides=between_slides,
        allowed_intra_pauses=sorted(set(allowed_intra_pauses)),
        slides=slides,
    )


def check_timing(
    project_dir: Path,
    timing_path: Path | None,
    is_explicit: bool,
    tol: float,
) -> tuple[CheckResult, TimingData | None]:
    if timing_path is None:
        return (
            CheckResult(
                key="timing",
                title="1. 時間表の照合",
                status=STATUS_UNCHECKED,
                target="-",
                summary="timing.json が見つからないため、文尺・文間・スライド尺・累積開始時刻・合計尺の照合ができませんでした",
                details=[
                    "探索先: timing.json, narration/timing.json",
                    "未照合: 各スライドの文尺+文間の積み上げ、累積開始時刻、全体合計尺",
                ],
            ),
            None,
        )

    target_str = rel_display(timing_path, project_dir)
    if not timing_path.is_file():
        summary = (
            f"指定された timing.json（{target_str}）が見つからないため、文尺・文間・スライド尺・累積開始時刻・合計尺の照合ができませんでした"
            if is_explicit
            else "timing.json が見つからないため、文尺・文間・スライド尺・累積開始時刻・合計尺の照合ができませんでした"
        )
        return (
            CheckResult(
                key="timing",
                title="1. 時間表の照合",
                status=STATUS_UNCHECKED,
                target=target_str,
                summary=summary,
                details=[
                    f"未検出ファイル: {target_str}",
                    "未照合: 各スライドの文尺+文間の積み上げ、累積開始時刻、全体合計尺",
                ],
            ),
            None,
        )

    try:
        td = parse_timing_json(timing_path)
    except Exception as exc:
        return (
            CheckResult(
                key="timing",
                title="1. 時間表の照合",
                status=STATUS_NOTICE,
                target=target_str,
                summary=f"timing.json の読み込みに失敗しました（形式エラー）: {exc}",
                details=[f"読み込み失敗: {exc}"],
            ),
            None,
        )

    notices: list[str] = []
    max_slide_diff = 0.0
    max_cum_diff = 0.0
    total_sentences = 0
    expected_cum = 0.0

    for idx, sl in enumerate(td.slides):
        total_sentences += len(sl.sentences)
        cum_diff = abs(sl.cumulative_start - expected_cum)
        max_cum_diff = max(max_cum_diff, cum_diff)
        if cum_diff > tol:
            notices.append(
                f"スライド{sl.slide_no}: cumulative_start {sl.cumulative_start:.3f}秒に対し積み上げ期待値 {expected_cum:.3f}秒で "
                f"{sl.cumulative_start - expected_cum:+.3f}秒の差異（許容 ±{tol:.2f}秒を {cum_diff - tol:.3f}秒超過）"
            )

        if not sl.sentences:
            if abs(sl.slide_seconds) > tol:
                notices.append(
                    f"スライド{sl.slide_no}: sentences が空だが slide_seconds が {sl.slide_seconds:.3f}秒（許容 ±{tol:.2f}秒を超過）"
                )
        else:
            if abs(sl.sentences[0].start) > tol:
                notices.append(
                    f"スライド{sl.slide_no} 文#1: start {sl.sentences[0].start:.3f}秒（0.000秒開始から {sl.sentences[0].start:+.3f}秒ずれ）"
                )

            gaps_sum = 0.0
            secs_sum = 0.0
            for i, s in enumerate(sl.sentences):
                if s.end < s.start - tol:
                    notices.append(
                        f"スライド{sl.slide_no} 文#{s.index}: end({s.end:.3f}秒) < start({s.start:.3f}秒)（逆転 {s.end - s.start:.3f}秒）"
                    )
                if s.seconds < 0:
                    notices.append(
                        f"スライド{sl.slide_no} 文#{s.index}: seconds が負の値（{s.seconds:.3f}秒）"
                    )
                span = s.end - s.start
                span_diff = abs(span - s.seconds)
                if span_diff > tol:
                    notices.append(
                        f"スライド{sl.slide_no} 文#{s.index}: end-start {span:.3f}秒に対し seconds {s.seconds:.3f}秒で {span - s.seconds:+.3f}秒の差異"
                    )
                secs_sum += s.seconds

                if i > 0:
                    prev = sl.sentences[i - 1]
                    gap = s.start - prev.end
                    if gap < -tol:
                        notices.append(
                            f"スライド{sl.slide_no} 文#{prev.index}→#{s.index}: 時刻が重複（文間 {gap:.3f}秒）"
                        )
                    elif td.allowed_intra_pauses:
                        nearest = min(td.allowed_intra_pauses, key=lambda p: abs(gap - p))
                        if abs(gap - nearest) > tol:
                            allowed_str = "/".join(f"{p:.2f}秒" for p in td.allowed_intra_pauses)
                            notices.append(
                                f"スライド{sl.slide_no} 文#{prev.index}→#{s.index}: 文間 {gap:.3f}秒が pauses 定義（{allowed_str}）と差異あり（最寄り {nearest:.2f}秒と {gap - nearest:+.3f}秒差）"
                            )
                    gaps_sum += gap

            stacked = sl.sentences[0].start + secs_sum + gaps_sum
            last_end = sl.sentences[-1].end

            if abs(stacked - last_end) > tol:
                notices.append(
                    f"スライド{sl.slide_no}: 文尺+文間の積み上げ {stacked:.3f}秒に対し最終文 end {last_end:.3f}秒で {stacked - last_end:+.3f}秒の差異"
                )

            slide_diff = abs(stacked - sl.slide_seconds)
            max_slide_diff = max(max_slide_diff, slide_diff)
            if slide_diff > tol:
                notices.append(
                    f"スライド{sl.slide_no}: 文尺+文間の積み上げ {stacked:.3f}秒に対し slide_seconds {sl.slide_seconds:.3f}秒で {stacked - sl.slide_seconds:+.3f}秒の差異（許容 ±{tol:.2f}秒を {slide_diff - tol:.3f}秒超過）"
                )

            if sl.calc_seconds is not None:
                calc_diff = abs(sl.calc_seconds - stacked)
                if calc_diff > tol:
                    notices.append(
                        f"スライド{sl.slide_no}: calc_seconds {sl.calc_seconds:.3f}秒に対し積み上げ {stacked:.3f}秒で {sl.calc_seconds - stacked:+.3f}秒の差異"
                    )
                if abs(sl.slide_seconds - sl.calc_seconds) > tol:
                    notices.append(
                        f"スライド{sl.slide_no}: slide_seconds {sl.slide_seconds:.3f}秒に対し calc_seconds {sl.calc_seconds:.3f}秒で {sl.slide_seconds - sl.calc_seconds:+.3f}秒の差異"
                    )

        expected_cum += sl.slide_seconds
        if idx < len(td.slides) - 1:
            expected_cum += td.between_slides

    expected_total = expected_cum
    total_diff = abs(td.total_seconds - expected_total)
    if total_diff > tol:
        notices.append(
            f"全体合計: total_seconds {td.total_seconds:.3f}秒に対し積み上げ合計 {expected_total:.3f}秒で "
            f"{td.total_seconds - expected_total:+.3f}秒の差異（許容 ±{tol:.2f}秒を {total_diff - tol:.3f}秒超過）"
        )

    last_slide = td.slides[-1]
    last_end_cum = last_slide.cumulative_start + last_slide.slide_seconds
    if abs(td.total_seconds - last_end_cum) > tol:
        notices.append(
            f"全体合計: total_seconds {td.total_seconds:.3f}秒に対し最終スライド終了時刻 {last_end_cum:.3f}秒で {td.total_seconds - last_end_cum:+.3f}秒の差異"
        )

    details = [
        f"スライド数: {len(td.slides)}枚 / 総文数: {total_sentences}文 / スライド間: {td.between_slides:.2f}秒",
        f"全体尺: 記録 {td.total_seconds:.2f}秒 vs 積み上げ {expected_total:.2f}秒（差 {td.total_seconds - expected_total:+.3f}秒）",
        f"最大誤差: スライド内 {max_slide_diff:.3f}秒 / 累積開始時刻 {max_cum_diff:.3f}秒（許容 ±{tol:.2f}秒）",
    ]

    if notices:
        details.append(f"注意箇所 ({len(notices)}件):")
        details.extend(f"  - {n}" for n in notices)
        return (
            CheckResult(
                key="timing",
                title="1. 時間表の照合",
                status=STATUS_NOTICE,
                target=target_str,
                summary=f"時間表に {len(notices)} 件の差異があります（許容 ±{tol:.2f}秒）",
                details=details,
            ),
            td,
        )

    return (
        CheckResult(
            key="timing",
            title="1. 時間表の照合",
            status=STATUS_OK,
            target=target_str,
            summary=f"全{len(td.slides)}スライド・{total_sentences}文の積み上げと累積開始時刻が許容範囲内に収まっています（合計 {td.total_seconds:.2f}秒）",
            details=details,
        ),
        td,
    )


def required_clips_for_duration(duration: float, clip_max: float) -> int:
    if duration <= 0:
        return 0
    first_eff = clip_max - HEAD_SKIP_SECONDS
    add_eff = clip_max - (HEAD_SKIP_SECONDS + XFADE_SECONDS)
    if duration <= first_eff + 1e-9:
        return 1
    return 1 + math.ceil((duration - first_eff - 1e-9) / add_eff)


def max_effective_duration(num_clips: int, clip_max: float) -> float:
    if num_clips <= 0:
        return 0.0
    first_eff = clip_max - HEAD_SKIP_SECONDS
    add_eff = clip_max - (HEAD_SKIP_SECONDS + XFADE_SECONDS)
    return first_eff + (num_clips - 1) * add_eff


def check_clips(
    project_dir: Path,
    clips_dir: Path | None,
    is_explicit: bool,
    timing: TimingData | None,
    clip_max: float,
) -> CheckResult:
    if clips_dir is None:
        details = [
            "探索先: clips/",
            "未照合: 各スライド尺に対する必要最小クリップ本数と実ファイル本数の照合",
        ]
        if timing is None:
            details.append("補足: timing.json も見つからないため、必要最小クリップ本数の算出もできませんでした")
        else:
            total_req = sum(required_clips_for_duration(sl.slide_seconds, clip_max) for sl in timing.slides)
            details.append(f"参考: timing.json から算出した必要最小本数は計 {total_req}本（1クリップ上限 {clip_max:.2f}秒）")
        return CheckResult(
            key="clips",
            title="2. クリップ本数",
            status=STATUS_UNCHECKED,
            target="-",
            summary="clips ディレクトリが見つからないため、スライド尺に対するクリップ本数の照合ができませんでした",
            details=details,
        )

    target_str = rel_display(clips_dir, project_dir)
    if not clips_dir.is_dir():
        summary = (
            f"指定されたクリップディレクトリ（{target_str}）が見つからないため、スライド尺に対するクリップ本数の照合ができませんでした"
            if is_explicit
            else "clips ディレクトリが見つからないため、スライド尺に対するクリップ本数の照合ができませんでした"
        )
        return CheckResult(
            key="clips",
            title="2. クリップ本数",
            status=STATUS_UNCHECKED,
            target=target_str,
            summary=summary,
            details=[
                f"未検出ディレクトリ: {target_str}",
                "未照合: 各スライド尺に対する必要最小クリップ本数と実ファイル本数の照合",
            ],
        )

    clip_files = sorted(
        p for p in clips_dir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS
    )
    total_actual = len(clip_files)

    if timing is None:
        return CheckResult(
            key="clips",
            title="2. クリップ本数",
            status=STATUS_UNCHECKED,
            target=target_str,
            summary="timing.json が見つからない（または読み込めない）ため、各スライドの必要クリップ本数を算出できず照合できませんでした",
            details=[
                f"実ファイル: {target_str} 内に動画クリップ {total_actual}本を検出",
                "未照合: timing.json の各スライド尺に基づく必要最小本数との比較",
            ],
        )

    first_eff = clip_max - HEAD_SKIP_SECONDS
    add_eff = clip_max - (HEAD_SKIP_SECONDS + XFADE_SECONDS)

    req_by_slide: dict[int, int] = {}
    for sl in timing.slides:
        req_by_slide[sl.slide_no] = required_clips_for_duration(sl.slide_seconds, clip_max)
    total_req = sum(req_by_slide.values())

    # Try mapping clip files to slides by filename
    actual_by_slide: dict[int, list[str]] = {sl.slide_no: [] for sl in timing.slides}
    unmapped: list[str] = []
    for f in clip_files:
        m = SLIDE_FILENAME_RE.search(f.name)
        if m:
            s_no = int(m.group(1))
            if s_no in actual_by_slide:
                actual_by_slide[s_no].append(f.name)
            else:
                unmapped.append(f.name)
        else:
            unmapped.append(f.name)

    per_slide_mapped = (total_actual > 0) and (len(unmapped) == 0)

    details: list[str] = [
        f"条件: 1クリップ上限 {clip_max:.2f}秒（1本目実効 {first_eff:.2f}秒 / 2本目以降追加分 {add_eff:.2f}秒）",
        f"総本数: 実ファイル {total_actual}本 vs 必要最小 {total_req}本",
    ]

    shortages: list[str] = []
    excesses: list[str] = []

    if per_slide_mapped:
        details.append("スライド別内訳（ファイル名から対応付け）:")
        for sl in timing.slides:
            k = sl.slide_no
            req = req_by_slide[k]
            act = len(actual_by_slide[k])
            cov = max_effective_duration(act, clip_max)
            req_cov = max_effective_duration(req, clip_max)
            if act < req:
                shortfall = sl.slide_seconds - cov
                note = f"注意（実在{act}本の実効上限 {cov:.2f}秒に対し {shortfall:.2f}秒超過 / 必要最小{req}本に対し -{req - act}本）"
                shortages.append(
                    f"スライド{k}: 尺{sl.slide_seconds:.2f}秒に対し{act}本の実効上限{cov:.2f}秒で{shortfall:.2f}秒超過（必要最小{req}本、-{req - act}本）"
                )
            elif act > req:
                note = f"余剰（+{act - req}本: 必要最小 {req}本・実効上限 {req_cov:.2f}秒）"
                excesses.append(f"スライド{k}: 必要 {req}本 / 実在 {act}本")
            else:
                note = f"収まっている（実効上限 {cov:.2f}秒）"
            details.append(
                f"  - スライド{k:>2}: 尺 {sl.slide_seconds:6.2f}秒 | 必要 {req}本 / 実在 {act}本 | {note}"
            )
    else:
        if unmapped and total_actual > 0:
            details.append(
                f"注: スライド番号を特定できないクリップがあるため総本数で比較します（未対応 {len(unmapped)}件）"
            )
        details.append("スライド別必要本数:")
        for sl in timing.slides:
            k = sl.slide_no
            req = req_by_slide[k]
            req_cov = max_effective_duration(req, clip_max)
            details.append(
                f"  - スライド{k:>2}: 尺 {sl.slide_seconds:6.2f}秒 | 必要 {req}本（実効上限 {req_cov:.2f}秒）"
            )
        if total_actual < total_req:
            shortages.append(
                f"総本数: 必要最小 {total_req}本に対し実在 {total_actual}本（{total_req - total_actual}本不足）"
            )

    if shortages:
        details.append(f"注意箇所 ({len(shortages)}件):")
        details.extend(f"  - {s}" for s in shortages)
        return CheckResult(
            key="clips",
            title="2. クリップ本数",
            status=STATUS_NOTICE,
            target=target_str,
            summary=f"クリップ本数が実効上限に対して不足している箇所が {len(shortages)} 件あります（実在 {total_actual}本 / 必要最小 {total_req}本）",
            details=details,
        )

    summary = f"クリップ本数は必要最小数に収まっています（実在 {total_actual}本 / 必要最小 {total_req}本）"
    if excesses:
        summary += f" ※余剰あり（{len(excesses)}スライド）"
    return CheckResult(
        key="clips",
        title="2. クリップ本数",
        status=STATUS_OK,
        target=target_str,
        summary=summary,
        details=details,
    )


def parse_ass_time(ts: str) -> float:
    m = ASS_TIME_RE.match(ts.strip())
    if not m:
        raise ValueError(f"ASS タイムスタンプ形式が不正です: {ts!r}")
    h, mn, sec, frac = m.groups()
    denom = 10 ** len(frac)
    return int(h) * 3600 + int(mn) * 60 + int(sec) + int(frac) / denom


def parse_ass(path: Path) -> list[SubtitleCue]:
    text = path.read_text(encoding="utf-8-sig")
    in_events = False
    start_idx = 1
    end_idx = 2
    text_idx = 9
    cues: list[SubtitleCue] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_events = line.lower() == "[events]"
            continue
        if not in_events:
            continue

        if line.startswith("Format:"):
            fields = [f.strip().lower() for f in line[len("Format:") :].split(",")]
            if "start" in fields:
                start_idx = fields.index("start")
            if "end" in fields:
                end_idx = fields.index("end")
            if "text" in fields:
                text_idx = fields.index("text")
            continue

        if line.startswith("Dialogue:"):
            body = line[len("Dialogue:") :].lstrip()
            parts = body.split(",", text_idx)
            if len(parts) <= text_idx:
                raise ValueError(f"Dialogue 行の列数が不足しています: {raw_line}")
            start_sec = parse_ass_time(parts[start_idx])
            end_sec = parse_ass_time(parts[end_idx])
            raw_text = parts[text_idx]
            cleaned = ASS_TAG_RE.sub("", raw_text).replace("\\h", " ")
            display_lines = re.split(r"\\[Nn]", cleaned)
            cues.append(
                SubtitleCue(
                    index=len(cues) + 1,
                    start=start_sec,
                    end=end_sec,
                    lines=display_lines,
                )
            )
    return cues


def parse_srt_time(h: str, mn: str, sec: str, ms: str) -> float:
    denom = 10 ** len(ms)
    return int(h) * 3600 + int(mn) * 60 + int(sec) + int(ms) / denom


def parse_srt(path: Path) -> list[SubtitleCue]:
    text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", text.strip())
    cues: list[SubtitleCue] = []

    for block in blocks:
        if not block.strip():
            continue
        raw_lines = block.split("\n")
        ts_line_idx = None
        ts_match = None
        for i, ln in enumerate(raw_lines):
            m = SRT_TIME_RANGE_RE.search(ln)
            if m:
                ts_line_idx = i
                ts_match = m
                break
        if ts_line_idx is None or ts_match is None:
            raise ValueError(f"SRT ブロックにタイムコードがありません: {raw_lines[0]!r}")
        h1, m1, s1, ms1, h2, m2, s2, ms2 = ts_match.groups()
        start_sec = parse_srt_time(h1, m1, s1, ms1)
        end_sec = parse_srt_time(h2, m2, s2, ms2)
        body_lines = [HTML_TAG_RE.sub("", ln) for ln in raw_lines[ts_line_idx + 1 :]]
        if not body_lines:
            body_lines = [""]
        cues.append(
            SubtitleCue(
                index=len(cues) + 1,
                start=start_sec,
                end=end_sec,
                lines=body_lines,
            )
        )
    return cues


def check_subtitles(
    project_dir: Path,
    sub_paths: list[Path],
    is_explicit: bool,
    timing: TimingData | None,
    mode: str,
    max_chars: int,
) -> CheckResult:
    if not sub_paths:
        return CheckResult(
            key="subtitles",
            title="3. 字幕チェック",
            status=STATUS_UNCHECKED,
            target="-",
            summary=f"字幕ファイル（.ass / .srt）が見つからないため、1行文字数（上限 {max_chars}文字）および時間表との文数対応の照合ができませんでした",
            details=[
                "探索先: プロジェクト直下, build/, subtitles/, subs/ 配下の *.ass, *.srt",
                f"未照合: 1行あたり文字数（mode={mode}, 上限 {max_chars}文字）、timing.json との総文数・スライド別文数対応",
            ],
        )

    target_str = ", ".join(rel_display(p, project_dir) for p in sub_paths)
    existing_paths = [p for p in sub_paths if p.is_file()]
    missing_paths = [p for p in sub_paths if not p.is_file()]
    if not existing_paths:
        missing_str = ", ".join(rel_display(p, project_dir) for p in missing_paths)
        return CheckResult(
            key="subtitles",
            title="3. 字幕チェック",
            status=STATUS_UNCHECKED,
            target=target_str,
            summary=f"指定された字幕ファイル（{missing_str}）が見つからないため、1行文字数（上限 {max_chars}文字）および時間表との文数対応の照合ができませんでした",
            details=[
                f"未検出ファイル: {missing_str}",
                f"未照合: 1行あたり文字数（mode={mode}, 上限 {max_chars}文字）、timing.json との総文数・スライド別文数対応",
            ],
        )

    notices: list[str] = []
    details: list[str] = [f"モード: {mode} / 1行上限: {max_chars}文字"]

    expected_total_sents = (
        sum(len(sl.sentences) for sl in timing.slides) if timing is not None else None
    )

    for path in sub_paths:
        rel = rel_display(path, project_dir)
        if not path.is_file():
            if is_explicit:
                notices.append(f"{rel}: 指定された字幕ファイルが見つからないため照合できませんでした")
            continue

        ext = path.suffix.lower()
        try:
            if ext == ".ass":
                cues = parse_ass(path)
            elif ext == ".srt":
                cues = parse_srt(path)
            else:
                notices.append(f"{rel}: 未対応の字幕拡張子です（.ass / .srt のみ対応）")
                continue
        except Exception as exc:
            notices.append(f"{rel}: 字幕ファイルの解析に失敗しました: {exc}")
            continue

        if not cues:
            notices.append(f"{rel}: 字幕エントリが 0 件です")
            continue

        max_len_found = 0
        max_len_ref = ""
        line_violations: list[str] = []

        for cue in cues:
            for li, ln in enumerate(cue.lines, start=1):
                n_chars = len(ln)
                if n_chars > max_len_found:
                    max_len_found = n_chars
                    max_len_ref = f"#{cue.index} {li}行目"
                if n_chars > max_chars:
                    snippet = ln if len(ln) <= 44 else ln[:41] + "..."
                    line_violations.append(
                        f"  - {rel} #{cue.index} {li}行目: {n_chars}文字で上限{max_chars}文字を{n_chars - max_chars}文字超過「{snippet}」"
                    )

        file_header = (
            f"ファイル: {rel} | 字幕数: {len(cues)}件 | 最長行: {max_len_found}文字（{max_len_ref}）"
        )
        if expected_total_sents is not None:
            file_header += f" | 時間表文数: {expected_total_sents}文"
        else:
            file_header += " | 時間表文数: 未照合（timing.json が見つからないため）"
        details.append(file_header)

        if line_violations:
            notices.append(
                f"{rel}: 1行文字数超過 {len(line_violations)}行（最長 {max_len_found}文字・{max_len_ref}、上限 {max_chars}文字を {max_len_found - max_chars}文字超過）"
            )
            details.extend(line_violations)

        if timing is not None and expected_total_sents is not None:
            if len(cues) != expected_total_sents:
                diff_cnt = len(cues) - expected_total_sents
                notices.append(
                    f"{rel}: 字幕数 {len(cues)}件に対し timing.json 文数 {expected_total_sents}文（差 {diff_cnt:+d}件）"
                )

            # Per-slide timestamp correspondence check
            slide_counts: dict[int, int] = {sl.slide_no: 0 for sl in timing.slides}
            unassigned: list[int] = []
            for cue in cues:
                mid = (cue.start + cue.end) / 2.0
                matched_slide = None
                for sl in timing.slides:
                    lo = sl.cumulative_start - 0.15
                    hi = sl.cumulative_start + sl.slide_seconds + 0.15
                    if lo <= mid <= hi:
                        matched_slide = sl.slide_no
                        break
                if matched_slide is None:
                    unassigned.append(cue.index)
                else:
                    slide_counts[matched_slide] += 1

            per_slide_diffs: list[str] = []
            for sl in timing.slides:
                exp_n = len(sl.sentences)
                act_n = slide_counts[sl.slide_no]
                if act_n != exp_n:
                    per_slide_diffs.append(
                        f"スライド{sl.slide_no}: 字幕 {act_n}件 vs timing {exp_n}文（差 {act_n - exp_n:+d}）"
                    )
            if unassigned:
                notices.append(
                    f"{rel}: どのスライド時間帯にも収まらない字幕が {len(unassigned)}件あります（#{', #'.join(map(str, unassigned))}）"
                )
            if per_slide_diffs:
                notices.append(
                    f"{rel}: スライド別の文数対応に差異があります（{'; '.join(per_slide_diffs)}）"
                )

    if notices:
        details.append(f"注意箇所 ({len(notices)}件):")
        details.extend(f"  - {n}" for n in notices)
        return CheckResult(
            key="subtitles",
            title="3. 字幕チェック",
            status=STATUS_NOTICE,
            target=target_str,
            summary=f"字幕チェックで {len(notices)} 件の差異があります（{notices[0]}）"
            if len(notices) == 1
            else f"字幕チェックで {len(notices)} 件の差異があります",
            details=details,
        )

    summary = (
        f"全{len(existing_paths)}ファイルが1行上限 {max_chars}文字および時間表との文数対応に収まっています"
        if timing is not None
        else f"全{len(existing_paths)}ファイルが1行上限 {max_chars}文字に収まっています（timing.json が見つからないため文数対応は未照合）"
    )
    return CheckResult(
        key="subtitles",
        title="3. 字幕チェック",
        status=STATUS_OK,
        target=target_str,
        summary=summary,
        details=details,
    )


def check_video(
    project_dir: Path,
    video_path: Path | None,
    is_explicit: bool,
    timing: TimingData | None,
    duration_tol: float,
    silence_max_db: float,
    silence_mean_db: float,
) -> CheckResult:
    if video_path is None:
        return CheckResult(
            key="video",
            title="4. 完成MP4の検証",
            status=STATUS_UNCHECKED,
            target="-",
            summary="final.mp4 が見つからないため、動画の尺・音声ストリーム有無・音量（無音チェック）の照合ができませんでした",
            details=[
                "探索先: final.mp4",
                f"未照合: 尺（timing.json 合計尺との差 ±{duration_tol:.2f}秒以内）、映像/音声ストリーム有無、音量（無音判定）",
            ],
        )

    target_str = rel_display(video_path, project_dir)
    if not video_path.is_file():
        summary = (
            f"指定された動画ファイル（{target_str}）が見つからないため、尺・音声ストリーム有無・音量（無音チェック）の照合ができませんでした"
            if is_explicit
            else "final.mp4 が見つからないため、動画の尺・音声ストリーム有無・音量（無音チェック）の照合ができませんでした"
        )
        return CheckResult(
            key="video",
            title="4. 完成MP4の検証",
            status=STATUS_UNCHECKED,
            target=target_str,
            summary=summary,
            details=[
                f"未検出ファイル: {target_str}",
                f"未照合: 尺（timing.json 合計尺との差 ±{duration_tol:.2f}秒以内）、映像/音声ストリーム有無、音量（無音判定）",
            ],
        )

    ffprobe_bin = shutil.which("ffprobe")
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffprobe_bin or not ffmpeg_bin:
        missing = [name for name, path in (("ffprobe", ffprobe_bin), ("ffmpeg", ffmpeg_bin)) if not path]
        return CheckResult(
            key="video",
            title="4. 完成MP4の検証",
            status=STATUS_UNCHECKED,
            target=target_str,
            summary=f"外部コマンド（{', '.join(missing)}）が見つからないため、完成MP4の尺・音声ストリーム・音量を照合できませんでした",
            details=[
                f"未検出コマンド: {', '.join(missing)}",
                "未照合: 尺、映像/音声ストリーム有無、音量（無音判定）",
            ],
        )

    notices: list[str] = []
    details: list[str] = []

    # 1) ffprobe: duration & audio stream presence
    probe_cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-show_entries",
        "stream=codec_type,codec_name,sample_rate,channels",
        "-of",
        "json",
        str(video_path),
    ]
    probe_proc = subprocess.run(probe_cmd, capture_output=True, text=True)
    if probe_proc.returncode != 0:
        return CheckResult(
            key="video",
            title="4. 完成MP4の検証",
            status=STATUS_NOTICE,
            target=target_str,
            summary=f"ffprobe での動画読み取りに失敗しました（終了コード {probe_proc.returncode}）",
            details=[probe_proc.stderr.strip() or "(stderr なし)"],
        )

    try:
        probe_data = json.loads(probe_proc.stdout)
    except json.JSONDecodeError as exc:
        return CheckResult(
            key="video",
            title="4. 完成MP4の検証",
            status=STATUS_NOTICE,
            target=target_str,
            summary=f"ffprobe 出力の JSON 解析に失敗しました: {exc}",
        )

    fmt = probe_data.get("format", {})
    dur_raw = fmt.get("duration")
    mp4_duration: float | None = None
    dur_diff: float | None = None
    if dur_raw is None:
        notices.append("ffprobe から動画の尺（format.duration）を取得できませんでした")
    else:
        mp4_duration = float(dur_raw)
        if mp4_duration <= 0:
            notices.append(f"動画の尺が 0 秒以下です（{mp4_duration:.3f}秒）")
        if timing is not None:
            dur_diff = mp4_duration - timing.total_seconds
            details.append(
                f"尺: 実測 {mp4_duration:.2f}秒 vs 時間表 {timing.total_seconds:.2f}秒（差 {dur_diff:+.2f}秒 / 許容 ±{duration_tol:.2f}秒）"
            )
            if abs(dur_diff) > duration_tol:
                notices.append(
                    f"動画の尺 {mp4_duration:.2f}秒が時間表合計 {timing.total_seconds:.2f}秒に対し {dur_diff:+.2f}秒ずれ（許容 ±{duration_tol:.2f}秒を {abs(dur_diff) - duration_tol:.2f}秒超過）"
                )
        else:
            details.append(
                f"尺: 実測 {mp4_duration:.2f}秒（timing.json が見つからないため時間表との尺比較は未照合）"
            )

    streams = probe_data.get("streams", [])
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    if not video_streams:
        notices.append("映像ストリームが見つかりません")

    if not audio_streams:
        details.append("音声ストリーム: なし")
        notices.append("音声ストリームが存在しません（0本）")
    else:
        a0 = audio_streams[0]
        codec = a0.get("codec_name", "unknown")
        sr = a0.get("sample_rate", "?")
        ch = a0.get("channels", "?")
        details.append(f"音声ストリーム: あり（{codec}, {sr}Hz, {ch}ch）")

        # 2) ffmpeg volumedetect
        vol_cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-i",
            str(video_path),
            "-vn",
            "-sn",
            "-dn",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ]
        vol_proc = subprocess.run(vol_cmd, capture_output=True, text=True)
        if vol_proc.returncode != 0:
            notices.append(f"ffmpeg volumedetect の実行に失敗しました（終了コード {vol_proc.returncode}）")
            if vol_proc.stderr.strip():
                details.append(vol_proc.stderr.strip().splitlines()[-1])
        else:
            n_samples_matches = re.findall(r"n_samples:\s*(\d+)", vol_proc.stderr)
            mean_matches = re.findall(r"mean_volume:\s*([-+]?\d+(?:\.\d+)?|-inf)\s*dB", vol_proc.stderr)
            max_matches = re.findall(r"max_volume:\s*([-+]?\d+(?:\.\d+)?|-inf)\s*dB", vol_proc.stderr)

            n_samples = int(n_samples_matches[-1]) if n_samples_matches else 0
            mean_db = float(mean_matches[-1]) if mean_matches else None
            max_db = float(max_matches[-1]) if max_matches else None

            if n_samples == 0 or mean_db is None or max_db is None:
                details.append(f"音量検出: サンプル取得不可（n_samples={n_samples}）")
                notices.append(
                    f"volumedetect で有効な音声サンプルを検出できませんでした（n_samples={n_samples}、無音または空の音声トラック）"
                )
            else:
                details.append(
                    f"音量検出: n_samples={n_samples}, mean_volume={mean_db:.1f} dB, max_volume={max_db:.1f} dB"
                    f"（無音判定しきい値: max<={silence_max_db:.1f} dB または mean<={silence_mean_db:.1f} dB）"
                )
                if max_db <= silence_max_db or mean_db <= silence_mean_db:
                    notices.append(
                        f"無音（または極小音量）を検出: mean_volume={mean_db:.1f} dB（しきい値 {silence_mean_db:.1f} dB）, "
                        f"max_volume={max_db:.1f} dB（しきい値 {silence_max_db:.1f} dB）"
                    )

    if notices:
        details.append(f"注意箇所 ({len(notices)}件):")
        details.extend(f"  - {n}" for n in notices)
        return CheckResult(
            key="video",
            title="4. 完成MP4の検証",
            status=STATUS_NOTICE,
            target=target_str,
            summary=f"完成MP4の検証で {len(notices)} 件の差異・確認事項があります（{notices[0]}）"
            if len(notices) == 1
            else f"完成MP4の検証で {len(notices)} 件の差異・確認事項があります",
            details=details,
        )

    dur_label = f"{mp4_duration:.2f}秒" if mp4_duration is not None else "不明"
    if timing is not None and dur_diff is not None:
        summary = f"尺（実測 {dur_label} / 時間表 {timing.total_seconds:.2f}秒、差 {dur_diff:+.2f}秒）・音声ストリーム・音量がいずれも基準に収まっています"
    else:
        summary = f"尺（{dur_label}）・音声ストリーム・音量（無音でないこと）に問題はありません（timing.json が見つからないため時間表との尺比較は未照合）"
    return CheckResult(
        key="video",
        title="4. 完成MP4の検証",
        status=STATUS_OK,
        target=target_str,
        summary=summary,
        details=details,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="muse-slidevideo プロジェクトの機械的照合を実行し、差異を注意書きとして出力します（常に終了コード 0）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "project_dir",
        type=Path,
        help="検査対象のプロジェクトフォルダのパス",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(MODE_CHAR_LIMITS.keys()),
        default="standard",
        help="制作モード（字幕1行上限: standard=34文字, mini-chara=28文字。既定: standard）",
    )
    parser.add_argument(
        "--clip-max",
        type=float,
        default=20.0,
        help="動画生成モデルの1クリップ上限尺（秒。既定: 20.0）",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help="字幕1行の文字数上限を明示指定（省略時は --mode に従う）",
    )
    parser.add_argument(
        "--timing",
        type=Path,
        default=None,
        help="timing.json のパスを明示指定",
    )
    parser.add_argument(
        "--clips-dir",
        type=Path,
        default=None,
        help="クリップディレクトリのパスを明示指定",
    )
    parser.add_argument(
        "--subtitles",
        type=Path,
        action="append",
        default=None,
        help="字幕ファイル（.ass / .srt）を明示指定（複数回指定可）",
    )
    parser.add_argument(
        "--video",
        type=Path,
        default=None,
        help="完成 MP4 のパスを明示指定",
    )
    parser.add_argument(
        "--timing-tol",
        type=float,
        default=0.10,
        help="時間表照合の許容誤差（秒。既定: 0.10）",
    )
    parser.add_argument(
        "--duration-tol",
        type=float,
        default=1.0,
        help="完成 MP4 と時間表合計尺の許容誤差（秒。既定: 1.0）",
    )
    parser.add_argument(
        "--silence-max-db",
        type=float,
        default=-50.0,
        help="無音判定の max_volume しきい値（dB。既定: -50.0）",
    )
    parser.add_argument(
        "--silence-mean-db",
        type=float,
        default=-60.0,
        help="無音判定の mean_volume しきい値（dB。既定: -60.0）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="結果を JSON 形式で出力する",
    )
    return parser


def print_human_report(project_dir: Path, mode: str, clip_max: float, max_chars: int, results: list[CheckResult]) -> None:
    print("=== muse-slidevideo プロジェクト照合レポート ===")
    print(f"対象: {project_dir.resolve()}")
    print(f"設定: mode={mode} (字幕上限={max_chars}文字), clip_max={clip_max:.2f}秒")
    print()

    for r in results:
        print(f"[{r.status}] {r.title} ({r.target})")
        print(f"  概要: {r.summary}")
        for line in r.details:
            print(f"  {line}")
        print()

    n_ok = sum(1 for r in results if r.status == STATUS_OK)
    n_notice = sum(1 for r in results if r.status == STATUS_NOTICE)
    n_unchecked = sum(1 for r in results if r.status == STATUS_UNCHECKED)
    print(f"集計: 注意 {n_notice}件／チェック不可 {n_unchecked}件（収まっている {n_ok}件）")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    project_dir: Path = args.project_dir
    if not project_dir.is_dir():
        print(f"エラー: プロジェクトフォルダが存在しません: {project_dir}", file=sys.stderr)
        return 2

    if args.clip_max <= HEAD_SKIP_SECONDS + XFADE_SECONDS:
        print(
            f"エラー: --clip-max は {HEAD_SKIP_SECONDS + XFADE_SECONDS:.2f} 秒より大きい値を指定してください",
            file=sys.stderr,
        )
        return 2

    max_chars = args.max_chars if args.max_chars is not None else MODE_CHAR_LIMITS[args.mode]
    if max_chars <= 0:
        print("エラー: --max-chars は 1 以上の整数を指定してください", file=sys.stderr)
        return 2

    timing_path, timing_explicit = discover_timing(project_dir, args.timing)
    clips_dir, clips_explicit = discover_clips_dir(project_dir, args.clips_dir)
    sub_paths, subs_explicit = discover_subtitles(project_dir, args.subtitles)
    video_path, video_explicit = discover_video(project_dir, args.video)

    res_timing, timing_data = check_timing(project_dir, timing_path, timing_explicit, args.timing_tol)
    res_clips = check_clips(project_dir, clips_dir, clips_explicit, timing_data, args.clip_max)
    res_subs = check_subtitles(project_dir, sub_paths, subs_explicit, timing_data, args.mode, max_chars)
    res_video = check_video(
        project_dir,
        video_path,
        video_explicit,
        timing_data,
        args.duration_tol,
        args.silence_max_db,
        args.silence_mean_db,
    )

    results = [res_timing, res_clips, res_subs, res_video]
    n_ok = sum(1 for r in results if r.status == STATUS_OK)
    n_notice = sum(1 for r in results if r.status == STATUS_NOTICE)
    n_unchecked = sum(1 for r in results if r.status == STATUS_UNCHECKED)

    if args.json:
        payload = {
            "project_dir": str(project_dir.resolve()),
            "config": {
                "mode": args.mode,
                "max_chars": max_chars,
                "clip_max": args.clip_max,
                "timing_tol": args.timing_tol,
                "duration_tol": args.duration_tol,
                "silence_max_db": args.silence_max_db,
                "silence_mean_db": args.silence_mean_db,
            },
            "summary": {
                "ok": n_ok,
                "notice": n_notice,
                "unchecked": n_unchecked,
                "text": f"注意 {n_notice}件／チェック不可 {n_unchecked}件（収まっている {n_ok}件）",
            },
            "checks": [dataclasses.asdict(r) for r in results],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_human_report(project_dir, args.mode, args.clip_max, max_chars, results)

    return 0


if __name__ == "__main__":
    sys.exit(main())
