#!/usr/bin/env python3
"""RSI 基准：用合成视频跑一遍渲染 CLI，给 Skill 的产出打分。

自我改进闭环（见 docs/agent-workflow.md）的「测量」一环：

1. 按 bench/scenarios.json 生成带已知烧录字幕的合成视频（确定性，不依赖外部素材）；
2. 逐个场景调用 native_subtitle_stitch.py，记录成败、耗时和输出；
3. 对输出算指标：几何是否正确、原生字幕是否完整保留、清晰度损失、预期失败是否如期拦下；
4. 写 scorecard.json 与 report.md；``--check`` 时与基线比较，退步就非零退出。

指标只用 Pillow 计算，不引入新依赖。Agent 不得修改本脚本和 bench/，否则闭环会变成“改尺子”。
"""

import argparse
import io
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat


ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "skills" / "native-subtitle-quote-image" / "scripts" / "native_subtitle_stitch.py"
SCENARIOS = ROOT / "bench" / "scenarios.json"
BASELINE = ROOT / "bench" / "baseline.json"
FPS = 10
# 合成背景的每个通道都压在这个值以下，所以输出里超过 WHITE_LEVEL 的像素只可能来自字幕。
BACKGROUND_MAX = 170
WHITE_LEVEL = 215
SUBTITLES = [
    "Segment one keeps the original subtitle",
    "The second line sits lower in frame",
    "Third subtitle with wider glyph spacing",
    "Line four is the shortest",
    "Fifth line stretches almost to the edges",
    "Sixth burned subtitle line",
    "Seventh and final burned subtitle",
]
SCRIPT_LINES = [
    "Scripted line one, drawn after the fact",
    "Scripted line two",
    "Scripted line three",
    "Scripted line four",
    "Scripted line five",
    "Scripted line six",
]
# 每个场景得分低于基线超过这个值就算退步；吸收不同 FFmpeg / x264 版本带来的抖动。
TOLERANCE = 0.03
# 实际 / 理想 的比值在 ±NOISE 以内视为测量噪声（非整数倍缩放的亚像素相位、编码差异），不扣分。
NOISE = 0.03
# 与 native_subtitle_stitch.py 保存成品时的 JPEG 质量一致。
OUTPUT_JPEG_QUALITY = 93
# 退步用专门的退出码，和脚本崩溃（缺 ffmpeg、缺字体等，退出码 1）区分开。
EXIT_REGRESSED = 3
# 单个指标比基线低超过这个值也算退步：场景得分是指标均值，只看均值会把单项明显下降稀释掉。
METRIC_TOLERANCE = 0.05


# ---------------------------------------------------------------- 合成素材


def find_ffmpeg():
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        found = shutil.which("ffmpeg")
        if not found:
            raise SystemExit("找不到 ffmpeg；请安装 ffmpeg 或 imageio-ffmpeg")
        return found


def subtitle_font(size):
    """合成字幕固定用 DejaVu Sans Bold。字体一换，字形和宽度都变，所有字幕指标随之漂移，
    所以找不到时直接报错，而不是静默退回 Pillow 默认字体。"""
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf", size)
    except OSError:
        raise SystemExit(
            "找不到 DejaVuSans-Bold.ttf：RSI 基准依赖它保证分数可比。"
            "请安装 fonts-dejavu-core（Debian/Ubuntu）或 dejavu-sans-fonts。"
        ) from None


def segment_frame(spec, segment, frame_index):
    """一帧合成画面：深色渐变背景 + 移动的“人物”圆 + 底部白色烧录字幕。"""
    width, height = spec["width"], spec["height"]
    key = 0 if spec["static"] else segment
    hue = [(150, 60, 40), (40, 110, 150), (90, 140, 50), (140, 70, 130), (60, 60, 150), (150, 120, 40)][key % 6]
    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    for y in range(height):
        shade = 0.55 + 0.45 * y / height
        draw.line([(0, y), (width, y)], fill=tuple(int(c * shade) for c in hue))
    drift = 0 if spec["static"] else (frame_index % 20)
    cx = int(width * (0.3 + 0.08 * (key % 4))) + drift
    cy = int(height * 0.42)
    r = int(min(width, height) * 0.18)
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(BACKGROUND_MAX, 120, 90))
    draw.rectangle([cx - r // 3, cy - r // 6, cx + r // 3, cy + r // 6], fill=(30, 30, 30))
    if not spec.get("subtitles", True):
        return image, None
    text = SUBTITLES[0 if spec["static"] else segment % len(SUBTITLES)]
    box = draw_subtitle(draw, width, height, text)
    return image, box


def draw_subtitle(draw, width, height, text):
    size = max(12, int(min(width, height) * 0.055))
    font = subtitle_font(size)
    while size > 10:
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font, stroke_width=2)
        if right - left <= width * 0.92:
            break
        size -= 1
        font = subtitle_font(size)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font, stroke_width=2)
    x = (width - (right - left)) // 2 - left
    y = int(height * 0.87) - (bottom - top) // 2 - top
    draw.text((x, y), text, font=font, fill=(255, 255, 255), stroke_width=2, stroke_fill=(0, 0, 0))
    return [x + left, y + top, x + right, y + bottom]


