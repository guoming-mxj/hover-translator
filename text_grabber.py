# -*- coding: utf-8 -*-
"""
文本抓取（v2 — 精确取词）：
1) UIA —— 用 TextPattern.RangeFromPoint 直接取鼠标下的文本范围
2) OCR —— 定位鼠标所在行 -> 列投影切出真实词框 -> 只识别鼠标正下方的那个词框

v1 的问题（已修）：
- OCR 拿到整行文本后直接"取中间词"，完全不看鼠标横向位置 -> 抓成同行的别的词
- 行匹配太宽松，鼠标在两行之间也会硬抓最近一行 -> 抓成上/下一行的词
- UIA 用 DocumentRange 全文 + 中间词，同样抓错；且打包漏了 pywinauto
"""
import re
import time
import threading

import config

# ---------------- OCR 懒加载（模型加载较慢，只在首次需要时加载） ----------------
_ocr_engine = None
_ocr_lock = threading.Lock()
_last_ocr_time = 0.0
_last_ocr_key = None      # 上次 OCR 的量化坐标，用于位置缓存
_last_ocr_word = None
_last_fail_time = 0.0     # 同一位置取词失败后的冷却，避免悬停空白处空烧 CPU


def _get_ocr():
    global _ocr_engine
    with _ocr_lock:
        if _ocr_engine is None:
            from rapidocr_onnxruntime import RapidOCR
            _ocr_engine = RapidOCR()
    return _ocr_engine


# =====================================================================
#  UIA 取词
# =====================================================================

def _uia_word_at(x, y):
    """
    用 UIA TextPattern.RangeFromPoint(x, y) 精确取鼠标下的文本。
    Chrome/Edge 默认不开辅助功能时取不到，会返回 None 交给 OCR 兜底。
    """
    try:
        from pywinauto.uia_element_info import UIAElementInfo
        from pywinauto.uia_defines import IUIA
    except Exception:
        return None

    # ---- 黑名单：自身进程窗口不取 ----
    try:
        import win32gui
        import win32process
        import psutil
        hwnd = win32gui.WindowFromPoint((x, y))
        if hwnd:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            try:
                exe = (psutil.Process(pid).name() or "").lower()
                if exe in {e.lower() for e in config.BLACKLIST_EXE}:
                    return None
            except Exception:
                pass
    except Exception:
        pass

    try:
        elem = UIAElementInfo.from_point(x, y)
    except Exception:
        return None
    if elem is None:
        return None

    # ---- 1) TextPattern + RangeFromPoint：最精确，直接就是鼠标下的词 ----
    text = _uia_range_from_point(elem, x, y)
    if text:
        return _clean_word(text)

    # ---- 2) 短控件（按钮/菜单项/标签/链接）整体取 ----
    for target in (elem, getattr(elem, "parent", None)):
        if target is None:
            continue
        try:
            ctype = (target.control_type or "").lower()
            if ctype not in ("text", "hyperlink", "button", "menuitem",
                             "tabitem", "listitem", "treeitem", "checkbox",
                             "radiobutton", "headeritem"):
                continue
            full_text = (target.window_text or target.name or "").strip()
            if not full_text or not _contains_english(full_text):
                continue
            # 只有短文本才整体返回，长文本整体返回必抓错
            if len(full_text) <= 48:
                return _clean_word(full_text)
        except Exception:
            continue

    return None


def _uia_range_from_point(elem, x, y):
    """取鼠标下 TextPattern 的文本范围"""
    try:
        from comtypes.gen import UIAutomationClient as UIAc
    except Exception:
        UIAc = None

    try:
        from pywinauto.uia_defines import IUIA
        uia = IUIA()
        pid = getattr(uia, "UIA_TextPatternId", 10014)
        uia_elem = elem._element
        pattern = uia_elem.GetCurrentPattern(pid)
        if not pattern:
            return None

        if UIAc is not None:
            tp = pattern.QueryInterface(UIAc.IUIAutomationTextPattern)
        else:
            tp = pattern

        pt = _make_point(x, y, UIAc)
        if pt is None:
            return None
        rng = tp.RangeFromPoint(pt)
        if rng is None:
            return None
        txt = rng.GetText(300) or ""
        return txt.strip() or None
    except Exception:
        return None


