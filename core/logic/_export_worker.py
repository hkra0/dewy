"""延时视频/动图编码子进程工作器（零 core / hardware 依赖）。

独立成无副作用的纯图像处理模块，供 `core.logic.photo_export` 在短生命周期子进程中
按脚本路径直接执行（不能用 `python3 -m core.logic._export_worker`，否则 Python 会先导入
`core/logic/__init__.py` → `core.state` → `HardwareManager` 抢占真实 I2C/GPIO 硬件）：
1. 子进程绝不导入 `core.state` / `HardwareManager` / I2C / GPIO / SQLite，避免与主进程竞争硬件总线；
2. 导出完成后子进程退出，内核立刻 100% 回收 Pillow、FreeType、libstdc++、libglib 及像素缓冲，
   让常驻的 `dewy.service` 全天候零 Pillow 内存开销；
3. 本模块内函数也可被 `photo_export.py` 与单元测试直接调用。
"""

import io
import json
import logging
import os
import shutil
import subprocess
import sys
from typing import Any, Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_font_cache = {}


def _get_watermark_font(font_size: int):
    font = _font_cache.get(font_size)
    if font is not None:
        return font
    from PIL import ImageFont
    for font_name in ("DejaVuSans.ttf", "FreeSans.ttf", "Arial.ttf", "Helvetica.ttf"):
        try:
            font = ImageFont.truetype(font_name, font_size)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    _font_cache[font_size] = font
    return font


def _draw_watermark(img: Any, date_str: str) -> Any:
    """在图片左下角绘制统一半透明暗底白字日期水印。"""
    from PIL import ImageDraw

    draw = ImageDraw.Draw(img, "RGBA")
    w, h = img.size

    # 根据画幅高度自适应字号（字体按字号缓存，避免每帧重复读盘加载 TTF）
    font_size = max(13, int(h * 0.032))
    font = _get_watermark_font(font_size)

    text = date_str
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    pad_x = max(8, int(font_size * 0.5))
    pad_y = max(4, int(font_size * 0.3))
    box_w = tw + pad_x * 2
    box_h = th + pad_y * 2
    box_x = max(10, int(w * 0.025))
    box_y = h - box_h - max(10, int(h * 0.025))

    # 半透明黑色背景框
    draw.rounded_rectangle(
        [(box_x, box_y), (box_x + box_w, box_y + box_h)],
        radius=max(4, int(font_size * 0.3)),
        fill=(0, 0, 0, 160),
    )

    # 白色文字
    text_x = box_x + pad_x
    text_y = box_y + (box_h - th) // 2 - bbox[1]
    draw.text((text_x, text_y), text, fill=(255, 255, 255, 240), font=font)

    return img