def make_fixture(name, spec, out_dir):
    """生成合成视频，并写下每个片段的字幕真值（像素数、边界框）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    video = out_dir / f"{name}.mp4"
    truth_path = out_dir / f"{name}.truth.json"
    frames_per_segment = int(spec["seconds_per_segment"] * FPS)
    width, height = spec["width"], spec["height"]
    cmd = [
        find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(FPS), "-i", "-",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p",
        "-g", str(FPS), "-threads", "1", str(video),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    truth = {"width": width, "height": height, "dir": str(out_dir), "segments": []}
    for segment in range(spec["segments"]):
        for index in range(frames_per_segment):
            frame, box = segment_frame(spec, segment, segment * frames_per_segment + index)
            if index == 0:
                runs = subtitle_runs(frame)
                frame.save(out_dir / f"{name}.seg{segment}.png")
                truth["segments"].append({
                    "run_width": runs[-1][3] if runs else 0,
                    "start": segment * spec["seconds_per_segment"],
                    "end": (segment + 1) * spec["seconds_per_segment"],
                    "box": box,
                    "frame": f"{name}.seg{segment}.png",
                    "white_pixels": white_pixels(frame),
                })
            proc.stdin.write(frame.tobytes())
    _, stderr = proc.communicate()
    if proc.returncode != 0:
        raise SystemExit(f"生成合成视频失败: {stderr.decode('utf-8', 'replace')}")
    truth_path.write_text(json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8")
    return video, truth


# ---------------------------------------------------------------- 指标


def white_pixels(image):
    gray = image.convert("L")
    return sum(gray.point(lambda v: 255 if v >= WHITE_LEVEL else 0).histogram()[255:])


def segment_at(truth, seconds):
    for segment in truth["segments"]:
        if segment["start"] <= seconds < segment["end"]:
            return segment
    return truth["segments"][-1]


def touches_side(image):
    """字幕像素贴到左右边缘，说明裁切切进了字幕。"""
    gray = image.convert("L")
    width, height = gray.size
    for x in (0, 1, width - 2, width - 1):
        column = gray.crop((x, 0, x + 1, height))
        if sum(column.histogram()[WHITE_LEVEL:]) > 2:
            return True
    return False


def clamp(value):
    return max(0.0, min(1.0, value))


def score_geometry(image, geometry, truth):
    width, height = image.size
    if geometry.get("layout") == "fixed":
        aw, ah = geometry["aspect"]
        ok_ratio = abs(width * ah - height * aw) <= max(aw, ah)
        ok_width = width == geometry.get("width", width)
        return 1.0 if ok_ratio and ok_width else 0.0
    # natural：保留源宽度，且不得非等比拉伸（高度不超过多帧堆叠的合理上限）。
    if width != truth["width"]:
        return 0.0
    return 1.0 if height >= truth["height"] * 0.5 else 0.0


def subtitle_runs(image, min_pixels=3, max_gap=3):
    """按行找出字幕像素连成的横带：每个时间点的原生字幕应各占一条。"""
    gray = image.convert("L").point(lambda v: 255 if v >= WHITE_LEVEL else 0)
    width, height = gray.size
    counts = [sum(gray.crop((0, y, width, y + 1)).histogram()[255:]) for y in range(height)]
    runs, start, last = [], None, None
    for y, count in enumerate(counts):
        if count >= min_pixels:
            if start is None:
                start = y
            elif y - last > max_gap:
                runs.append((start, last + 1))
                start = y
            last = y
    if start is not None:
        runs.append((start, last + 1))
    result = []
    for top, bottom in runs:
        if bottom - top < 3:
            continue
        box = gray.crop((0, top, width, bottom)).getbbox()
        span = box[2] - box[0] if box else 0
        result.append((top, bottom, sum(counts[top:bottom]), span))
    return result


def ideal_area(truth, segment, scale):
    """源帧字幕区按同样缩放、用 LANCZOS 理想重采样并按输出格式编码后的图像。

    缩小本身会让细笔画变暗、变软；以理想缩放为参照，只惩罚超出必要的损失（裁切、多次重采样、过度压缩）。
    """
    with Image.open(Path(truth["dir"]) / segment["frame"]) as source:
        frame = source.convert("RGB")
    top, bottom = segment["box"][1], segment["box"][3]
    area = frame.crop((0, max(0, top - 4), frame.width, min(frame.height, bottom + 4)))
    if abs(scale - 1.0) > 1e-3:
        size = (max(1, round(area.width * scale)), max(1, round(area.height * scale)))
        area = area.resize(size, Image.Resampling.LANCZOS)
    # 渲染器以 JPEG（quality=93, subsampling=0）输出；参照也走同样的编码，
    # 否则 JPEG 在文字边缘的振铃会被算成“渲染缺陷”，让放大场景长期偏低分。
    buffer = io.BytesIO()
    area.save(buffer, "JPEG", quality=OUTPUT_JPEG_QUALITY, subsampling=0)
    buffer.seek(0)
    with Image.open(buffer) as encoded:
        return encoded.convert("RGB")


def ink_image(image):
    """字幕“墨”图：亮度高出背景上限的部分。背景、黑边、描边都为 0，只剩白色文字及其抗锯齿过渡。"""
    return image.convert("L").point(lambda v: max(0, v - BACKGROUND_MAX))


def ink(image):
    """墨量：墨图亮度总和。重采样大体守恒亮度，所以它对亚像素位置不敏感，
    不像“数超过阈值的像素”那样在非整数倍缩放时逐行跳动。"""
    return ImageStat.Stat(ink_image(image)).sum[0]


def ink_edges(image):
    """墨图的边缘总量：文字越锐利越大，模糊、多次重采样、过度压缩都会让它变小。"""
    return ImageStat.Stat(ink_image(image).filter(ImageFilter.FIND_EDGES)).sum[0]


def score_ratio(ratio, symmetric=True):
    """把“实际 / 理想”映射成 0–1 分：±NOISE 以内视为测量噪声不扣分，超出部分按 2 倍扣。

    symmetric=False 时只惩罚不足（清晰度高于理想不算问题）。
    """
    gap = abs(1.0 - ratio) if symmetric else max(0.0, 1.0 - ratio)
    return clamp(1.0 - max(0.0, gap - NOISE) * 2)


def score_subtitles(image, times, truth):
    """原生模式：每个时间点的字幕都应完整、清楚地出现。

    缩放倍数由输出字幕宽度与源帧同一方法测得的字幕宽度之比估出，所以裁边、留黑边都不影响判断。
    对每条字幕，把输出中的字幕带与“源帧按同倍数 LANCZOS 缩放并同样 JPEG 编码”的理想参照比较：
    完整度看墨量之比（缺字、被裁会变小，叠加了别的白色内容会变大）；
    清晰度看墨图边缘总量之比（只惩罚不足）。两者都取最差的一条。
    返回 dict(integrity, sharpness, ratio, scale)；字幕条数对不上时 scale 为 None。
    """
    runs = subtitle_runs(image)
    segments = [segment_at(truth, t) for t in times]
    if len(runs) != len(segments):
        return {"integrity": 0.0, "sharpness": 0.0, "ratio": 0.0, "scale": None}
    # 用字幕宽度估缩放：宽度有几百像素，比十几像素的高度精确得多；取中位数，个别被裁的不影响。
    scales = sorted(run[3] / s["run_width"] for run, s in zip(runs, segments))
    scale = scales[len(scales) // 2]
    # 参照多取了上下各 4 个源像素，输出带也按同样的余量放宽，免得抗锯齿边缘被切掉。
    pad = max(2, round(4 * scale))
    ratios, sharp = [], []
    for run, segment in zip(runs, segments):
        ideal = ideal_area(truth, segment, scale)
        band = image.crop((0, max(0, run[0] - pad), image.width, min(image.height, run[1] + pad)))
        ratios.append(ink(band) / max(1.0, ink(ideal)))
        sharp.append(ink_edges(band) / max(1.0, ink_edges(ideal)))
    worst = max(ratios, key=lambda r: abs(1.0 - r))
    integrity = score_ratio(worst)
    if touches_side(image):
        integrity = min(integrity, 0.5)
    return {"integrity": integrity, "sharpness": score_ratio(min(sharp), symmetric=False),
            "ratio": worst, "scale": scale}


# ---------------------------------------------------------------- 运行


def run_scenario(scenario, fixtures, work_dir):
    name = scenario["fixture"]
    video, truth = fixtures[name]
    out_dir = work_dir / "out" / scenario["id"]
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    times = scenario["times"]
    if scenario["command"] == "render":
        manifest = out_dir / "manifest.json"
        manifest.write_text(json.dumps({"images": [{"title": "bench", "times": times}]}), encoding="utf-8")
        cmd = [sys.executable, str(RENDERER), "render", str(video), "--manifest", str(manifest),
               "--out-dir", str(out_dir / "result")]
    else:
        script = out_dir / "script.json"
        lines = [{"t": t, "text": SCRIPT_LINES[i % len(SCRIPT_LINES)]} for i, t in enumerate(times)]
        script.write_text(json.dumps({"lines": lines}), encoding="utf-8")
        cmd = [sys.executable, str(RENDERER), "render-script", str(video), "--script", str(script),
               "--out", str(out_dir / "result.jpg")]
    cmd += scenario.get("args", [])

    started = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    elapsed = time.monotonic() - started
    record = {
        "id": scenario["id"],
        "command": scenario["command"],
        "expect": scenario["expect"],
        "exit_code": proc.returncode,
        "seconds": round(elapsed, 2),
        "metrics": {},
        "notes": [],
    }
    stderr_tail = "\n".join((proc.stderr or "").strip().splitlines()[-6:])

    if scenario["expect"] == "failure":
        pattern = scenario.get("expect_stderr")
        caught = proc.returncode != 0 and (not pattern or re.search(pattern, proc.stderr or ""))
        record["metrics"]["expected_failure"] = 1.0 if caught else 0.0
        if not caught:
            record["notes"].append("应当被拦下却成功了，或报错信息不清楚")
        record["passed"] = bool(caught)
        record["score"] = record["metrics"]["expected_failure"]
        return record

    if proc.returncode != 0:
        record["passed"] = False
        record["score"] = 0.0
        record["notes"].append(f"渲染失败: {stderr_tail}")
        return record

    outputs = sorted(p for p in out_dir.rglob("*.jpg") if "contact" not in p.name)
    if not outputs:
        record["passed"] = False
        record["score"] = 0.0
        record["notes"].append("命令成功但没有找到输出图片")
        return record
    with Image.open(outputs[0]) as output:
        image = output.convert("RGB")
    record["output_size"] = list(image.size)
    record["output_bytes"] = outputs[0].stat().st_size

    metrics = record["metrics"]
    metrics["geometry"] = score_geometry(image, scenario.get("geometry", {}), truth)
    if scenario["command"] == "render":
        result = score_subtitles(image, times, truth)
        metrics["subtitle_integrity"] = result["integrity"]
        metrics["subtitle_sharpness"] = result["sharpness"]
        record["subtitle_pixel_ratio"] = round(result["ratio"], 3)
        if result["scale"] is None:
            record["notes"].append(f"应有 {len(times)} 条原生字幕，输出里识别到的数量不一致")
        else:
            record["subtitle_scale"] = round(result["scale"], 3)
            if result["integrity"] < 0.9:
                record["notes"].append(f"最差一条字幕墨量比 {result['ratio']:.2f}，原生字幕可能被裁切、缺失或被覆盖")
            if result["sharpness"] < 0.9:
                record["notes"].append(f"字幕清晰度得分 {result['sharpness']:.2f}，文字边缘弱于理想缩放，可能多次重采样或压缩过度")
    else:
        metrics["text_inside_frame"] = 0.0 if touches_side(image) else 1.0
        if metrics["text_inside_frame"] < 1:
            record["notes"].append("脚本字幕贴到画面左右边缘，可能超出安全宽度")
    if metrics["geometry"] < 1:
        record["notes"].append(f"输出尺寸 {image.size[0]}×{image.size[1]} 不符合预期几何")
    record["passed"] = metrics["geometry"] == 1.0
    record["score"] = round(sum(metrics.values()) / len(metrics), 4) if record["passed"] else 0.0
    record["metrics"] = {k: round(v, 4) for k, v in metrics.items()}
    return record


def summarize(records):
    total = round(sum(r["score"] for r in records) / len(records), 4) if records else 0.0
    weakest = []
    for record in records:
        for metric, value in record["metrics"].items():
            if value < 1.0:
                weakest.append({"scenario": record["id"], "metric": metric, "value": value})
        if not record["passed"]:
            weakest.append({"scenario": record["id"], "metric": "passed", "value": 0.0})
    weakest.sort(key=lambda item: item["value"])
    return {
        "score": total,
        "passed": sum(r["passed"] for r in records),
        "total": len(records),
        "weakest": weakest[:10],
        "scenarios": records,
    }


def compare(current, baseline, tolerance=TOLERANCE, require_all=True, metric_tolerance=METRIC_TOLERANCE):
    """返回退步列表；空列表表示没有退步。require_all=False 时不追究没跑的场景（配合 --only）。

    既比较场景得分（容差 tolerance），也逐个比较指标（容差 metric_tolerance）。
    """
    regressions = []
    previous = {r["id"]: r for r in baseline.get("scenarios", [])}
    for record in current["scenarios"]:
        old = previous.get(record["id"])
        if not old:
            continue
        if old.get("passed") and not record["passed"]:
            regressions.append(f"{record['id']}: 原来通过，现在失败（{'; '.join(record['notes']) or '无详情'}）")
            continue
        if record["score"] < old.get("score", 0) - tolerance:
            regressions.append(f"{record['id']}: 得分 {old['score']:.3f} → {record['score']:.3f}")
        for metric, before in (old.get("metrics") or {}).items():
            after = record["metrics"].get(metric)
            if after is not None and after < before - metric_tolerance:
                regressions.append(f"{record['id']}.{metric}: {before:.3f} → {after:.3f}")
    missing = set(previous) - {r["id"] for r in current["scenarios"]} if require_all else set()
    for name in sorted(missing):
        regressions.append(f"{name}: 基线里有，这次没有运行")
    return regressions


def ratchet(card, baseline, tolerance=TOLERANCE):
    """只升不降地更新基线：某场景明显变好（超过容差）才抬高它，新增且通过的场景直接写入。

    返回 (新基线, 变化列表)；变化列表非空就该写文件。
    """
    previous = {r["id"]: r for r in baseline.get("scenarios", [])}
    raised, scenarios = [], []
    for record in card["scenarios"]:
        entry = {"id": record["id"], "passed": record["passed"], "score": record["score"], "metrics": record["metrics"]}
        old = previous.get(record["id"])
        # 新场景也必须通过才写进基线，否则“一直失败”会被固化成不算退步。
        improved = record["passed"] and (old is None or record["score"] > old.get("score", 0) + tolerance)
        if not improved:
            if not old:
                continue
            entry = {key: old[key] for key in ("id", "passed", "score", "metrics") if key in old}
        elif old:
            # 场景整体变好时，单项指标仍逐项取较高值，免得把略微变差的单项写低（每周压一点）。
            before = old.get("metrics") or {}
            entry["metrics"] = {k: max(v, before.get(k, v)) for k, v in record["metrics"].items()}
            raised.append(f"{record['id']}: {old.get('score', 0):.3f} → {record['score']:.3f}")
        else:
            raised.append(f"{record['id']}: 新增场景 {record['score']:.3f}")
        scenarios.append(entry)
    score = round(sum(item["score"] for item in scenarios) / len(scenarios), 4) if scenarios else 0.0
    return {"score": score, "scenarios": scenarios}, raised


def render_report(card, regressions=None, baseline=None):
    lines = [
        "## RSI 基准报告",
        "",
        f"- 总分：**{card['score']:.3f}**" + (f"（基线 {baseline['score']:.3f}）" if baseline else ""),
        f"- 通过场景：{card['passed']}/{card['total']}",
        "",
        "| 场景 | 通过 | 得分 | 指标 | 耗时 | 备注 |",
        "|---|---|---|---|---|---|",
    ]
    for r in card["scenarios"]:
        metrics = ", ".join(f"{k}={v:.2f}" for k, v in r["metrics"].items())
        notes = "；".join(r["notes"]).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| `{r['id']}` | {'✅' if r['passed'] else '❌'} | {r['score']:.3f} | {metrics} | {r['seconds']}s | {notes} |")
    if card["weakest"]:
        lines += ["", "### 最弱的指标", ""]
        lines += [f"- `{w['scenario']}` · {w['metric']} = {w['value']:.3f}" for w in card["weakest"][:5]]
    if regressions is not None:
        lines += ["", "### 与基线比较", ""]
        lines += [f"- ❌ {item}" for item in regressions] or ["- ✅ 没有退步"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenarios", default=str(SCENARIOS))
    parser.add_argument("--work-dir", default=str(ROOT / ".bench"), help="合成视频与渲染输出目录（不提交）")
    parser.add_argument("--only", action="append", help="只跑指定场景 id，可重复")
    parser.add_argument("--check", nargs="?", const=str(BASELINE), help=f"与基线比较，退步时退出码为 {EXIT_REGRESSED}（其他非零退出码表示脚本本身出错）")
    parser.add_argument("--write-baseline", nargs="?", const=str(BASELINE), help="把本次结果写成新基线（维护者手动执行）")
    parser.add_argument("--ratchet", nargs="?", const=str(BASELINE), help="只把明显变好的场景写进基线（只升不降），供定时任务开 PR")
    parser.add_argument("--tolerance", type=float, default=TOLERANCE)
    args = parser.parse_args(argv)

    if args.ratchet and args.only:
        parser.error("--ratchet 需要跑全部场景，不能和 --only 同时使用")
    config = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
    scenarios = config["scenarios"]
    if args.only:
        unknown = set(args.only) - {s["id"] for s in scenarios}
        if unknown:
            raise SystemExit(f"未知场景: {', '.join(sorted(unknown))}")
        scenarios = [s for s in scenarios if s["id"] in args.only]

    work_dir = Path(args.work_dir).resolve()
    needed = {s["fixture"] for s in scenarios}
    fixtures = {name: make_fixture(name, config["fixtures"][name], work_dir / "fixtures") for name in sorted(needed)}
    records = []
    for scenario in scenarios:
        record = run_scenario(scenario, fixtures, work_dir)
        records.append(record)
        print(f"{'PASS' if record['passed'] else 'FAIL'} {record['id']:<28} score={record['score']:.3f} {record['seconds']}s")

    card = summarize(records)
    regressions = baseline = None
    if args.check:
        baseline_path = Path(args.check)
        if baseline_path.is_file():
            baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
            regressions = compare(card, baseline, args.tolerance, require_all=not args.only)
        else:
            print(f"::notice::没有基线文件 {baseline_path}，只输出本次得分")
    card["regressions"] = regressions or []
    (work_dir / "scorecard.json").write_text(json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
    report = render_report(card, regressions, baseline)
    (work_dir / "report.md").write_text(report, encoding="utf-8")
    print(f"\n总分 {card['score']:.3f}，通过 {card['passed']}/{card['total']}；报告: {work_dir / 'report.md'}")

    if args.write_baseline:
        keep = {"score": card["score"], "scenarios": [
            {"id": r["id"], "passed": r["passed"], "score": r["score"], "metrics": r["metrics"]} for r in records
        ]}
        Path(args.write_baseline).write_text(json.dumps(keep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已写入基线 {args.write_baseline}")
    if args.ratchet:
        path = Path(args.ratchet)
        old = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"scenarios": []}
        if compare(card, old, args.tolerance):
            print("存在退步，不抬高基线")
        else:
            updated, raised = ratchet(card, old, args.tolerance)
            if raised or not old.get("scenarios"):
                path.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                print("基线已抬高：" + ("；".join(raised) or "首次写入"))
            else:
                print("没有明显变好的场景，基线不变")
    if regressions:
        print("\n与基线相比出现退步：")
        for item in regressions:
            print(f"  - {item}")
        return EXIT_REGRESSED
    return 0


if __name__ == "__main__":
    sys.exit(main())