def _make_point(x, y, UIAc=None):
    """构造 UIA 需要的 POINT 结构体"""
    candidates = []
    if UIAc is not None:
        candidates.append(getattr(UIAc, "POINT", None))
        candidates.append(getattr(UIAc, "tagPOINT", None))
    try:
        from comtypes.automation import POINT
        candidates.append(POINT)
    except Exception:
        pass
    try:
        import ctypes
        from ctypes import wintypes
        candidates.append(wintypes.POINT)
    except Exception:
        pass

    for cls in candidates:
        if cls is None:
            continue
        try:
            p = cls()
            p.X = int(x)
            p.Y = int(y)
            return p
        except Exception:
            continue
    return None


# =====================================================================
#  OCR 取词（行 -> 词框 -> 单框识别）
# =====================================================================

def _ocr_word_at(x, y):
    global _last_ocr_time, _last_ocr_key, _last_ocr_word, _last_fail_time

    if not config.ENABLE_OCR_FALLBACK:
        return None

    # 位置缓存：鼠标几乎没动就直接复用上次结果（省掉一整次 OCR）
    qx, qy = int(x) // 3, int(y) // 3
    key = (qx, qy)
    if key == _last_ocr_key and _last_ocr_word is not None:
        return _last_ocr_word

    now = time.time()
    # 同一位置刚失败过 -> 冷却期内不再重试（悬停空白处不空烧 CPU）
    if key == _last_ocr_key and now - _last_fail_time < 0.8:
        return None
    if now - _last_ocr_time < config.OCR_MIN_INTERVAL:
        return None
    _last_ocr_time = now

    try:
        import mss
        import numpy as np
        from PIL import Image

        W, H = config.OCR_REGION_W, config.OCR_REGION_H
        left = int(x - W / 2)
        top = int(y - H / 2)
        mon_left, mon_top = _virtual_screen_origin()
        left = max(left, mon_left)
        top = max(top, mon_top)

        bbox = {"left": left, "top": top, "width": W, "height": H}
        with mss.mss() as sct:
            shot = sct.grab(bbox)
            img = Image.frombytes("RGB", shot.size, shot.rgb)

        S = config.OCR_SCALE
        big = img.resize((img.width * S, img.height * S), Image.LANCZOS)
        arr = np.array(big)

        ocr = _get_ocr()
        result, _ = ocr(arr)
        if not result:
            _last_ocr_key, _last_ocr_word = key, None
            _last_fail_time = time.time()
            return None

        # 鼠标在放大后图像中的坐标
        cx = (x - left) * S
        cy = (y - top) * S

        line = _find_line_at(result, cx, cy)
        if line is None:
            _last_ocr_key, _last_ocr_word = key, None
            _last_fail_time = time.time()
            return None

        word = _word_in_line(arr, line, cx)
        _last_ocr_key, _last_ocr_word = key, word
        if not word:
            _last_fail_time = time.time()
        return word
    except Exception:
        _last_fail_time = time.time()
        return None


def _virtual_screen_origin():
    """多显示器时 mss 的坐标原点是主屏左上角，需要按虚拟屏幕校正"""
    try:
        import mss
        with mss.mss() as sct:
            mon = sct.monitors[0]
            return int(mon["left"]), int(mon["top"])
    except Exception:
        return 0, 0


def _find_line_at(result, cx, cy):
    """
    找鼠标所在的文本行。
    严格：必须纵向落在行框内（容差按行高自适应），绝不硬抓相邻行。
    """
    best = None
    best_dy = float("inf")
    for box, text, score in result:
        try:
            score = float(score)
        except Exception:
            score = 1.0
        if score < config.OCR_MIN_SCORE:
            continue

        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        lh = max(y1 - y0, 1.0)

        # 纵向：鼠标必须在行内（或紧贴行边缘）
        tol_y = lh * config.LINE_TOLERANCE_RATIO
        if not (y0 - tol_y <= cy <= y1 + tol_y):
            continue

        # 横向：鼠标必须在这行文字的横向范围内
        tol_x = max(8.0 * config.OCR_SCALE, lh * 0.6)
        if not (x0 - tol_x <= cx <= x1 + tol_x):
            continue

        dy = 0.0 if y0 <= cy <= y1 else min(abs(cy - y0), abs(cy - y1))
        if dy < best_dy:
            best_dy = dy
            best = {"box": (x0, x1, y0, y1), "text": text, "h": lh}
    return best


