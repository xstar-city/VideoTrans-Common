"""品牌水印叠加共享模块：四角占用检测选位 + 弹出/循环水印滤镜链。

设计拍板 2026-11-14（品牌水印统一升级）：视频来源多样，原视频可能自带台标，
水印默认行为统一为「智能避让选角 + 60s 循环（每周期起点弹出 → 常亮 60s →
淡出 1s → 熄灭 2s → 淡入 1s）」。两处消费方共用同一实现：
- 翻译管线 mux 打标：Common.video_utils.ffmpeg_ops.mux_audio_into_video
- 成片补打 CLI：Tools/burn_logo.py

默认位 tr（2026-12-08 拍板，品牌水印默认打右上角；对角优先与全占回退机制
不变，对角全占回退优先级首位随默认位取 tr）。

选角检测：四时点（时长 12/38/64/88%）抽 480 宽帧堆叠，逐像素时序 std < 4.0
判静态、平均图梯度 > 18 判细节，静态 ∧ 细节 = 疑似水印/台标像素；四角区域
（宽 30% × 高 24%，锚定各自角）占比 > 0.012 判占用。选角规则（对角优先，
默认位 2026-12-08 拍板）：无占用选 tr（品牌默认位）；有占用按 score 从大到小遍历
占用角、对角空闲即选定（如 tl 占用 → 对角 br）；对角全占回退优先级
[tr, br, bl, tl] 首个空角；四角全占回退占用最低角（最空角），检测异常回退 tr。

滤镜链（filter_complex，输入布局固定：0=主视频、1=水印 PNG，调用方用
-loop 1 让 PNG 成为持续流）：[1:v] 缩放到位 → format=rgba → geq alpha
时间分支（必须乘原图 alpha(X,Y) 再 /255，否则透明底会被点亮成不透明矩形）
→ pop 时接逐帧表达式缩放（弹出动画）→ [0:v] overlay 指定角（eval=frame
让 overlay_w/overlay_h 逐帧跟随弹出缩放）。

依赖：numpy/PIL 仅检测需要，缺失时警告并回退 tr；ffmpeg/ffprobe 在 PATH。
logo 尺寸：高度默认 5.5% 视频高（最小 24px），宽度上限 25% 视频宽（超宽
等比缩小封顶，resolve_logo_height 全场景生效；PNG 头解析不依赖 PIL）。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from Common.video_utils.probe import get_video_duration

# ---- 选角检测参数（设计拍板 2026-11-14，默认位 2026-12-08 拍板）----
CORNER_PRIORITY = ["tr", "br", "bl", "tl"]     # tr 为品牌默认位/回退位（2026-12-08 拍板）
DIAGONAL = {"tr": "bl", "bl": "tr", "tl": "br", "br": "tl"}   # 对角映射（对角优先避让）
SAMPLE_FRACTIONS = (0.12, 0.38, 0.64, 0.88)    # 抽帧时点（占时长的比例）
STATIC_STD_THRESHOLD = 4.0                     # 时序灰度 std < 4.0 视为静态像素
DETAIL_GRAD_THRESHOLD = 18.0                   # 梯度幅值 > 18 视为细节像素
CORNER_OCCUPY_SCORE = 0.012                    # 角区 logo_mask 占比 > 0.012 判占用
CORNER_REGION_W = 0.30                         # 角区宽 = 30% 视频宽
CORNER_REGION_H = 0.24                         # 角区高 = 24% 视频高

# ---- logo 尺寸上限（2026-12-08 拍板：宽超视频宽 1/4 等比封顶，全场景生效）----
MAX_WIDTH_RATIO = 0.25                         # logo 宽度上限 = 25% 视频宽

# ---- overlay 位置参数（两处消费方同规格）----
MARGIN_X = 0.04                                # 水平边距（靠右或靠左）= 4% 视频宽（trunc）
MARGIN_Y = 0.035                               # 垂直边距（靠上或靠下）= 3.5% 视频高（trunc）

_VALID_CORNERS = ("tr", "bl", "br", "tl")


def _fmt_num(v: float) -> str:
    """数值格式化进 ffmpeg 表达式：整数值不带小数点，避免 %g 对大数输出科学计数法。"""
    if v == int(v):
        return str(int(v))
    return f"{v:g}"


def get_video_corner_xy(corner: str, main_w: int, main_h: int) -> str:
    """指定角的 overlay x/y 位置片段（"x=...,y=..."，符号表达式）。

    overlay 滤镜变量：W/H = 主视频宽高，w/h = 水印（overlay）宽高。
    水平边距（tr/br 用右边距、tl/bl 用左边距）= 4% × 主视频宽，
    垂直边距（tr/tl 用上边距、bl/br 用下边距）= 3.5% × 主视频高，
    全部 trunc 向下取整，与品牌说明文档「规格公式」一致。
    """
    if corner not in _VALID_CORNERS:
        raise ValueError(f"未知水印角: {corner}（合法值: {_VALID_CORNERS}）")
    margin_x = int(main_w * MARGIN_X)          # int() 对正数即 trunc
    margin_y = int(main_h * MARGIN_Y)
    x = f"W-w-{margin_x}" if corner in ("tr", "br") else str(margin_x)
    y = str(margin_y) if corner in ("tr", "tl") else f"H-h-{margin_y}"
    return f"x={x}:y={y}"


def _build_alpha_expr(hold: float, fade: float, rest: float) -> str:
    """构建 geq 的 alpha 表达式（0-255），保证首帧（T=0）alpha=255。

    周期 cycle = hold + 2*fade + rest，u = mod(T, cycle)：
    u < hold                → 255（常亮）
    u < hold + fade         → 线性淡出 255*(1-(u-hold)/fade)
    u < hold + fade + rest  → 0（熄灭）
    其余                    → 线性淡入 255*(u-hold-fade-rest)/fade

    时间函数必须乘原图 alpha 平面（alpha(X,Y)）再除以 255 归一：
    透明底 logo 的字形外像素 RGB 仍在但 alpha=0，若 alpha 平面被时间
    函数整体替换，透明区会被点亮成不透明矩形。
    ffmpeg 表达式无变量赋值，用 st(0, mod(T,cycle)) 定义 u、ld(0) 读取
    （st 返回所存值，首个比较即完成定义）。数值全部由 Python 算好
    格式化进字符串，表达式内不做除法常量推导。
    """
    t_fade_out_end = hold + fade
    t_rest_end = hold + fade + rest
    return (
        f"alpha(X,Y)*(if(lt(st(0,mod(T,{_fmt_num(hold + 2 * fade + rest)})),{_fmt_num(hold)}),255,"
        f"if(lt(ld(0),{_fmt_num(t_fade_out_end)}),255*(1-(ld(0)-{_fmt_num(hold)})/{_fmt_num(fade)}),"
        f"if(lt(ld(0),{_fmt_num(t_rest_end)}),0,"
        f"255*(ld(0)-{_fmt_num(t_rest_end)})/{_fmt_num(fade)}))))/255"
    )


def _build_pop_scale_expr(cycle: float, pop_dur: float) -> str:
    """构建弹出动画的缩放系数 s(u) 表达式（u = mod(T, cycle)，窗口 = 每周期起点 pop_dur 秒）。

    x = u / pop_dur：
    x < 0.7 → 0.3 + 1.25*x（从 30% 快速放大）
    其余     → 1.175 - 0.5833*(x - 0.7)（过冲到 117.5% 再回落，x=1 时 ≈1.0，系数 4 位小数残差 1e-5）
    窗口外 s = 1（恒定原尺寸）。st/ld 定义 u 的手法同 alpha 表达式；
    注意 scale 表达式的时间变量是小写 t（秒），与 geq 的大写 T 不同。
    """
    pd = _fmt_num(pop_dur)
    x = f"(ld(0)/{pd})"
    return (
        f"if(lt(st(0,mod(t,{_fmt_num(cycle)})),{pd}),"
        f"if(lt({x},0.7),0.3+1.25*{x},1.175-0.5833*({x}-0.7)),1)"
    )


def build_logo_filter_chain(logo_h: int, corner: str, main_w: int, main_h: int,
                            hold: float, fade: float, rest: float,
                            pop: bool, pop_dur: float = 0.4) -> str:
    """构建完整水印滤镜链，返回 filter_complex 字符串。

    返回形态：
      [1:v]scale=-2:{logo_h},format=rgba,geq=...[lg];[0:v][lg]overlay=x=...,y=...,eval=frame:eof_action=pass[v]
    pop=True 时 geq 之后再接逐帧表达式缩放（弹出动画），overlay 用 eval=frame
    让 x/y 引用的 overlay_w/overlay_h 逐帧跟随缩放。

    geq 置于动态缩放之前：geq 的输入尺寸（-2:{logo_h} 固定）不随逐帧缩放
    变化，避免逐帧重配置；缩放对 rgba 同步缩放 alpha 平面，动画整帧等比。
    hold 取超大值（如 999999）即整片常亮。
    """
    if fade <= 0:
        raise ValueError("fade 必须 > 0（淡入淡出表达式以 fade 为除数）")
    if hold < 0 or rest < 0:
        raise ValueError("hold 与 rest 不能为负")
    if pop and pop_dur <= 0:
        raise ValueError("pop_dur 必须 > 0（弹出窗口表达式以它为除数）")
    lh = _fmt_num(logo_h)
    alpha = _build_alpha_expr(hold, fade, rest)
    chain = (
        f"[1:v]scale=-2:{lh},format=rgba,"
        f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='{alpha}'"
    )
    if pop:
        s = _build_pop_scale_expr(hold + 2 * fade + rest, pop_dur)
        chain += (
            f"[lg0];"
            f"[lg0]scale=w='iw*({s})':h='ih*({s})':eval=frame[lg];"
        )
    else:
        chain += "[lg];"
    pos = get_video_corner_xy(corner, main_w, main_h)
    # 尾部锁 yuv420p：防 10bit 源经 overlay 落 p010（部分封装/播放器不兼容）
    return f"{chain}[0:v][lg]overlay={pos}:eval=frame:eof_action=pass,format=yuv420p[v]"


def resolve_out_path(video: str | Path, suffix: str) -> Path:
    """输出 = <stem>{suffix}<ext>；已存在时追加 _1/_2 避免覆盖（绝不静默覆盖）。"""
    video = Path(video)
    out = video.with_name(f"{video.stem}{suffix}{video.suffix}")
    n = 1
    while out.exists():
        out = video.with_name(f"{video.stem}{suffix}_{n}{video.suffix}")
        n += 1
    return out


def read_png_dimensions(logo_path: str | Path) -> tuple[int, int]:
    """读 PNG IHDR 头取像素宽高（只读前 24 字节，不依赖 PIL——打标路径无 PIL 也可用）。

    非 PNG 或文件不可读抛 OSError/ValueError，调用方自行决定降级方式。
    """
    import struct
    path = Path(logo_path)
    with path.open("rb") as f:
        header = f.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise ValueError(f"非标准 PNG 文件: {path}")
    width, height = struct.unpack(">II", header[16:24])
    return width, height


def resolve_logo_height(logo_path: str | Path, video_w: int, video_h: int,
                        height_ratio: float = 0.055, min_size: int = 24) -> int:
    """按高度比例算 logo 高，再按宽度上限（MAX_WIDTH_RATIO × 视频宽）等比封顶。

    高度口径（现行不变）：max(min_size, round(video_h × height_ratio))。
    宽度上限（2026-12-08 拍板，全场景生效）：按 PNG 纵横比折算 logo 宽，
    超过 video_w × MAX_WIDTH_RATIO 时把 logo 高等比缩小到封顶值（int 截断
    保证缩放前宽度不超上限；scale=-2 偶数取整残差 ≤1px，仅在上限恰为奇数
    的取整平局下理论上浮 +1px）。
    封顶值为绝对上限——封顶后高度允许低于 min_size。PNG 头不可读时打警告
    返回未封顶高度（封顶是增强计算，不阻断打标）。
    """
    logo_h = max(min_size, round(video_h * height_ratio))
    try:
        png_w, png_h = read_png_dimensions(logo_path)
    except (OSError, ValueError) as exc:
        print(f"  [警告] logo PNG 尺寸不可读（{exc}），宽度上限封顶跳过")
        return logo_h
    cap_h = int(video_w * MAX_WIDTH_RATIO * png_h / png_w)
    if cap_h < 1:
        cap_h = 1
    if logo_h > cap_h:
        print(f"  logo 高 {logo_h}px 折算宽超视频宽 {MAX_WIDTH_RATIO:.0%} 上限，等比缩小到 {cap_h}px")
        logo_h = cap_h
    return logo_h


# ============================================================
# 四角占用检测（依赖 numpy/PIL，缺失时回退 tr）
# ============================================================

def _extract_probe_frames(video: Path, duration: float) -> list:
    """在四个时点抽帧（scale=480:-2），返回灰度 float 数组列表（0-255）。

    临时 png 放系统 temp，用完即删。
    """
    import numpy as np
    from PIL import Image

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg 未在 PATH 中找到")
    frames: list = []
    tmp_paths: list[Path] = []
    try:
        for frac in SAMPLE_FRACTIONS:
            fd, tmp_name = tempfile.mkstemp(prefix="logo_probe_", suffix=".png")
            os.close(fd)
            tmp = Path(tmp_name)
            tmp_paths.append(tmp)
            t = duration * frac
            cmd = [
                ffmpeg, "-y",
                "-ss", f"{t:.3f}", "-i", str(video),
                "-frames:v", "1",
                "-vf", "scale=480:-2",
                "-f", "image2",
                str(tmp),
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            with Image.open(tmp) as img:
                frames.append(np.asarray(img.convert("L"), dtype=np.float64))
    finally:
        for tmp in tmp_paths:
            try:
                tmp.unlink()
            except OSError:
                pass
    return frames


def _corner_scores(logo_mask) -> dict[str, float]:
    """计算四角区域（宽 30% × 高 24%，锚定各自角）内 logo_mask 的像素占比。"""
    import numpy as np

    h, w = logo_mask.shape
    cw = int(w * CORNER_REGION_W)
    ch = int(h * CORNER_REGION_H)
    regions = {
        "tl": logo_mask[:ch, :cw],
        "tr": logo_mask[:ch, w - cw:],
        "bl": logo_mask[h - ch:, :cw],
        "br": logo_mask[h - ch:, w - cw:],
    }
    return {name: float(np.asarray(region).mean()) for name, region in regions.items()}


def compute_corner_scores(video_path: str | Path) -> dict[str, float] | None:
    """四角占用统计 score 计算：抽帧→时序静态 ∧ 梯度细节→logo_mask→四角占比。

    原检测逻辑（2026-11-14 拍板）照搬：四时点（时长 12/38/64/88%）抽 480 宽
    灰度帧堆叠，逐像素时序 std < 4.0 判静态，平均图梯度幅值 > 18 判细节，
    静态 ∧ 细节 = 疑似水印/台标像素；角区（宽 30% × 高 24%，锚定各自角）
    内像素占比即该角 score。任何一步异常（依赖缺失/ffmpeg 失败/视频不可读
    等）打印警告（含异常详情）后返回 None、不抛出——检测是增强能力，
    调用方按各自口径回退。
    """
    try:
        import numpy as np
        from PIL import Image  # noqa: F401（确保依赖在检测开始前就位）

        video = Path(video_path)
        duration = get_video_duration(video)
        frames = _extract_probe_frames(video, duration)
        stack = np.stack(frames)                       # (4, H, W)
        std = stack.std(axis=0)                        # 逐像素时序 std
        static = std < STATIC_STD_THRESHOLD
        avg = stack.mean(axis=0)
        gy, gx = np.gradient(avg)
        grad = np.sqrt(gx * gx + gy * gy)              # 梯度幅值
        detail = grad > DETAIL_GRAD_THRESHOLD
        logo_mask = static & detail
        return _corner_scores(logo_mask)
    except Exception as exc:
        print(f"  [警告] 四角占用 score 计算失败（{exc}）")
        return None


def pick_corner_from_scores(scores: dict[str, float]) -> str:
    """从四角 score 纯函数选角（无副作用，视觉选角模块可复用）。

    规则（对角优先，默认位 2026-12-08 拍板）：无占用选 tr（品牌默认位，2026-12-08 拍板）；
    有占用按 score 从大到小遍历占用角、对角空闲即选定；对角全占按
    CORNER_PRIORITY 首个空角；四角全占回退占用最低角（最空角）。空角判定：
    score <= CORNER_OCCUPY_SCORE。
    """
    occupied = {c: s for c, s in scores.items() if s > CORNER_OCCUPY_SCORE}
    if not occupied:
        return "tr"
    for corner, _score in sorted(occupied.items(), key=lambda kv: kv[1], reverse=True):
        diag = DIAGONAL[corner]
        if scores[diag] <= CORNER_OCCUPY_SCORE:
            return diag
    for corner in CORNER_PRIORITY:
        if scores[corner] <= CORNER_OCCUPY_SCORE:
            return corner
    return min(scores, key=scores.get)


def detect_corner(video_path: str | Path) -> str:
    """检测四角占用，按对角优先规则选角；四角全占回退最空角，异常回退 tr。

    算法（设计拍板 2026-11-14，默认位/优先级 2026-12-08 拍板）：四时点抽帧
    堆叠，逐像素时序 std < 4.0 判静态；平均图梯度幅值 > 18 判细节；静态 ∧
    细节 = 疑似水印/台标像素。角区占比 > 0.012 判占用。选角（对角优先）：
    无占用选 tr；有占用按 score 从大到小遍历占用角、对角空闲即选定；对角
    全占回退 [tr, br, bl, tl] 首个空角；四角均占回退占用最低角（最空角）。numpy/PIL 缺失时
    警告并回退 tr（检测是增强能力，不阻断打标）。
    """
    try:
        import numpy as np  # noqa: F401（确保依赖在检测开始前就位）
        from PIL import Image  # noqa: F401（确保依赖在检测开始前就位）
    except ImportError as exc:
        print(f"  [警告] 缺少依赖库（{exc.name}），四角占用检测不可用，回退品牌默认位 tr；"
              f"请在 videotrans conda 环境中运行")
        return "tr"
    scores = compute_corner_scores(video_path)
    if scores is None:
        print("  [警告] 四角检测失败，回退品牌默认位 tr")
        return "tr"
    print(f"  四角占用 score（4 位小数）: "
          f"tr={scores['tr']:.4f}  bl={scores['bl']:.4f}  "
          f"br={scores['br']:.4f}  tl={scores['tl']:.4f}")
    corner = pick_corner_from_scores(scores)
    occupied = {c: s for c, s in scores.items() if s > CORNER_OCCUPY_SCORE}
    if occupied:
        # 复原命中路径的日志（与 pick_corner_from_scores 同一判定，仅作诊断输出）
        diag_hit = next((c for c, s in sorted(occupied.items(), key=lambda kv: kv[1], reverse=True)
                         if scores[DIAGONAL[c]] <= CORNER_OCCUPY_SCORE), None)
        if diag_hit is not None:
            print(f"  {diag_hit} 占用({occupied[diag_hit]:.4f}) → 对角 {corner}")
            return corner
        if not any(scores[c] <= CORNER_OCCUPY_SCORE for c in CORNER_PRIORITY):
            print(f"  [提示] 四角均疑似占用（score > {CORNER_OCCUPY_SCORE}），使用占用最低角（最空角）{corner}")
            return corner
    print(f"  选定水印角: {corner}")
    return corner
