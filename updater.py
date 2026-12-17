"""程序更新核心：更新清单、版本比较、差异计划、下载校验与事务式替换。

这里只使用标准库，不依赖 Tk，可以安全地在后台线程里调用。

发布方式：
- 仓库默认分支根目录放 ``update_manifest.json``（由 tools/build_update_manifest.py 生成）。
- 清单列出该版本的全部发行文件及 SHA-256；客户端只下载与本地哈希不同的文件。
- 更新先下载到同盘临时目录并逐个校验 SHA-256，全部成功后才替换；
  替换中任何一步失败都会把旧文件放回原处。

运行时产物（config.json / usage_records.json / logs / __pycache__）不在清单里，
更新器也会拒绝清单中指向这些路径的条目。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

import version


SCHEMA_VERSION = 1
MANIFEST_FILENAME = "update_manifest.json"
UPDATE_URL_ENV = "YYS_AUTO_OPT_UPDATE_URL"
SKIP_AUTO_CHECK_ENV = "YYS_AUTO_OPT_SKIP_AUTO_UPDATE"

MANIFEST_MAX_BYTES = 4 * 1024 * 1024
DOWNLOAD_CHUNK_SIZE = 64 * 1024
MAX_MANIFEST_FILES = 20000
MAX_FILE_SIZE = 256 * 1024 * 1024

# 根目录下这些名字是运行时数据或版本库内部目录，任何情况下都不允许更新或删除。
PROTECTED_TOP_NAMES = frozenset({
    ".git", ".vscode", ".idea",
    "config.json", "usage_records.json",
    "logs", "__pycache__", ".pytest_cache", ".mypy_cache",
})
PROTECTED_ANY_DIRS = frozenset({"__pycache__", ".git"})
PROTECTED_SUFFIXES = (".pyc", ".pyo", ".log", ".tmp", ".part")

REQUIRED_RELEASE_FILES = frozenset({"main.py", "version.py"})

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


class UpdateError(Exception):
    """更新相关错误的基类，消息面向最终用户。"""


class ManifestError(UpdateError):
    """更新清单无法解析或内容不合法。"""


class DownloadError(UpdateError):
    """下载或校验更新文件失败。"""


class InstallError(UpdateError):
    """替换本地文件失败（通常已自动回滚）。"""


# ---------------------------------------------------------------------------
# 版本比较
# ---------------------------------------------------------------------------

def parse_version(text: str) -> Tuple[int, int, int, Optional[str]]:
    """解析 ``v1.2.3-beta`` 形式的版本号，返回 (major, minor, patch, prerelease)。"""
    if not isinstance(text, str):
        raise ValueError("版本号必须是字符串")
    match = _VERSION_RE.fullmatch(text.strip())
    if not match:
        raise ValueError(f"无法识别的版本号：{text!r}")
    major, minor, patch, pre = match.groups()
    if pre is not None and (pre.startswith(".") or pre.endswith(".") or ".." in pre):
        raise ValueError(f"无法识别的版本号：{text!r}")
    return int(major), int(minor), int(patch), pre


def _prerelease_key(pre: str) -> Tuple[Tuple[int, object], ...]:
    """按 SemVer 规则生成预发布标识的比较键（数字标识小于字母标识）。"""
    key = []
    for part in pre.split("."):
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return tuple(key)


def compare_versions(left: str, right: str) -> int:
    """比较两个版本：left 更新返回 1，相同返回 0，更旧返回 -1。"""
    l_major, l_minor, l_patch, l_pre = parse_version(left)
    r_major, r_minor, r_patch, r_pre = parse_version(right)
    l_core = (l_major, l_minor, l_patch)
    r_core = (r_major, r_minor, r_patch)
    if l_core != r_core:
        return 1 if l_core > r_core else -1
    if l_pre == r_pre:
        return 0
    # 同一核心版本下，正式版高于任何预发布版。
    if l_pre is None:
        return 1
    if r_pre is None:
        return -1
    l_key = _prerelease_key(l_pre)
    r_key = _prerelease_key(r_pre)
    if l_key == r_key:
        return 0
    return 1 if l_key > r_key else -1


def is_newer(candidate: str, current: str) -> bool:
    """candidate 是否比 current 新。"""
    return compare_versions(candidate, current) > 0


def get_manifest_url() -> str:
    """更新清单地址：默认走 version.py，开发/测试可用环境变量覆盖。"""
    override = os.environ.get(UPDATE_URL_ENV, "").strip()
    return override or version.UPDATE_MANIFEST_URL


# ---------------------------------------------------------------------------
# 清单解析与校验
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FileEntry:
    sha256: str
    size: int


@dataclass(frozen=True)
class Manifest:
    version: str
    published_at: str
    notes: Tuple[str, ...]
    files: Dict[str, FileEntry]
    removed: Tuple[str, ...] = ()
    base_url: str = ""
    raw: bytes = field(default=b"", repr=False, compare=False)


def _validate_rel_path(path: str, *, allow_manifest: bool = False) -> str:
    """校验清单里的相对路径，拒绝绝对路径、穿越、保留目录和运行时文件。"""
    if not isinstance(path, str) or not path:
        raise ManifestError("更新清单包含空路径")
    if "\\" in path or "\x00" in path or ":" in path:
        raise ManifestError(f"更新清单包含非法路径：{path!r}")
    if path.startswith("/") or path.startswith("~"):
        raise ManifestError(f"更新清单包含绝对路径：{path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ManifestError(f"更新清单包含非法路径：{path!r}")
    # Windows 会忽略结尾的点/空格，可能被用来绕过扩展名检查。
    if any(part != part.rstrip(" .") for part in parts):
        raise ManifestError(f"更新清单包含非法路径：{path!r}")
    lower_parts = tuple(part.lower() for part in parts)
    top = lower_parts[0]
    if top in PROTECTED_TOP_NAMES or top.startswith(".update"):
        raise ManifestError(f"更新清单试图修改受保护的运行时路径：{path}")
    if any(part in PROTECTED_ANY_DIRS for part in lower_parts[:-1]):
        raise ManifestError(f"更新清单试图修改缓存目录：{path}")
    if lower_parts[-1].endswith(PROTECTED_SUFFIXES):
        raise ManifestError(f"更新清单包含受保护的文件类型：{path}")
    if path == MANIFEST_FILENAME and not allow_manifest:
        raise ManifestError("更新清单不能把自己列为普通更新文件")
    return path


def _parse_notes(value) -> Tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = value.splitlines()
    elif isinstance(value, list):
        items = []
        for item in value:
            if not isinstance(item, str):
                raise ManifestError("更新说明必须是字符串列表")
            items.extend(item.splitlines())
    else:
        raise ManifestError("更新说明格式错误")
    notes = tuple(line.strip() for line in items if line and line.strip())
    # 防止异常清单把弹窗撑得无法使用。
    return notes[:40]


def parse_manifest(raw: bytes) -> Manifest:
    """把 update_manifest.json 的原始字节解析成受校验的 Manifest。"""
    if not isinstance(raw, (bytes, bytearray)):
        raise ManifestError("更新清单数据类型错误")
    if len(raw) > MANIFEST_MAX_BYTES:
        raise ManifestError("更新清单文件过大")
    try:
        data = json.loads(bytes(raw).decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ManifestError(f"更新清单不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError("更新清单顶层必须是 JSON 对象")
    schema = data.get("schema")
    if schema != SCHEMA_VERSION:
        raise ManifestError(f"不支持的更新清单版本：{schema!r}")
    remote_version = data.get("version")
    if not isinstance(remote_version, str) or not remote_version.strip():
        raise ManifestError("更新清单缺少版本号")
    remote_version = remote_version.strip()
    try:
        parse_version(remote_version)
    except ValueError as exc:
        raise ManifestError(str(exc)) from exc

    published_at = data.get("published_at", "")
    if not isinstance(published_at, str):
        raise ManifestError("published_at 必须是字符串")
    notes = _parse_notes(data.get("notes"))

    base_url = data.get("base_url", "")
    if not isinstance(base_url, str):
        raise ManifestError("base_url 必须是字符串")
    if base_url:
        _validate_http_url(base_url, "base_url")
        if not base_url.endswith("/"):
            base_url += "/"

    raw_files = data.get("files")
    if not isinstance(raw_files, dict) or not raw_files:
        raise ManifestError("更新清单没有列出任何文件")
    if len(raw_files) > MAX_MANIFEST_FILES:
        raise ManifestError("更新清单列出的文件过多")
    files: Dict[str, FileEntry] = {}
    for rel, meta in raw_files.items():
        _validate_rel_path(rel)
        if not isinstance(meta, dict):
            raise ManifestError(f"文件条目格式错误：{rel}")
        digest = meta.get("sha256")
        size = meta.get("size")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest.lower()):
            raise ManifestError(f"文件 SHA-256 格式错误：{rel}")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0 or size > MAX_FILE_SIZE:
            raise ManifestError(f"文件大小不合法：{rel}")
        files[rel] = FileEntry(sha256=digest.lower(), size=size)
    missing_required = REQUIRED_RELEASE_FILES - set(files)
    if missing_required:
        raise ManifestError(
            "更新清单缺少必要文件：" + ", ".join(sorted(missing_required))
        )

    raw_removed = data.get("removed", [])
    if not isinstance(raw_removed, list):
        raise ManifestError("removed 必须是路径列表")
    removed: List[str] = []
    for rel in raw_removed:
        _validate_rel_path(rel)
        if rel not in removed:
            removed.append(rel)

    return Manifest(
        version=remote_version,
        published_at=published_at,
        notes=notes,
        files=files,
        removed=tuple(sorted(removed)),
        base_url=base_url,
        raw=bytes(raw),
    )


# ---------------------------------------------------------------------------
# 网络读取与下载
# ---------------------------------------------------------------------------

def _validate_http_url(url: str, label: str = "URL") -> None:
    if not isinstance(url, str) or not url:
        raise UpdateError(f"{label} 不能为空")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise UpdateError(f"{label} 必须是 http/https 地址：{url!r}")


def _request(url: str, accept: str = "*/*") -> Request:
    return Request(
        url,
        headers={
            "User-Agent": f"{version.APP_NAME}/{version.VERSION}",
            "Accept": accept,
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )


def _open_url(url: str, timeout: float, accept: str = "*/*"):
    _validate_http_url(url)
    try:
        return urlopen(_request(url, accept), timeout=timeout)
    except HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        raise UpdateError(f"服务器返回 HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise UpdateError(f"无法连接更新服务器：{reason}") from exc


def _cache_bust(url: str) -> str:
    sep = "&" if urlsplit(url).query else "?"
    return f"{url}{sep}_ts={int(time.time() * 1000)}"


def fetch_manifest(url: Optional[str] = None, timeout: float = 15.0) -> Manifest:
    """读取并校验远端更新清单。网络或格式错误抛 UpdateError 子类。"""
    target = url or get_manifest_url()
    _validate_http_url(target, "更新清单地址")
    try:
        with _open_url(_cache_bust(target), timeout, "application/json, */*") as resp:
            data = resp.read(MANIFEST_MAX_BYTES + 1)
    except UpdateError:
        raise
    except (TimeoutError, OSError, ValueError) as exc:
        raise UpdateError(f"读取更新清单失败：{exc}") from exc
    if len(data) > MANIFEST_MAX_BYTES:
        raise ManifestError("更新清单文件过大")
    return parse_manifest(data)


def file_url(manifest: Manifest, manifest_url: str, rel_path: str) -> str:
    """得到清单中某个文件的下载地址（默认相对清单所在目录）。"""
    encoded = quote(rel_path, safe="/")
    if manifest.base_url:
        from urllib.parse import urljoin
        return urljoin(manifest.base_url, encoded)
    from urllib.parse import urljoin
    return urljoin(manifest_url, encoded)


def sha256_file(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(DOWNLOAD_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


@dataclass(frozen=True)
class DownloadProgress:
    """给界面用的下载进度快照（所有字段在事件发生时已确定）。"""
    file_index: int
    file_count: int
    path: str
    file_done: int
    file_size: int
    overall_done: int
    overall_total: int


def _download_one(url: str, dest: str, rel_path: str, entry: FileEntry,
                  timeout: float, on_chunk: Optional[Callable[[int, int], None]]) -> None:
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    hasher = hashlib.sha256()
    done = 0
    try:
        with _open_url(url, timeout) as resp, open(part, "wb") as out:
            while True:
                try:
                    chunk = resp.read(DOWNLOAD_CHUNK_SIZE)
                except (TimeoutError, OSError, ValueError) as exc:
                    raise DownloadError(f"下载 {rel_path} 中断：{exc}") from exc
                if not chunk:
                    break
                done += len(chunk)
                if done > entry.size:
                    raise DownloadError(f"{rel_path} 超过清单声明的大小")
                hasher.update(chunk)
                out.write(chunk)
                if on_chunk is not None:
                    on_chunk(len(chunk), entry.size)
        if done != entry.size:
            raise DownloadError(
                f"{rel_path} 大小不符（期望 {entry.size} 字节，实际 {done} 字节）"
            )
        if hasher.hexdigest() != entry.sha256:
            raise DownloadError(f"{rel_path} SHA-256 校验失败")
        os.replace(part, dest)
    except UpdateError as exc:
        raise DownloadError(f"下载 {rel_path} 失败：{exc}") from exc
    except OSError as exc:
        raise DownloadError(f"保存 {rel_path} 失败：{exc}") from exc
    finally:
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass


def download_updates(
    plan: "UpdatePlan",
    manifest: Manifest,
    manifest_url: str,
    staging_dir: str,
    progress: Optional[Callable[[DownloadProgress], None]] = None,
    timeout: float = 30.0,
) -> str:
    """只下载计划里发生变化的文件到 staging_dir，逐个校验大小与 SHA-256。"""
    os.makedirs(staging_dir, exist_ok=True)
    overall_total = plan.total_bytes
    overall_done = 0
    file_count = len(plan.changes)
    try:
        for index, change in enumerate(plan.changes, 1):
            entry = manifest.files.get(change.path)
            if entry is None or entry.sha256 != change.sha256:
                raise DownloadError(f"更新计划与清单不一致：{change.path}")
            url = file_url(manifest, manifest_url, change.path)
            dest = os.path.join(staging_dir, *change.path.split("/"))
            file_done = [0]
            if progress is not None:
                progress(DownloadProgress(index, file_count, change.path,
                                          0, change.size, overall_done, overall_total))

            def on_chunk(n: int, _size: int, _i=index, _path=change.path) -> None:
                nonlocal overall_done
                overall_done += n
                file_done[0] += n
                if progress is not None:
                    progress(DownloadProgress(_i, file_count, _path,
                                              file_done[0], entry.size,
                                              overall_done, overall_total))

            _download_one(url, dest, change.path, entry, timeout, on_chunk)
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    return staging_dir


# ---------------------------------------------------------------------------
# 差异计划
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FileChange:
    path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class UpdatePlan:
    version: str
    changes: Tuple[FileChange, ...]
    deletions: Tuple[str, ...]
    total_bytes: int
    current_version: str = ""

    @property
    def changed_count(self) -> int:
        return len(self.changes)

    @property
    def deleted_count(self) -> int:
        return len(self.deletions)


def load_local_manifest(root: str) -> Optional[Manifest]:
    """读取本地已有清单（用于发现新版本不再包含的旧文件）；损坏则返回 None。"""
    path = os.path.join(root, MANIFEST_FILENAME)
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > MANIFEST_MAX_BYTES:
            return None
        with open(path, "rb") as handle:
            return parse_manifest(handle.read())
    except (OSError, UpdateError):
        return None


def plan_update(manifest: Manifest, root: str,
                current_version: Optional[str] = None) -> UpdatePlan:
    """对比本地文件与远端清单，只挑出哈希不同的文件；不修改任何文件。"""
    root_abs = os.path.abspath(root)
    if not os.path.isdir(root_abs):
        raise UpdateError(f"程序目录不存在：{root}")
    changes: List[FileChange] = []
    for rel in sorted(manifest.files):
        _validate_rel_path(rel)
        entry = manifest.files[rel]
        target = os.path.join(root_abs, *rel.split("/"))
        if os.path.isdir(target):
            raise UpdateError(f"本地路径是文件夹，无法更新为文件：{rel}")
        needs_update = True
        if os.path.isfile(target):
            try:
                if os.path.getsize(target) == entry.size:
                    needs_update = sha256_file(target) != entry.sha256
                else:
                    needs_update = True
            except OSError as exc:
                raise UpdateError(f"读取本地文件失败：{rel}：{exc}") from exc
        if needs_update:
            changes.append(FileChange(rel, entry.sha256, entry.size))

    old = load_local_manifest(root_abs)
    old_files = set(old.files) if old is not None else set()
    candidates = (set(manifest.removed) | old_files) - set(manifest.files)
    deletions: List[str] = []
    for rel in sorted(candidates):
        try:
            _validate_rel_path(rel)
        except ManifestError:
            continue
        target = os.path.join(root_abs, *rel.split("/"))
        if os.path.isfile(target):
            deletions.append(rel)

    return UpdatePlan(
        version=manifest.version,
        changes=tuple(changes),
        deletions=tuple(deletions),
        total_bytes=sum(item.size for item in changes),
        current_version=current_version or version.VERSION,
    )


@dataclass(frozen=True)
class UpdateCheck:
    status: str  # available / up_to_date / error
    current_version: str
    latest_version: str = ""
    manifest: Optional[Manifest] = None
    plan: Optional[UpdatePlan] = None
    message: str = ""


def check_for_update(
    manifest_url: Optional[str] = None,
    current_version: Optional[str] = None,
    root: Optional[str] = None,
    timeout: float = 15.0,
) -> UpdateCheck:
    """检查更新（同步函数，界面应放到后台线程调用）。不抛网络/格式异常。"""
    current = current_version or version.VERSION
    try:
        parse_version(current)
    except ValueError as exc:
        return UpdateCheck("error", current, message=str(exc))
    try:
        manifest = fetch_manifest(manifest_url, timeout=timeout)
    except UpdateError as exc:
        return UpdateCheck("error", current, message=str(exc))
    try:
        order = compare_versions(manifest.version, current)
    except ValueError as exc:
        return UpdateCheck("error", current, message=str(exc))
    if order <= 0:
        if order == 0:
            message = f"已是最新版本（{current}）"
        else:
            message = f"当前版本 {current} 高于线上版本 {manifest.version}"
        return UpdateCheck("up_to_date", current, manifest.version, manifest, None, message)
    try:
        plan = plan_update(manifest, root or version_root(), current)
    except UpdateError as exc:
        return UpdateCheck("error", current, manifest.version, manifest, None, str(exc))
    return UpdateCheck("available", current, manifest.version, manifest, plan)


def version_root() -> str:
    """程序根目录（version.py 所在目录）。"""
    return os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------------------
# 事务式应用更新
# ---------------------------------------------------------------------------

def _prune_empty_parents(path: str, root_abs: str) -> None:
    parent = os.path.dirname(path)
    while parent and os.path.abspath(parent) != root_abs:
        try:
            os.rmdir(parent)
        except OSError:
            break
        parent = os.path.dirname(parent)


def apply_update(
    plan: UpdatePlan,
    staging_dir: str,
    root: str,
    manifest_raw: Optional[bytes] = None,
    progress: Optional[Callable[[int, int, str], None]] = None,
) -> List[str]:
    """把已下载并校验的差异文件应用到 root。

    - 被替换或被删除的旧文件先复制到同盘备份目录。
    - 任一步失败：按相反顺序放回旧文件，返回 InstallError。
    - 全部成功：写入最新的 update_manifest.json（若提供），清理暂存与备份。
    返回实际替换/新增的相对路径列表（不含清单本身）。
    """
    root_abs = os.path.abspath(root)
    staging_abs = os.path.abspath(staging_dir)
    try:
        inside = os.path.commonpath([root_abs, staging_abs]) == root_abs
    except ValueError:
        inside = False
    if not inside or staging_abs == root_abs:
        raise InstallError("更新暂存目录必须位于程序目录内")
    if not os.path.isdir(staging_abs):
        raise InstallError("更新暂存目录不存在，请重新下载")

    backup_dir = tempfile.mkdtemp(prefix=".update_backup_", dir=root_abs)
    applied: List[Tuple[str, str, Optional[str]]] = []
    changed_paths: List[str] = []
    deleted_targets: List[str] = []
    manifest_tmp: Optional[str] = None

    def target_for(rel: str) -> str:
        return os.path.join(root_abs, *rel.split("/"))

    def make_backup(rel: str, target: str) -> str:
        backup = os.path.join(backup_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(backup), exist_ok=True)
        shutil.copy2(target, backup)
        return backup

    try:
        total_changes = len(plan.changes)
        for index, change in enumerate(plan.changes, 1):
            rel = change.path
            _validate_rel_path(rel)
            src = os.path.join(staging_abs, *rel.split("/"))
            target = target_for(rel)
            if not os.path.isfile(src):
                raise InstallError(f"暂存文件缺失：{rel}")
            if os.path.isdir(target):
                raise InstallError(f"目标路径是文件夹，无法更新：{rel}")
            try:
                if os.path.getsize(src) != change.size or sha256_file(src) != change.sha256:
                    raise InstallError(f"暂存文件校验失败：{rel}")
            except OSError as exc:
                raise InstallError(f"读取暂存文件失败：{rel}：{exc}") from exc
            existed = os.path.isfile(target)
            backup = make_backup(rel, target) if existed else None
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.replace(src, target)
            applied.append(("replace", target, backup))
            changed_paths.append(rel)
            if progress is not None:
                progress(index, total_changes, rel)

        for rel in plan.deletions:
            _validate_rel_path(rel)
            target = target_for(rel)
            if not os.path.exists(target):
                continue
            if not os.path.isfile(target):
                raise InstallError(f"要删除的路径不是文件：{rel}")
            backup = make_backup(rel, target)
            os.remove(target)
            applied.append(("delete", target, backup))
            deleted_targets.append(target)

        if manifest_raw is not None:
            target = os.path.join(root_abs, MANIFEST_FILENAME)
            if os.path.isdir(target):
                raise InstallError("本地更新清单路径被文件夹占用")
            backup = make_backup(MANIFEST_FILENAME, target) if os.path.isfile(target) else None
            fd, manifest_tmp = tempfile.mkstemp(prefix=".manifest_", suffix=".tmp", dir=root_abs)
            with os.fdopen(fd, "wb") as handle:
                handle.write(manifest_raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(manifest_tmp, target)
            manifest_tmp = None
            applied.append(("replace", target, backup))
    except BaseException as exc:
        rollback_errors: List[str] = []
        for action, target, backup in reversed(applied):
            try:
                if backup is not None:
                    os.replace(backup, target)
                elif action == "replace" and os.path.exists(target):
                    os.remove(target)
            except OSError as rollback_exc:
                rollback_errors.append(
                    f"{os.path.relpath(target, root_abs)}: {rollback_exc}"
                )
        if manifest_tmp:
            try:
                os.remove(manifest_tmp)
            except OSError:
                pass
        shutil.rmtree(backup_dir, ignore_errors=True)
        shutil.rmtree(staging_abs, ignore_errors=True)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        detail = str(exc) or type(exc).__name__
        if rollback_errors:
            raise InstallError(
                f"{detail}；回滚失败的文件：{'；'.join(rollback_errors)}"
            ) from exc
        raise InstallError(f"{detail}（已恢复更新前的文件）") from exc

    # 成功：清理备份、暂存以及被删除文件留下的空目录。
    shutil.rmtree(backup_dir, ignore_errors=True)
    shutil.rmtree(staging_abs, ignore_errors=True)
    for target in deleted_targets:
        _prune_empty_parents(target, root_abs)
    return changed_paths