def _word_in_line(arr, line, cx):
    """
    在已定位的行里，用列投影切出真实词框，只识别鼠标正下方的那个词框。
    """
    import numpy as np

    x0, x1, y0, y1 = line["box"]
    lh = line["h"]
    H_img, W_img = arr.shape[:2]

    # 裁出行（上下留一点余量，避开裁掉上下延伸笔画）
    pad_y = max(2, int(lh * 0.12))
    ry0 = max(int(y0) - pad_y, 0)
    ry1 = min(int(y1) + pad_y, H_img)
    rx0 = max(int(x0) - 2, 0)
    rx1 = min(int(x1) + 2, W_img)
    if ry1 - ry0 < 6 or rx1 - rx0 < 6:
        return None

    line_img = arr[ry0:ry1, rx0:rx1]
    segs = _segment_words(line_img)

    if not segs:
        # 切词失败：退回"按字符宽度比例估算鼠标对应的词"
        return _estimate_word_by_ratio(line["text"], cx, x0, x1)

    rel_x = cx - rx0
    seg = _pick_segment(segs, rel_x, tolerance=lh * 0.9)
    if seg is None:
        return None

    a, b = seg
    pad = max(2, int(lh * 0.06))
    a = max(a - pad, 0)
    b = min(b + pad, line_img.shape[1])
    crop = line_img[:, a:b]

    text = _recognize_single(crop)
    if text and _contains_english(text):
        return _clean_word(text)

    # 单框识别失败 -> 用该词框占行宽的比例，反推行文本里的对应词
    return _estimate_word_by_ratio(line["text"], (a + b) / 2 + rx0, x0, x1)


def _segment_words(line_img):
    """
    列投影切词：返回 [(x0, x1), ...]（相对 line_img 的像素坐标）。
    依据"词间空格宽度 > 字母间间隙"把一行切成若干词框。
    """
    import numpy as np

    if line_img.ndim == 3:
        gray = line_img[:, :, :3].astype(np.float32).mean(axis=2)
    else:
        gray = line_img.astype(np.float32)

    h, w = gray.shape[:2]
    if h < 6 or w < 6:
        return []

    # 判断背景亮暗（深色主题 / 浅色主题都要处理）
    bg = float(np.median(gray))
    if bg > 127:
        ink = gray < (bg - 38)
    else:
        ink = gray > (bg + 38)
    if not ink.any():
        return []

    col = ink.sum(axis=0)
    thresh = max(1, int(h * 0.035))
    has = col > thresh

    raw = []
    start = None
    for i, v in enumerate(has):
        if v and start is None:
            start = i
        elif not v and start is not None:
            raw.append([start, i])
            start = None
    if start is not None:
        raw.append([start, w])
    if not raw:
        return []

    # 合并字母间小间隙；词间空格留作分隔
    min_gap = max(3, int(h * 0.13))
    merged = [raw[0][:]]
    for s in raw[1:]:
        if s[0] - merged[-1][1] <= min_gap:
            merged[-1][1] = s[1]
        else:
            merged.append(s[:])

    # 过滤过窄的噪点段
    min_w = max(2, int(h * 0.10))
    return [(a, b) for a, b in merged if (b - a) >= min_w]


def _pick_segment(segs, rel_x, tolerance):
    """选包含鼠标的词框；不在任何词框上时，只在容差内取最近的（避免抓邻词）"""
    for a, b in segs:
        if a <= rel_x <= b:
            return (a, b)
    best, bd = None, float("inf")
    for a, b in segs:
        d = (a - rel_x) if rel_x < a else (rel_x - b)
        if d < bd:
            bd, best = d, (a, b)
    if best is not None and bd <= tolerance:
        return best
    return None


def _recognize_single(crop):
    """对单个词框做识别（优先走 rec 单框路径，失败回退整图 OCR）"""
    try:
        import numpy as np
        ocr = _get_ocr()
        try:
            rec_res, _ = ocr.text_recognizer([np.ascontiguousarray(crop)])
            if rec_res:
                txt, score = rec_res[0][0], rec_res[0][1]
                try:
                    if float(score) < config.OCR_MIN_SCORE:
                        return None
                except Exception:
                    pass
                if txt:
                    return txt.strip()
        except Exception:
            pass

        res, _ = ocr(np.ascontiguousarray(crop))
        if res:
            return (res[0][1] or "").strip()
    except Exception:
        pass
    return None


