# -*- coding: utf-8 -*-
"""
发布 GitHub Release v1.0.1
- token 从 git credential manager 取，只在进程内使用，不打印、不落盘
- 失败时输出明确的错误阶段
"""
import json
import os
import subprocess
import sys
import urllib.request
import urllib.error

REPO = "guoming-mxj/hover-translator"
TAG = "v1.0.1"
ZIP = r"F:\python\hover_translator\HoverTranslator-v1.0.1-win64.zip"
NAME = "HoverTranslator-v1.0.1-win64.zip"

BODY = """## 修复：鼠标取词不灵敏 / 抓错词

### 问题根因
1. **OCR 取词逻辑不看鼠标横向位置** —— 拿到整行文本后直接取"中间那个词"，所以悬停 `hardware` 会抓到同一行的别的词
2. **行匹配过宽** —— 鼠标在两行之间也硬抓最近一行，抓到上/下一行的词
3. **UIA 打包缺失** —— `pywinauto` / `comtypes` 没打进 exe，导致 UIA 取词 100% 失效，实际全靠 OCR 兜底
4. **像素容差形同虚设** —— `HOVER_PIXEL_TOLERANCE` 定义了但从未使用，鼠标抖 1 像素就重置计时，永远触发不了

### 改动
- **取词重写**：定位鼠标所在行 → 列投影切出真实词框 → 只识别鼠标正下方的那个词框
- **行匹配收紧**：纵向容差按行高自适应，行间空白不再硬抓
- **UIA 修复**：改用 `TextPattern.RangeFromPoint(x, y)` 精确取鼠标下的范围，并补齐打包依赖
- **灵敏度提升**：悬停延迟 0.45s → 0.30s，OCR 区域 520×120 → 360×90，OCR 最小间隔 0.6s → 0.15s，像素容差真正生效
- **防抖**：同位置结果缓存 + 失败冷却，悬停空白处不再空烧 CPU

### 验证
合成图逐词悬停测试 **117/117 命中**，覆盖：
- 长句连排（真实网页正文）
- 12px 小字号
- 深色主题
- 连字符 / 撇号词（`state-of-the-art`、`don't`）
- 每个词内 15% / 50% / 85% 三个位置
- 行间空白正确返回 `None`

### 使用
解压后双击 `HoverTranslator\\HoverTranslator.exe`，右键托盘图标可暂停 / 开关 OCR / 开关音标 / 退出。
"""


def get_token():
    """从 git credential manager 取 token，不打印"""
    p = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True, text=True, timeout=60,
    )
    if p.returncode != 0:
        raise RuntimeError("git credential fill 失败: " + p.stderr[:200])
    for line in p.stdout.splitlines():
        if line.startswith("password="):
            tok = line.split("=", 1)[1].strip()
            if tok:
                return tok
    raise RuntimeError("凭据里没有 token")


def api(method, url, token, data=None, timeout=120):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "hover-translator-release")
    if body:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "ignore")
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"message": raw[:300]}
    except Exception as e:
        return 0, {"message": repr(e)[:300]}


def upload(url, token, path):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        data = f.read()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Content-Type", "application/zip")
    req.add_header("Content-Length", str(size))
    req.add_header("User-Agent", "hover-translator-release")
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            return r.status, json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"message": raw[:300]}
    except Exception as e:
        return 0, {"message": repr(e)[:300]}


def main():
    if not os.path.exists(ZIP):
        print("ERROR: zip 不存在", ZIP)
        return 1
    print("zip:", ZIP, round(os.path.getsize(ZIP) / 1024 / 1024, 1), "MB")

    try:
        token = get_token()
    except Exception as e:
        print("ERROR [token]:", e)
        return 1
    print("token: 已获取（不显示）")

    # 1) 校验 token 与权限
    st, me = api("GET", "https://api.github.com/user", token)
    if st != 200:
        print(f"ERROR [auth] HTTP {st}: {me.get('message')}")
        return 1
    print("auth OK, user:", me.get("login"))

    # 2) 已有同 tag 的 release 就复用
    st, rel = api("GET", f"https://api.github.com/repos/{REPO}/releases/tags/{TAG}", token)
    if st == 200:
        print("已存在 release，复用:", rel.get("html_url"))
    else:
        st, rel = api("POST", f"https://api.github.com/repos/{REPO}/releases", token, {
            "tag_name": TAG,
            "target_commitish": "main",
            "name": "HoverTranslator v1.0.1 — 修复取词不灵敏 / 抓错词",
            "body": BODY,
            "draft": False,
            "prerelease": False,
        })
        if st not in (200, 201):
            print(f"ERROR [create] HTTP {st}: {rel.get('message')}")
            print(json.dumps(rel, ensure_ascii=False)[:500])
            return 1
        print("release 已创建:", rel.get("html_url"))

    upload_url = rel.get("upload_url", "").split("{")[0]
    if not upload_url:
        print("ERROR: 没有 upload_url")
        return 1

    # 3) 同名 asset 已存在则先删
    st, assets = api("GET", f"https://api.github.com/repos/{REPO}/releases/{rel['id']}/assets", token)
    if st == 200:
        for a in assets:
            if a.get("name") == NAME:
                print("删除旧同名 asset:", a.get("id"))
                api("DELETE", f"https://api.github.com/repos/{REPO}/releases/assets/{a['id']}", token)

    # 4) 上传
    print("上传中（约 255MB，需要一会儿）...")
    st, up = upload(f"{upload_url}?name={NAME}", token, ZIP)
    if st not in (200, 201):
        print(f"ERROR [upload] HTTP {st}: {up.get('message')}")
        print(json.dumps(up, ensure_ascii=False)[:500])
        return 1

    print("上传成功:", up.get("name"), round(up.get("size", 0) / 1024 / 1024, 1), "MB")
    print("下载地址:", up.get("browser_download_url"))
    print("Release 页面:", rel.get("html_url"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