def _compute_target_size(orig_w: int, orig_h: int, target_max_dim: int) -> Tuple[int, int]:
    scale = min(1.0, target_max_dim / max(orig_w, orig_h))
    new_w = (int(orig_w * scale) // 2) * 2
    new_h = (int(orig_h * scale) // 2) * 2
    return max(2, new_w), max(2, new_h)


def _process_frame(
    photo_path: str,
    date_str: str,
    target_max_dim: int,
    watermark: bool,
    target_size: Optional[Tuple[int, int]] = None,
) -> Optional[Any]:
    """读取单张图片，利用 JPEG draft 降采解码后按偶数分辨率缩放，并可选绘制水印。"""
    from PIL import Image

    try:
        with Image.open(photo_path) as src_img:
            orig_w, orig_h = src_img.size
            desired = target_size if target_size is not None else _compute_target_size(orig_w, orig_h, target_max_dim)

            # 对 JPEG 启用 libjpeg DCT 预缩放（1/2、1/4、1/8），在解码阶段就省掉大量内存与 CPU
            try:
                src_img.draft("RGB", desired)
            except Exception:
                pass

            if src_img.mode != "RGB":
                img = src_img.convert("RGB")
            else:
                img = src_img.copy()

            if img.size != desired:
                resized = img.resize(desired, Image.Resampling.LANCZOS)
                img.close()
                img = resized

            if watermark:
                img = _draw_watermark(img, date_str)

            return img
    except Exception as e:
        logger.warning("处理照片帧失败 %s (%s): %s", date_str, photo_path, e)
        return None


def encode_selected_frames(
    selected: List[Tuple[str, str]],
    output_path: str,
    cache_dir: str,
    export_format: str = "mp4",
    quality: str = "hd",
    fps: float = 4.0,
    watermark: bool = True,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> str:
    """将已选定的照片序列流式编码为 MP4 或 GIF 并原子落盘到 output_path。"""
    total_frames = len(selected)
    has_ffmpeg = shutil.which("ffmpeg") is not None

    if export_format == "mp4" and not has_ffmpeg:
        raise RuntimeError(
            "ffmpeg is not installed on the system. Please run 'sudo apt install -y ffmpeg' on Raspberry Pi."
        )

    output_filename = os.path.basename(output_path)
    # 以 "." 开头命名临时工作文件，避免每日拍照触发 invalidate_export_cache() 误删进行中的导出临时文件
    tmp_output_path = os.path.join(cache_dir, f".tmp_{os.getpid()}_{output_filename}")

    try:
        if export_format == "mp4":
            target_max_dim = 1920 if quality == "hd" else 640
            # -loglevel error 防止默认日志撑爆 64KB stderr 管道引发死锁；
            # -threads 2 限制 libx264 帧缓冲峰值，适配 512MB 树莓派 Zero 2 W。
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "image2pipe",
                "-vcodec", "mjpeg",
                "-framerate", str(fps),
                "-i", "-",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-threads", "2",
                "-crf", "22",
                "-pix_fmt", "yuv420p",
                "-movflags", "+faststart",
                tmp_output_path,
            ]
            logger.info("开始合成 MP4 (共 %d 帧, 帧率 %.1f, 质量 %s)...", total_frames, fps, quality)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            try:
                target_size = None
                for idx, (date_str, photo_path) in enumerate(selected):
                    frame_img = _process_frame(photo_path, date_str, target_max_dim, watermark, target_size=target_size)
                    if frame_img is None:
                        continue
                    try:
                        if target_size is None:
                            target_size = frame_img.size
                        buf = io.BytesIO()
                        frame_img.save(buf, format="JPEG", quality=90)
                    finally:
                        frame_img.close()
                    try:
                        proc.stdin.write(buf.getvalue())
                    except (BrokenPipeError, OSError):
                        break
                    if progress_callback:
                        progress_callback(idx + 1, total_frames)

                try:
                    proc.stdin.close()
                except Exception:
                    pass
                # 必须将 proc.stdin 设为 None，否则 communicate() 内部会再次尝试 flush 已关闭的 stdin
                proc.stdin = None
                _, stderr = proc.communicate(timeout=180)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                for stream in (proc.stdin, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass

            if proc.returncode != 0:
                logger.error("ffmpeg 编码失败 (code %d): %s", proc.returncode, (stderr or b"").decode("utf-8", errors="ignore"))
                raise RuntimeError(f"ffmpeg encoding failed with exit code {proc.returncode}")

        elif export_format == "gif":
            if has_ffmpeg:
                # GIF 分辨率封顶 720p/480p，且采用两遍临时 MJPEG 流生成调色板：
                # 避免 `split + palettegen + paletteuse` 在单管道中把全部 120 帧解码画面
                # 同时缓存在 RAM 中导致 512MB 树莓派 OOM。
                gif_max_dim = 720 if quality == "hd" else 480
                tmp_mjpeg = os.path.join(cache_dir, f".tmp_{os.getpid()}_frames.mjpeg")
                tmp_palette = os.path.join(cache_dir, f".tmp_{os.getpid()}_palette.png")
                logger.info("使用 ffmpeg 两遍流式合成 GIF (共 %d 帧, 帧率 %.1f, 最大边 %dpx)...",
                            total_frames, fps, gif_max_dim)
                try:
                    target_size = None
                    written = 0
                    with open(tmp_mjpeg, "wb") as mf:
                        for idx, (date_str, photo_path) in enumerate(selected):
                            frame_img = _process_frame(
                                photo_path, date_str, gif_max_dim, watermark, target_size=target_size
                            )
                            if frame_img is None:
                                continue
                            try:
                                if target_size is None:
                                    target_size = frame_img.size
                                frame_img.save(mf, format="JPEG", quality=85)
                                written += 1
                            finally:
                                frame_img.close()
                            if progress_callback:
                                progress_callback(idx + 1, total_frames)

                    if written == 0:
                        raise RuntimeError("No frames generated for GIF")

                    # Pass 1: 顺序扫描临时 MJPEG 流生成最优全局调色板（恒定低内存）
                    p1 = subprocess.run(
                        [
                            "ffmpeg", "-y", "-loglevel", "error",
                            "-f", "mjpeg", "-framerate", str(fps), "-i", tmp_mjpeg,
                            "-vf", "palettegen=max_colors=128:stats_mode=diff",
                            tmp_palette,
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        timeout=120,
                    )
                    if p1.returncode != 0:
                        logger.error("ffmpeg 生成调色板失败: %s", p1.stderr.decode("utf-8", errors="ignore"))
                        raise RuntimeError("ffmpeg GIF palette generation failed")

                    # Pass 2: 套用调色板逐帧编码 GIF
                    p2 = subprocess.run(
                        [
                            "ffmpeg", "-y", "-loglevel", "error",
                            "-f", "mjpeg", "-framerate", str(fps), "-i", tmp_mjpeg,
                            "-i", tmp_palette,
                            "-lavfi", "paletteuse=dither=bayer:bayer_scale=3",
                            tmp_output_path,
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        timeout=180,
                    )
                    if p2.returncode != 0:
                        logger.error("ffmpeg 生成 GIF 失败: %s", p2.stderr.decode("utf-8", errors="ignore"))
                        raise RuntimeError("ffmpeg GIF generation failed")
                finally:
                    for tmpf in (tmp_mjpeg, tmp_palette):
                        if os.path.exists(tmpf):
                            try:
                                os.remove(tmpf)
                            except OSError:
                                pass
            else:
                from PIL import Image

                logger.info("使用 Pillow fallback 开始合成 GIF (共 %d 帧)...", total_frames)
                gif_max_dim = 480
                frames = []
                for idx, (date_str, photo_path) in enumerate(selected):
                    frame_img = _process_frame(photo_path, date_str, gif_max_dim, watermark)
                    if frame_img:
                        try:
                            frames.append(frame_img.convert("P", palette=Image.Palette.ADAPTIVE, colors=128))
                        finally:
                            frame_img.close()
                    if progress_callback:
                        progress_callback(idx + 1, total_frames)

                if not frames:
                    raise RuntimeError("No frames generated for GIF")

                duration_ms = int(1000.0 / fps)
                try:
                    frames[0].save(
                        tmp_output_path,
                        format="GIF",
                        save_all=True,
                        append_images=frames[1:],
                        duration=duration_ms,
                        loop=0,
                        optimize=True,
                    )
                finally:
                    for fr in frames:
                        fr.close()

        if not os.path.exists(tmp_output_path) or os.path.getsize(tmp_output_path) == 0:
            raise RuntimeError("Export output file was not created or empty")

        os.replace(tmp_output_path, output_path)
        return output_path

    except Exception:
        if os.path.exists(tmp_output_path):
            try:
                os.remove(tmp_output_path)
            except OSError:
                pass
        raise


def _cli_main():
    """子进程入口：从 stdin 读任务 JSON，向 stdout 逐行输出进度与最终结果 JSON。"""
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    payload = json.loads(sys.stdin.read())
    selected = [tuple(item) for item in payload["selected"]]

    def _emit_progress(current: int, total: int):
        sys.stdout.write(json.dumps({"type": "progress", "current": current, "total": total}) + "\n")
        sys.stdout.flush()

    try:
        out_path = encode_selected_frames(
            selected=selected,
            output_path=payload["output_path"],
            cache_dir=payload["cache_dir"],
            export_format=payload["format"],
            quality=payload["quality"],
            fps=float(payload["fps"]),
            watermark=bool(payload["watermark"]),
            progress_callback=_emit_progress,
        )
        sys.stdout.write(json.dumps({"type": "done", "output_path": out_path}) + "\n")
        sys.stdout.flush()
    except Exception as exc:
        sys.stdout.write(json.dumps({"type": "error", "error": str(exc)}) + "\n")
        sys.stdout.flush()
        sys.exit(1)


if __name__ == "__main__":
    _cli_main()