def _estimate_word_by_ratio(line_text, px, x0, x1):
    """兜底：按字符宽度加权估算鼠标对应行文本里的哪个词"""
    words = list(_WORD_RE.finditer(line_text or ""))
    if not words:
        return None
    if len(words) == 1:
        return _clean_word(words[0].group(0))

    # 逐字符宽度权重（英文字符近似宽度，单位：em）
    def cw(ch):
        if ch in "iljtIf.,;:'|!":
            return 0.30
        if ch in "mwMW":
            return 0.88
        if ch == " ":
            return 0.30
        if ch.isupper():
            return 0.68
        if ch.isdigit():
            return 0.56
        return 0.52

    total = 0.0
    spans = []
    for m in words:
        s = m.group(0)
        w = sum(cw(c) for c in s)
        spans.append((m.start(), m.end(), w))
        total += w
    # 词间空格的粗略占位
    gap_w = 0.30
    total += gap_w * (len(words) - 1)
    if total <= 0:
        return None

    ratio = (px - x0) / max(x1 - x0, 1.0)
    ratio = min(max(ratio, 0.0), 1.0)
    target = ratio * total

    acc = 0.0
    for i, (s, e, w) in enumerate(spans):
        if acc <= target <= acc + w:
            return _clean_word(line_text[s:e])
        acc += w + gap_w

    # 落在空格上 -> 取最近的词
    acc = 0.0
    best_i, best_d = 0, float("inf")
    for i, (s, e, w) in enumerate(spans):
        mid = acc + w / 2
        d = abs(mid - target)
        if d < best_d:
            best_d, best_i = d, i
        acc += w + gap_w
    s, e, _ = spans[best_i]
    return _clean_word(line_text[s:e])


# =====================================================================
#  公共入口
# =====================================================================

# 浏览器渲染窗口类名：这些窗口里 UIA 默认取不到网页文本，靠 OCR
_BROWSER_RENDER_CLASSES = (
    "chrome_renderwidgethosthwnd",   # Chrome / Edge
    "mozillawindowclass",            # Firefox
    "mozillacontentwindowclass",
)


def _window_class_at(x, y):
    try:
        import win32gui
        hwnd = win32gui.WindowFromPoint((x, y))
        if hwnd:
            return (win32gui.GetClassName(hwnd) or "").lower()
    except Exception:
        pass
    return ""


def grab_text_at(x, y):
    """返回鼠标下的英文单词/短语，失败返回 None"""
    import app_log

    wclass = _window_class_at(x, y)
    is_browser = any(c in wclass for c in _BROWSER_RENDER_CLASSES)

    if is_browser:
        text = _uia_word_at(x, y)
        if text:
            app_log.log(f"浏览器 class={wclass}, UIA取词={text!r}")
            return text
        text = _ocr_word_at(x, y)
        app_log.log(f"浏览器 OCR取词={text!r} @ {x},{y}")
        return text

    text = _uia_word_at(x, y)
    if text:
        app_log.log(f"UIA取词={text!r} @ {x},{y}")
        return text
    text = _ocr_word_at(x, y)
    app_log.log(f"OCR取词={text!r} @ {x},{y}")
    return text


def preheat_ocr():
    """启动时后台预热 OCR 模型，避免首次悬停等待"""
    def _w():
        try:
            _get_ocr()
            import app_log
            app_log.log("OCR 模型预热完成")
        except Exception as e:
            import app_log
            app_log.log(f"OCR 预热失败: {e}")
    threading.Thread(target=_w, daemon=True).start()


# =====================================================================
#  工具函数
# =====================================================================

_ENGLISH_RE = re.compile(r"[A-Za-z]")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’\-]*")


def _contains_english(s):
    return bool(_ENGLISH_RE.search(s or ""))


def _clean_word(text):
    """把识别/取到的原始片段清洗成一个可翻译的词或短语"""
    if not text:
        return None
    t = text.replace("\n", " ").replace("\r", " ")
    t = re.sub(r"\s+", " ", t).strip()
    if not t or not _contains_english(t):
        return None

    words = _WORD_RE.findall(t)
    if not words:
        return None

    # 已是干净的单个词（最常见路径）
    if len(words) == 1:
        w = words[0].strip("-'’")
        if len(w) < 2 and w.lower() not in ("a", "i"):
            return None
        return w.lower()

    # 短短语（按钮/菜单/标题）整体返回
    if len(t) <= 48 and len(words) <= 5:
        stripped = re.sub(r"[^A-Za-z'’\-\s]", "", t)
        stripped = re.sub(r"\s+", " ", stripped).strip(" -'’")
        return stripped.lower() or None

    # 长文本：只取第一个实词（配合词框裁剪后基本不会走到这里）
    stop = {"a", "an", "the", "of", "to", "in", "on", "at", "and", "or",
            "is", "are", "was", "were", "be", "for", "with", "by", "as"}
    for w in words:
        if w.lower() not in stop and len(w) > 1:
            return w.lower()
    return words[0].lower()
