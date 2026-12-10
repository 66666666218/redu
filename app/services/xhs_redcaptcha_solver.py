"""小红书自研 redcaptcha(verifyType 217,「拖动箭头完成拼图」)的纯函数求解器。

## 为什么不是数美
2026-12-10 实测:页面上 **零命中** `fengkongcloud`/`ca/v1/register`,
验证相关的唯一请求是 `edith.xiaohongshu.com/api/redcaptcha/v2/...`,
bundle 在 `fe-static.xhscdn.com/formula-static/redcaptcha/captcha/` 下。
GitHub 上的开源项目(ShuMeiSlide / shumei-bypass 等)全是数美,对这里**无一可用**。

## 协议层(已从 bundle 读实)
- `POST /api/redcaptcha/v2/captcha/register`
  body `{secretId:"002", verifyType:"217", verifyUuid, verifyBiz, biz, sourceSite, captchaVersion}`
  → `data.rid` + `data.captchaInfo`(**AES 密文**,解出来是
  `{backgroundUrl, promptUrl, puzzleSize, config, subVerifyType, ...}`)
- `POST /api/redcaptcha/v2/captcha/check`
  body = `FeCaptchaUtils.encrypt(JSON.stringify({mouseEnd,time,track,width,imgWidth,imgHeight}), "", "AES")`

## 拖动映射(读实,不是猜的)
`distance = clamp(0, startDistance + ΔclientX / maxClientDistance * 470, 470)`
其中 `maxClientDistance = track.clientWidth - handle.clientWidth`(=296 在 352 宽舞台下)
拼图元素的实际 css x 由控制器把 distance 换算成 `distance/470*maxClientDistance`,
即 **css 位移 ≈ ΔclientX** ——所以「目标 css x」几乎就等于「需要拖的 clientX」。

## 判据(3 张存档图 3/3 一致,双判据互证)
背景图上只有 **2 个白色描边缺口**(一个真、一个诱饵)。缺口是**乘性压暗**:
把拼图块拟合到缺口处 `patch ≈ g * piece`(g≈0.22~0.29),**归一化残差最小**的那个才是答案。
另一个判据 `TM_CCOEFF_NORMED + alpha mask` 给出同一赢家,相对余量 26~37%。

⚠️ 拼图块的纵向位置由 `maxPuzzleY=(336-puzzleSize)` 固定,服务端只判 x。
所以求解器**只返回 x**,调用方不要试图改 y。

本模块是纯函数、无 I/O —— 便于单测和复用;驱动/截图逻辑在 `tools/xhs_pass_captcha.py`。
"""
from __future__ import annotations

import cv2
import numpy as np

#: 舞台设计宽 / 高(bundle 常量 UuQ / DhH)
STAGE_DESIGN_W = 560
STAGE_DESIGN_H = 336
#: 可拖距离上限(bundle 常量 okD)
MAX_DISTANCE = 470
#: 缺口外框相对拼图块每边的余量(白色描边)
HOLE_PAD = 2


def decode_png(data: bytes) -> np.ndarray:
    """PNG 字节 → BGR 图;带 alpha 的返回 BGRA。"""
    arr = np.frombuffer(data, dtype=np.uint8)
    im = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
    if im is None:
        raise ValueError("不是有效图片")
    if im.ndim == 2:
        im = cv2.cvtColor(im, cv2.COLOR_GRAY2BGR)
    return im


