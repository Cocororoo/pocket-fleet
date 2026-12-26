#!/usr/bin/env python3
"""Cycles OptiX render worker, started by render_pool.ps1 inside Blender.

Enforces:
  - Strict OPTIX GPU-only rendering (CPU disabled to prevent hybrid stalls)
  - OPTIX AI denoiser + persistent data
  - Dynamic multi-instance frame claiming via use_placeholder=True & use_overwrite=False
  - Low-overhead PNG compression (default 15%) to avoid single-threaded zlib bottlenecks
  - Optional 3-frame smoke-test mode with luminance/integrity checks
"""
import argparse
import json
import os
import sys
import time

import bpy
import numpy as np


def parse_args():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--prefix", default="frame_")
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--end", type=int, default=1)
    ap.add_argument("--frames", default="", help="Comma-separated frames for smoke/lookdev mode")
    ap.add_argument("--samples", type=int, default=0, help="Override Cycles samples (0=keep blend)")
    ap.add_argument("--res-scale", type=int, default=0, help="Override resolution_percentage (0=keep blend)")
    ap.add_argument("--denoiser", choices=["OPTIX", "OPENIMAGEDENOISE", "KEEP"], default="OPTIX", help="Cycles denoiser (OPENIMAGEDENOISE for flicker-free animation)")
    ap.add_argument("--animated-seed", action="store_true", help="Enable use_animated_seed for temporal stability")
    ap.add_argument("--gpu-compositor", action="store_true", help="Set compositor_device=GPU when supported")
    ap.add_argument("--png-compression", type=int, default=15)
    ap.add_argument("--no-persistent", action="store_true")
    ap.add_argument("--worker-id", type=int, default=0)
    ap.add_argument("--smoke-report", default="")
    return ap.parse_args(argv)


def configure_optix_only(scene, args):
    scene.render.engine = "CYCLES"
    prefs = bpy.context.preferences.addons["cycles"].preferences
    prefs.compute_device_type = "OPTIX"
    prefs.refresh_devices()
    enabled = []
    for dev in prefs.devices:
        use_it = (dev.type == "OPTIX")
        dev.use = use_it
        if use_it:
            enabled.append(f"{dev.name}({dev.type})")
    if not enabled:
        raise RuntimeError(f"No OPTIX GPU device available! Found: {[(d.name, d.type) for d in prefs.devices]}")

    scene.cycles.device = "GPU"
    if args.denoiser != "KEEP":
        scene.cycles.use_denoising = True
        scene.cycles.denoiser = args.denoiser
        scene.cycles.denoising_input_passes = "RGB_ALBEDO_NORMAL"
        if args.denoiser == "OPENIMAGEDENOISE":
            if hasattr(scene.cycles, "denoising_use_gpu"):
                scene.cycles.denoising_use_gpu = True
            if hasattr(scene.cycles, "denoising_prefilter"):
                scene.cycles.denoising_prefilter = "ACCURATE"
    if args.animated_seed:
        scene.cycles.use_animated_seed = True
    if args.gpu_compositor and hasattr(scene.render, "compositor_device"):
        scene.render.compositor_device = "GPU"
    scene.cycles.use_adaptive_sampling = True
    if args.samples > 0:
        scene.cycles.samples = args.samples
    if args.res_scale > 0:
        scene.render.resolution_percentage = args.res_scale

    scene.render.use_persistent_data = not args.no_persistent
    if scene.render.image_settings.file_format == "PNG":
        scene.render.image_settings.compression = max(0, min(100, args.png_compression))
    return enabled


def check_image_health(path: str) -> dict:
    info = {"path": path, "exists": os.path.isfile(path), "size_bytes": 0, "ok": False}
    if not info["exists"]:
        info["error"] = "file_missing"
        return info
    size = os.path.getsize(path)
    info["size_bytes"] = size
    if size < 2048:
        info["error"] = "file_too_small"
        return info
    img = bpy.data.images.load(path, check_existing=False)
    try:
        w, h = img.size[0], img.size[1]
        info["width"] = w
        info["height"] = h
        px = np.empty(w * h * img.channels, dtype=np.float32)
        img.pixels.foreach_get(px)
        if not np.isfinite(px).all():
            info["error"] = "nan_or_inf_pixels"
            return info
        rgb = px.reshape(-1, img.channels)[:, :3]
        mean_luma = float(rgb.mean())
        std_luma = float(rgb.std())
        info["mean_luma"] = round(mean_luma, 5)
        info["std_luma"] = round(std_luma, 5)
        if mean_luma < 0.005 or std_luma < 0.002:
            info["error"] = "blank_or_black_frame"
            return info
        info["ok"] = True
        return info
    finally:
        bpy.data.images.remove(img)


def main():
    args = parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    scene = bpy.context.scene
    devices = configure_optix_only(scene, args)

    if args.frames:
        frame_list = [int(x.strip()) for x in args.frames.split(",") if x.strip()]
        scene.render.use_placeholder = False
        scene.render.use_overwrite = True
        print(f"[SMOKE_OPTIX] frames={frame_list} devices={devices} samples={scene.cycles.samples} scale={scene.render.resolution_percentage}%", flush=True)
        t0 = time.time()
        checks = []
        for f in frame_list:
            scene.frame_set(f)
            out_path = os.path.join(args.out_dir, f"{args.prefix}{f:04d}.png")
            scene.render.filepath = out_path
            ft0 = time.time()
            bpy.ops.render.render(write_still=True)
            fdt = round(time.time() - ft0, 2)
            res = check_image_health(out_path)
            res["frame"] = f
            res["render_s"] = fdt
            checks.append(res)
            print(f"[SMOKE_OPTIX] frame {f}: ok={res['ok']} size={res['size_bytes']}B luma={res.get('mean_luma')} time={fdt}s", flush=True)
        all_ok = all(c["ok"] for c in checks)
        report = {
            "passed": all_ok,
            "total_s": round(time.time() - t0, 2),
            "devices": devices,
            "frames": checks,
        }
        if args.smoke_report:
            with open(args.smoke_report, "w", encoding="utf-8") as fh:
                json.dump(report, fh, ensure_ascii=False, indent=2)
        print(f"[SMOKE_OPTIX] RESULT passed={all_ok} total={report['total_s']}s", flush=True)
        if not all_ok:
            sys.exit(2)
        return

    # Dynamic placeholder frame-claiming animation render
    scene.render.use_placeholder = True
    scene.render.use_overwrite = False
    scene.frame_start = args.start
    scene.frame_end = args.end
    scene.render.filepath = os.path.join(args.out_dir, args.prefix)
    print(
        f"[OPTIX_W{args.worker_id}] range={args.start}..{args.end} devices={devices} "
        f"threads={scene.render.threads} samples={scene.cycles.samples} png_comp={scene.render.image_settings.compression} "
        f"placeholder=True overwrite=False",
        flush=True,
    )
    t0 = time.time()
    bpy.ops.render.render(animation=True)
    dt = time.time() - t0
    print(f"[OPTIX_W{args.worker_id}] FINISHED in {dt:.1f}s", flush=True)


if __name__ == "__main__":
    main()
