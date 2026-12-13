"""
清华云盘（cloud.tsinghua.edu.cn，Seafile 网盘）目录批量下载工具。

网页"批量下载"会把文件打包成 zip 且有总大小限制；本工具逐个文件
走下载直链，不受该限制。支持断点续传与增量同步。

用法：
  1. 复制 config.example.json 为 config.json，填入 sessionid 和 url
  2. python cloud_downloader.py --list-only   # 只看清单
     python cloud_downloader.py               # 下载到 downloads 目录
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://cloud.tsinghua.edu.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36")
MAX_RETRY = 5
API_DELAY = 0.3


class ZeroHeadError(RuntimeError):
    pass


def human(n):
    """字节数转可读字符串"""
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d B" % n) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def parse_url(url):
    """从库页面 URL 解析 (repo, path)"""
    url = url.strip()
    m = re.search(r"/library/([0-9a-fA-F-]{36})(/[^?]*)?", url)
    if not m:
        raise SystemExit("url 应为库页面的地址栏 URL")
    segs = [s for s in urllib.parse.unquote(m.group(2) or "").split("/") if s]
    return m.group(1), "/" + "/".join(segs[1:]) + ("/" if len(segs) > 1 else "")


class Cloud(object):
    """云盘只读客户端：列目录、取下载直链、下载文件"""

    def __init__(self, sessionid):
        self.headers = {
            "User-Agent": UA,
            "Cookie": "sessionid=" + sessionid,
            "Referer": BASE + "/",
            "Accept": "application/json, text/plain, */*",
        }

    def _open(self, req, timeout):
        return urllib.request.urlopen(req, timeout=timeout)

    def api(self, path_qs):
        """GET 一个 API 并解析 JSON，5xx/网络错误自动重试"""
        req = urllib.request.Request(BASE + path_qs, headers=self.headers)
        for attempt in range(MAX_RETRY):
            try:
                with self._open(req, timeout=60) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as ex:
                if ex.code < 500:
                    raise
                if attempt == MAX_RETRY - 1:
                    raise
                time.sleep(1.5 * (attempt + 1))
            except (urllib.error.URLError, OSError):
                if attempt == MAX_RETRY - 1:
                    raise
                time.sleep(1.5 * (attempt + 1))

    def list_dir(self, repo, path):
        """列目录（自动翻页），返回 dirent 列表"""
        items, t = [], ""
        while True:
            qs = "/api/v2.1/repos/%s/dir/?p=%s&with_thumbnail=false" % (
                repo, urllib.parse.quote(path, safe=""))
            if t:
                qs += "&t=%s&type=d" % t
            data = self.api(qs)
            items += data.get("dirent_list", [])
            t = data.get("more_token") or ""
            if not t:
                return items

    def file_url(self, repo, path, name):
        """取单文件下载直链和大小"""
        qs = "/api2/repos/%s/file/?p=%s&dl=1" % (repo, urllib.parse.quote(path, safe=""))
        data = self.api(qs)
        url = data if isinstance(data, str) else (data.get("url") if data else None)
        if not url:
            raise RuntimeError("拿不到下载链接，API 返回: %s" % json.dumps(data)[:200])
        size = self.api("/api2/repos/%s/file/detail/?p=%s" %
                        (repo, urllib.parse.quote(path, safe=""))).get("size", 0)
        return url, int(size or 0)

    def download(self, url, dest, expected=0):
        """流式下载到 dest，支持 .part 断点续传"""
        tmp = dest + ".part"
        for attempt in range(MAX_RETRY):
            start = os.path.getsize(tmp) if os.path.exists(tmp) else 0
            headers = {"User-Agent": UA, "Accept": "*/*"}
            if start > 0:
                headers["Range"] = "bytes=%d-" % start
            try:
                req = urllib.request.Request(url, headers=headers)
                with self._open(req, timeout=120) as r:
                    code = r.getcode()
                    if code == 416:
                        size = os.path.getsize(tmp) if os.path.exists(tmp) else 0
                        if not expected or size == expected:
                            os.replace(tmp, dest)
                            return size
                        start = 0
                        continue
                    append = (code == 206 and start > 0)
                    done = start if append else 0
                    mode = "ab" if append else "wb"
                    last = done
                    with open(tmp, mode) as f:
                        while True:
                            chunk = r.read(1 << 20)
                            if not chunk:
                                break
                            f.write(chunk)
                            done += len(chunk)
                            if done - last >= (64 << 20):
                                last = done
                                print("      ... 已下载 %s / %s" %
                                      (human(done), human(expected or 0)), flush=True)
                size = os.path.getsize(tmp)
                if expected and size != expected:
                    raise RuntimeError("大小不符（得到 %d，应为 %d）" % (size, expected))
                with open(tmp, "rb") as f:
                    if f.read(16) == b"\x00" * 16:
                        os.remove(tmp)
                        raise ZeroHeadError("文件头部全零（云端源文件缺块损坏）")
                os.replace(tmp, dest)
                return size
            except ZeroHeadError:
                raise
            except (urllib.error.HTTPError, urllib.error.URLError, OSError) as ex:
                if isinstance(ex, urllib.error.HTTPError) and \
                        400 <= ex.code < 500 and ex.code != 416:
                    raise
                if attempt == MAX_RETRY - 1:
                    raise
                time.sleep(1.5 * (attempt + 1))

    def download_file(self, repo, path, name, dest, expected=0):
        """下载单文件，token 失效(403/404/410)时换新 token 重试"""
        last_err = None
        for _ in range(4):
            url, exp = self.file_url(repo, path, name)
            try:
                return self.download(url, dest, expected=exp or expected)
            except urllib.error.HTTPError as ex:
                if ex.code in (403, 410, 404):
                    last_err = ex
                    time.sleep(0.5)
                    continue
                raise
        raise last_err


def walk(cloud, repo, base, path, files):
    """递归收集 (相对路径, 大小, mtime)，相对路径以起始目录为基准"""
    for item in cloud.list_dir(repo, path):
        if item.get("type") == "dir":
            walk(cloud, repo, base, path.rstrip("/") + "/" + item["name"], files)
            time.sleep(API_DELAY)
        else:
            full = (path.rstrip("/") + "/" + item["name"]).strip("/")
            stem = base.strip("/")
            rel = full[len(stem) + 1:] if stem else full
            files.append((rel, int(item.get("size") or 0), int(item.get("mtime") or 0)))


def dest_for(out_root, rel):
    """云端相对路径转本地路径（替换 Windows 非法字符）"""
    return os.path.join(out_root, *[re.sub(r'[<>:"/\\|?*]', "_", s).rstrip(" .") or "_"
                                    for s in rel.split("/")])


def probe(cloud, repo, base, files):
    """取第一个文件拉 1KB，验证下载通道"""
    rel, size, _ = files[0]
    print("探针文件: %s (%s)" % (rel, human(size)))
    url, exp = cloud.file_url(repo, base.rstrip("/") + "/" + rel, rel.split("/")[-1])
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    req.add_unredirected_header("Range", "bytes=0-1023")
    with cloud._open(req, timeout=30) as r:
        data = r.read(1024)
        print("HTTP %s，收到 %d 字节，服务器报告文件大小 %s" %
              (r.getcode(), len(data), human(exp)))
    print("=> 探针通过，可以正式下载")


def load_config(script_dir):
    """读取 config.json，校验必填项"""
    p = os.path.join(script_dir, "config.json")
    if not os.path.isfile(p):
        raise SystemExit("缺少 config.json。请复制 config.example.json 为 config.json"
                         "并填写 sessionid 和 url，详见 README.md。")
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            cfg = json.load(f)
    except (ValueError, OSError) as ex:
        raise SystemExit("config.json 解析失败: %s" % ex)
    for key in ("sessionid", "url"):
        if not cfg.get(key):
            raise SystemExit("config.json 缺少 %s，详见 README.md。" % key)
    return cfg


def main():
    ap = argparse.ArgumentParser(
        description="清华云盘目录批量下载（逐文件直链，绕开打包 zip 的大小限制）")
    ap.add_argument("--path", default=None, help="库内起始目录（覆盖 url 中的目录）")
    ap.add_argument("--out", default=None, help="本地输出目录（默认 ./downloads）")
    ap.add_argument("--list-only", action="store_true", help="只列出文件清单，不下载")
    ap.add_argument("--probe", action="store_true", help="只验证下载通道（拉 1KB）")
    ap.add_argument("--max-files", type=int, default=0, help="只下载前 N 个文件（0=全部）")
    ap.add_argument("--delay", type=float, default=None, help="文件间间隔秒数（默认 0.3）")
    args = ap.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    cfg = load_config(script_dir)
    repo, root = parse_url(cfg["url"])
    root = args.path or root
    out_root = os.path.abspath(args.out or cfg.get("out") or "./downloads")
    delay = args.delay if args.delay is not None else \
        float(cfg.get("delay", API_DELAY))

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    print("云端目录 : %s" % root)
    print("本地目录 : %s" % out_root)
    print()

    cloud = Cloud(cfg["sessionid"])
    files = []
    try:
        walk(cloud, repo, root, root, files)
    except urllib.error.HTTPError as ex:
        if ex.code == 404:
            print("路径 %s 在库中不存在(HTTP 404)。库根目录实际内容：" % root)
            for it in cloud.list_dir(repo, "/")[:20]:
                print("  %s/ %s" % ("[目录]" if it.get("type") == "dir" else "[文件]",
                                     it["name"]))
            print("请把 config.json 的 url 改为包含上述目录的页面地址，"
                  "或用 --path 指定库内目录。")
            sys.exit(1)
        raise
    total = sum(s for _, s, _ in files)
    print("共找到 %d 个文件，总大小 %s" % (len(files), human(total)))
    for i, (rel, size, _) in enumerate(files, 1):
        print("  %3d. %s  (%s)" % (i, rel, human(size)))
    print()

    if args.list_only:
        return

    if args.probe:
        if not files:
            raise SystemExit("目录为空，无法探针")
        probe(cloud, repo, root, files)
        return

    todo = files[:args.max_files] if args.max_files else files
    ok = skipped = 0
    failed = []
    base = root.rstrip("/")
    for i, (rel, size, mtime) in enumerate(todo, 1):
        dest = dest_for(out_root, rel)
        ddir = os.path.dirname(dest)
        if ddir:
            os.makedirs(ddir, exist_ok=True)
        if os.path.exists(dest) and (not size or os.path.getsize(dest) == size):
            if rel.lower().endswith(".pdf"):
                with open(dest, "rb") as f:
                    head = f.read(8)
                if head.startswith(b"%PDF"):
                    print("[%d/%d] 跳过（已存在且校验通过）: %s" % (i, len(todo), rel),
                          flush=True)
                    skipped += 1
                    continue
                print("[%d/%d] 本地副本头部异常，删除重下: %s" % (i, len(todo), rel),
                      flush=True)
                os.remove(dest)
            else:
                print("[%d/%d] 跳过（已存在）: %s" % (i, len(todo), rel), flush=True)
                skipped += 1
                continue
        print("[%d/%d] %s (%s)" % (i, len(todo), rel, human(size)), flush=True)
        got = None
        try:
            got = cloud.download_file(repo, base + "/" + rel, rel.split("/")[-1], dest,
                                      expected=size)
        except ZeroHeadError as ex:
            failed.append(rel)
            print("      云端文件损坏（服务端数据缺失，需重新上传）: %s" % ex, flush=True)
            continue
        except Exception as ex:
            failed.append(rel)
            print("      失败: %r" % ex, flush=True)
        if got is not None:
            if mtime:
                os.utime(dest, (mtime, mtime))
            ok += 1
            print("      完成: %s" % human(got), flush=True)
        time.sleep(delay)

    print()
    print("汇总：成功 %d，跳过 %d，失败 %d（共 %d）" % (ok, skipped, len(failed), len(todo)))
    if failed:
        print("失败清单（重跑可续传/重试）：")
        for f in failed:
            print("  - " + f)
        sys.exit(1)


if __name__ == "__main__":
    main()
