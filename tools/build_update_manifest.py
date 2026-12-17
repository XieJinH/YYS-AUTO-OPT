# -*- coding: utf-8 -*-
"""生成 update_manifest.json（发版前在项目根目录运行）。

用法（在项目根目录）：
    python tools/build_update_manifest.py

行为：
- 版本号取 version.py 的 VERSION，更新说明默认取「更新日志.txt」里该版本条目；
- 扫描发行所需文件，逐个计算 SHA-256 与大小（排除测试、工具、运行产物、缓存等）；
- 与已有 update_manifest.json 比较，自动把「旧版有、新版没有」的文件记入 removed，
  供客户端自动清理已废弃文件；
- 生成后请把新版本文件和 update_manifest.json 一起提交、推送到 main 分支，
  客户端下一次检查即可看到新版本。清单本身不列在 files 里（无法自包含哈希）。

注意：这个脚本只负责生成清单，不负责改版本号、不提交 git、不推送。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import updater  # noqa: E402
import version  # noqa: E402


# 不进入发行清单的顶层目录（开发/版本库/运行产物）。
EXCLUDED_TOP_DIRS = frozenset({
    ".git", ".vscode", ".idea", ".pytest_cache", ".mypy_cache",
    "logs", "__pycache__", "tests", "tools",
})
# 不进入发行清单的顶层文件（运行时配置、开发交接文档、清单自身）。
EXCLUDED_TOP_FILES = frozenset({
    "config.json", "usage_records.json", "HANDOFF.md", updater.MANIFEST_FILENAME,
})
EXCLUDED_ANY_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache"})
EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".log", ".part", ".tmp", ".swp")

_CHANGELOG = os.path.join("使用文档第一次使用必看", "更新日志.txt")
_VERSION_LINE = re.compile(r"^[vV]\d+(?:\.\d+){1,3}(?:-[0-9A-Za-z.-]+)?(?=\s|\t|$)")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(updater.DOWNLOAD_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def collect_release_files(root: str) -> List[str]:
    """按稳定顺序返回应进入发行清单的相对路径（正斜杠）。"""
    root = os.path.abspath(root)
    result: List[str] = []
    for current, dirs, files in os.walk(root):
        rel_dir = os.path.relpath(current, root)
        is_top = rel_dir == "."
        kept_dirs = []
        for name in sorted(dirs):
            if name in EXCLUDED_ANY_DIRS or name.startswith(".update_"):
                continue
            if is_top and name in EXCLUDED_TOP_DIRS:
                continue
            kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in sorted(files):
            rel = name if is_top else os.path.join(rel_dir, name)
            rel = rel.replace(os.sep, "/")
            if is_top and name in EXCLUDED_TOP_FILES:
                continue
            if name.lower().endswith(EXCLUDED_SUFFIXES):
                continue
            if name.startswith(".manifest_") and name.endswith(".tmp"):
                continue
            result.append(rel)
    result.sort()
    return result


def read_changelog_notes(root: str, version_text: str) -> Tuple[str, ...]:
    """从更新日志中读取当前版本条目（版本标题行到下一个空行之间）。"""
    path = os.path.join(root, *_CHANGELOG.split("/"))
    if not os.path.isfile(path):
        return ()
    with open(path, "r", encoding="utf-8-sig") as handle:
        lines = handle.read().splitlines()
    wanted = version_text.strip().lower()
    collecting = False
    notes: List[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not collecting:
            if not stripped:
                continue
            token = stripped.split(None, 1)[0].lower()
            if token == wanted:
                collecting = True
            continue
        if not stripped or _VERSION_LINE.match(stripped):
            break
        notes.append(stripped)
    return tuple(notes)


def _read_old_manifest(output_path: str) -> Tuple[set, set]:
    """读取上一版清单，返回 (旧 files 路径集合, 旧 removed 集合)。"""
    if not os.path.isfile(output_path):
        return set(), set()
    try:
        with open(output_path, "r", encoding="utf-8-sig") as handle:
            old = json.load(handle)
        if not isinstance(old, dict):
            raise ValueError("顶层不是对象")
        old_files = set(old.get("files", {})) if isinstance(old.get("files"), dict) else set()
        old_removed = set(old.get("removed", []) or []) if isinstance(old.get("removed", []), list) else set()
        return old_files, old_removed
    except (OSError, ValueError) as exc:
        raise updater.ManifestError(
            f"已有清单 {output_path} 无法读取，无法自动计算 removed：{exc}"
        ) from exc


def build_manifest(
    root: str,
    notes: Optional[Iterable[str]] = None,
    published_at: Optional[str] = None,
    output_path: Optional[str] = None,
) -> dict:
    """生成清单 dict 并返回；不写文件（write_manifest 负责）。"""
    root = os.path.abspath(root)
    version_text = version.VERSION
    updater.parse_version(version_text)
    if notes is None:
        note_list = list(read_changelog_notes(root, version_text))
    elif isinstance(notes, str):
        note_list = [line.strip() for line in notes.splitlines() if line.strip()]
    else:
        note_list = [str(line).strip() for line in notes if str(line).strip()]
    if not note_list:
        raise ValueError(
            "找不到更新说明：请在 使用文档第一次使用必看/更新日志.txt 添加当前版本条目，或使用 --notes"
        )
    timestamp = published_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    files = {}
    total_bytes = 0
    for rel in collect_release_files(root):
        updater._validate_rel_path(rel)  # 与客户端同一套路径规则，确保生成的清单能被接受
        abs_path = os.path.join(root, *rel.split("/"))
        size = os.path.getsize(abs_path)
        if size > updater.MAX_FILE_SIZE:
            raise ValueError(f"文件超过单文件上限：{rel}（{size} 字节）")
        files[rel] = {"sha256": sha256_file(abs_path), "size": size}
        total_bytes += size
    if not updater.REQUIRED_RELEASE_FILES.issubset(files):
        raise ValueError("项目根目录不完整，缺少 main.py 或 version.py")

    output = output_path or os.path.join(root, updater.MANIFEST_FILENAME)
    old_files, old_removed = _read_old_manifest(output)
    removed = sorted((old_removed | (old_files - set(files))) - set(files))
    # 已废弃的历史文件若重新加回发行版，从未发行集合中剔除。
    removed = [rel for rel in removed if rel not in files]
    for rel in removed:
        updater._validate_rel_path(rel)

    manifest = {
        "schema": updater.SCHEMA_VERSION,
        "version": version_text,
        "published_at": timestamp,
        "notes": note_list,
        "files": files,
        "removed": removed,
    }
    # 生成前用客户端解析器自检，避免写出自己都读不了的清单。
    raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    parsed = updater.parse_manifest(raw)
    if parsed.version != version_text or len(parsed.files) != len(files):
        raise ValueError("清单自检不一致")
    return manifest


def write_manifest(manifest: dict, output_path: str) -> None:
    """原子写出清单（UTF-8、两空格缩进、结尾换行）。"""
    directory = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(directory, exist_ok=True)
    data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".manifest_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, output_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成 YYS-AUTO-OPT 的 update_manifest.json（按 SHA-256 做文件级增量更新）。"
    )
    parser.add_argument("--notes", default=None,
                        help="覆盖更新说明（默认从更新日志.txt当前版本条目读取）")
    parser.add_argument("--published-at", default=None,
                        help="覆盖发布时间（默认当前 UTC，ISO 8601）")
    parser.add_argument("--output", default=os.path.join(ROOT, updater.MANIFEST_FILENAME),
                        help="清单输出路径（默认项目根目录 update_manifest.json）")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    try:
        manifest = build_manifest(
            ROOT, notes=args.notes, published_at=args.published_at, output_path=args.output
        )
        write_manifest(manifest, args.output)
    except (OSError, ValueError, updater.UpdateError) as exc:
        print(f"生成更新清单失败：{exc}", file=sys.stderr)
        return 1
    if not args.quiet:
        total = sum(item["size"] for item in manifest["files"].values())
        print(f"版本：{manifest['version']}")
        print(f"文件：{len(manifest['files'])} 个，合计 {total / 1048576:.2f} MB")
        print(f"清理旧文件：{len(manifest['removed'])} 个")
        print(f"更新说明：{len(manifest['notes'])} 条")
        print(f"已写出：{args.output}")
        print("下一步：提交并推送到 main 后，已安装的旧版本即可检查到本次更新。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