def detect_holes(bg: np.ndarray, min_area: int = 1500) -> list[tuple[int, int, int, int]]:
    """检出背景图上的白色描边缺口,返回按 x 排序的 `(x, y, w, h)` 列表。

    依据:redcaptcha 的缺口用纯白(>235 三通道)描边,面积远大于噪点。
    """
    white = ((bg[:, :, 0] > 235) & (bg[:, :, 1] > 235) & (bg[:, :, 2] > 235)).astype(np.uint8)
    white = cv2.dilate(white, np.ones((3, 3), np.uint8))
    cnts, _ = cv2.findContours(white, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    holes: list[tuple[int, int, int, int]] = []
    for c in cnts:
        if cv2.contourArea(c) < min_area:
            continue
        holes.append(tuple(int(v) for v in cv2.boundingRect(c)))
    holes.sort(key=lambda t: t[0])
    return holes


def piece_template(piece: np.ndarray) -> tuple[np.ndarray, np.ndarray, int, int]:
    """从 BGRA 拼图块里裁出不透明内容,返回 `(rgb, mask, off_x, off_y)`。

    `off_x/off_y` 是内容在 90×90 PNG 里的偏移 —— 拼图元素左上角坐标要减去它
    才能得到“内容顶点”坐标。
    """
    if piece.ndim != 3 or piece.shape[2] != 4:
        raise ValueError("拼图块必须是带 alpha 的 PNG")
    alpha = piece[:, :, 3]
    ys, xs = np.where(alpha > 40)
    if not len(xs):
        raise ValueError("拼图块 alpha 全透明")
    x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
    # ⚠️ 必须转 float64:uint8 做 t*t 会溢出,残差会退化成全是 ~1.0(踩过)
    rgb = piece[y0 : y1 + 1, x0 : x1 + 1, :3].astype(np.float64)
    a = alpha[y0 : y1 + 1, x0 : x1 + 1]
    mask = cv2.erode((a > 128).astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
    return rgb, mask, x0, y0


def _gain_residual(bg: np.ndarray, tpl: np.ndarray, mask: np.ndarray, x: int, y: int) -> float:
    """在 `(x,y)` 处拟合影调增益 g 后的归一化残差(越小越像)。"""
    ph, pw = tpl.shape[:2]
    patch = bg[y : y + ph, x : x + pw, :3].astype(np.float64)
    if patch.shape[:2] != (ph, pw):
        return float("inf")
    t, q = tpl[mask], patch[mask]
    den = float(np.sum(t * t))
    if den < 1e-9:
        return float("inf")
    g = float(np.sum(q * t)) / den
    resid = q - g * t
    return float(np.sqrt(np.mean(resid**2)) / max(np.sqrt(np.mean((g * t) ** 2)), 1e-9))


def solve_hole(bg: np.ndarray, piece: np.ndarray, search_pad: int = 6) -> dict:
    """求解:在 2 个缺口里选出真缺口,并给出拼图块应落到的**设计坐标**。

    返回 `{hole, x, y, css_x, rel, candidates}`(x/y 是拼图块内容左上角的设计坐标)。

    判据 = 增益残差最小;同时用 `TM_CCOEFF_NORMED+mask` 复算一次,
    两者不一致时**不信任结果**(把 `agree` 置 False)。
    """
    tpl, mask, _, _ = piece_template(piece)
    holes = detect_holes(bg)
    if not holes:
        raise ValueError("背景图上没有检出缺口")

    candidates = []
    for hx, hy, hw, hh in holes:
        best = None
        for dx in range(-search_pad, search_pad + 1):
            for dy in range(-search_pad, search_pad + 1):
                x, y = hx + HOLE_PAD + dx, hy + HOLE_PAD + dy
                rel = _gain_residual(bg, tpl, mask, x, y)
                if best is None or rel < best[0]:
                    best = (rel, x, y)
        candidates.append({"hole": (hx, hy, hw, hh), "rel": best[0], "x": best[1], "y": best[2]})

    candidates.sort(key=lambda c: c["rel"])
    win = candidates[0]
    scale = bg.shape[1] / float(STAGE_DESIGN_W)

    agree = None
    if len(candidates) > 1:
        # matchTemplate 要求 type 一致且为 CV_8U/CV_32F ⇒ 送 8U 进去、float32 出来
        mm = cv2.matchTemplate(bg.astype(np.uint8), tpl.astype(np.uint8), cv2.TM_CCOEFF_NORMED,
                               mask=mask.astype(np.uint8) * 255)
        agree = True
        for c in candidates:
            x, y = c["x"], c["y"]
            pw, ph = tpl.shape[1], tpl.shape[0]
            if 0 <= y < mm.shape[0] and 0 <= x < mm.shape[1] and y + ph <= bg.shape[0] and x + pw <= bg.shape[1]:
                c["ncc"] = float(mm[y : y + ph, x : x + pw].max())
            else:
                c["ncc"] = -1.0
        ncc_win = max(candidates, key=lambda c: c["ncc"])
        agree = abs(ncc_win["x"] - win["x"]) <= 6

    return {
        "hole": win["hole"],
        "x": win["x"],
        "y": win["y"],
        "css_x": win["x"] * scale,
        "rel": win["rel"],
        "candidates": candidates,
        "agree": agree,
    }


def target_css_x(bg_bytes: bytes, piece_bytes: bytes) -> dict:
    """字节版入口(工具层直接喂两张图)。"""
    return solve_hole(decode_png(bg_bytes), decode_png(piece_bytes))


def build_drag_plan(
    target_css_x: float,
    puzzle_css_x: float,
    stage_css_w: float,
    track_css_w: float,
    handle_css_w: float,
) -> dict:
    """把「拼图块目标 x」换算成拖动计划。

    ⚠️ 实测关系(不是猜):拼图块的 css 位移 ≈ 把手的 clientX 位移,
    因为控制器是 `css_x = distance/470 * maxClientDistance` 而
    `distance = ΔclientX / maxClientDistance * 470` —— 两个 maxClientDistance 对消。

    返回 `{delta, max_distance, stage_scale}`;`delta` 是需要拖过的 clientX。
    """
    delta = float(target_css_x) - float(puzzle_css_x)
    max_distance = max(1.0, float(track_css_w) - float(handle_css_w))
    return {
        "delta": delta,
        "max_distance": max_distance,
        "stage_scale": float(stage_css_w) / STAGE_DESIGN_W,
        "distance_units": delta / max(1e-9, float(stage_css_w) / STAGE_DESIGN_W),
    }


def plan_track(delta: float, steps: int = 40, rng: np.random.Generator | None = None) -> list[list[float]]:
    """生成一条**像人**的轨迹 `[[dx, dy, dt_ms], ...]`(首点必须 `(0,0)`)。

    约束(与页面采集逻辑对齐):
    - 首点 `(0,0)` = mousedown 时刻;末点 dx = delta。
    - 中途先快后慢(ease-out),带 ±1.5px 的纵向抖动。
    - dt 递增(累计毫秒),总时长落在 300~900ms。
    """
    rng = rng or np.random.default_rng()
    steps = max(12, int(steps))
    # ease-out: 速度先大后小,更像人拖到目标附近减速
    t = np.linspace(0.0, 1.0, steps)
    frac = 1.0 - (1.0 - t) ** 2.4
    frac = frac / frac[-1]
    dxs = delta * frac
    total_ms = float(rng.uniform(320, 780))
    # 每步耗时: 前段短、后段长
    w = 0.6 + 0.9 * t
    dts = w / w.sum() * total_ms
    dys = rng.normal(0.0, 1.1, steps)
    out: list[list[float]] = []
    acc = 0.0
    for i in range(steps):
        acc += float(dts[i])
        out.append([round(float(dxs[i]), 2), round(float(dys[i]), 2), round(acc, 1)])
    out[0][0] = 0.0
    out[0][1] = 0.0
    out[-1][0] = round(float(delta), 2)
    return out


def build_submit_payload(track: list[list[float]], elapsed_ms: float, width: float,
                         img_w: float, img_h: float) -> str:
    """按页面 `MaskSlider.d()` 的字段顺序拼 JSON(**页面自己再 AES 加密**)。

    字段顺序必须一致:`mouseEnd, time, track, width, imgWidth, imgHeight`。
    """
    import json

    return json.dumps(
        {
            "mouseEnd": (track[-1][0] if track else 0),
            "time": round(float(elapsed_ms), 1),
            "track": json.dumps(track, separators=(",", ":")),
            "width": round(float(width), 2),
            "imgWidth": round(float(img_w), 2),
            "imgHeight": round(float(img_h), 2),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
