"""FTP / FTPS 传输与远程目录管理模块。

核心能力：
1. 支持普通 FTP 与显式 TLS (FTPS)，支持被动模式与主动模式；
2. 支持指定远程上传目录，上传前自动递归创建不存在的目录；
3. 支持单文件上传/下载，以及整个本地/远程文件夹的递归批量传输；
4. 支持远程目录列表查询（优先 MLSD，兼容不支持 MLSD 的旧服务端）；
5. 支持传输进度回调、日志回调与中途安全取消。
"""

from __future__ import annotations

import ftplib
import posixpath
import re
import socket
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple, TypeVar

T = TypeVar("T")


LogCallback = Callable[[str], None]
ProgressCallback = Callable[[int, int, str], None]


class TransferCancelledError(Exception):
    """用户主动取消传输时抛出的异常。"""


class FtpOperationError(Exception):
    """FTP 操作异常，保留原始英文错误并附带中文说明。"""


@dataclass
class RemoteEntry:
    """远程目录条目信息。"""

    name: str
    full_path: str
    is_dir: bool
    size: int = 0


@dataclass
class FtpConnectionParams:
    """FTP 连接参数。"""

    host: str
    port: int = 21
    username: str = ""
    password: str = ""
    use_ftps: bool = False
    passive_mode: bool = True
    timeout: int = 20
    debug: bool = False
    debug_cb: Optional[LogCallback] = None


def normalize_remote_dir(remote_dir: str) -> str:
    """将用户输入的远程目录规范化为 POSIX 风格路径。"""
    cleaned = (remote_dir or "").strip().replace("\\", "/")
    if not cleaned:
        return "/"
    normalized = posixpath.normpath(cleaned)
    if normalized == ".":
        return "/"
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    return normalized


def build_remote_file_path(remote_dir: str, filename: str) -> str:
    """将远程目标目录与文件名安全拼接为完整远程路径。"""
    base_dir = normalize_remote_dir(remote_dir)
    clean_name = (filename or "").strip().replace("\\", "/").lstrip("/")
    if not clean_name:
        raise ValueError("远程文件名不能为空。")
    return posixpath.join(base_dir, clean_name)


def _format_ftp_error(action: str, exc: Exception) -> str:
    """保留原始英文报错并补充简体中文说明。"""
    raw = str(exc).strip() or exc.__class__.__name__
    lowered = raw.lower()
    if "530" in raw or "login" in lowered or "authentication" in lowered:
        hint = "账号或密码错误，或该账号无权登录 FTP 服务。"
    elif "550" in raw:
        hint = "目标路径不存在，或当前账号没有访问/写入该目录的权限。"
    elif "getaddrinfo" in lowered or "name or service not known" in lowered:
        hint = "无法解析主机地址，请检查主机名/IP 是否正确（无需手动加 http://）。"
    elif "timed out" in lowered or "timeout" in lowered:
        hint = "连接或读取数据超时，请检查主机、端口、防火墙，或尝试切换“被动模式 (PASV)”。"
    elif "refused" in lowered:
        hint = "连接被拒绝，请确认 FTP 服务已启动且端口号正确。"
    elif "codec can't decode" in lowered or "unicode" in lowered:
        hint = "远程文件名字符编码与 UTF-8 不兼容，请检查服务端编码设置（如 GBK/GB18030）。"
    else:
        hint = "请检查网络连接、FTP 服务状态及目标路径权限。"
    return f"{action}失败：{hint}（原始错误: {raw}）"


def parse_host_and_port(
    raw_host: str, default_port: int, use_ftps: bool
) -> Tuple[str, int, bool]:
    """清洗用户输入的主机地址，兼容 ftp://、ftps:// 前缀与 host:port 格式。"""
    text = (raw_host or "").strip()
    detected_ftps = use_ftps
    if text.lower().startswith("ftps://"):
        detected_ftps = True
        text = text[7:]
    elif text.lower().startswith("ftp://"):
        text = text[6:]

    # 去除误带的尾部路径
    text = text.split("/", 1)[0].strip()
    port = int(default_port)

    # 兼容 host:port（排除 IPv6 方括号之外的冒号）
    if ":" in text and not text.startswith("["):
        host_part, port_part = text.rsplit(":", 1)
        if port_part.isdigit():
            text = host_part.strip()
            if port == 21:
                port = int(port_part)

    return text, port, detected_ftps


class _ReusableFTP_TLS(ftplib.FTP_TLS):
    """支持 TLS Session 复用的 FTP_TLS，兼容 FileZilla Server / vsftpd 等服务端。"""

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = getattr(self.sock, "session", None)
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host,
                session=session,
            )
        return conn, size


class FtpTransferClient:
    """面向桌面端的 FTP/FTPS 传输客户端。"""

    CHUNK_SIZE = 64 * 1024
    FALLBACK_ENCODINGS = ("gb18030", "big5", "latin-1")

    def __init__(self, params: FtpConnectionParams) -> None:
        self.params = params

    def _emit_debug(self, message: str) -> None:
        """在开启调试模式时推送脱敏后的协议调试日志。"""
        if self.params.debug and self.params.debug_cb:
            self.params.debug_cb(f"[DEBUG] {message}")

    def _attach_debug_hooks(self, ftp: ftplib.FTP) -> None:
        """拦截 FTP 控制连接命令与响应并脱敏输出，不依赖控制台 stdout。"""
        if not self.params.debug or not self.params.debug_cb:
            return

        orig_putcmd = ftp.putcmd
        orig_getresp = ftp.getresp

        def logged_putcmd(line: str) -> None:
            masked = "PASS ******" if line.upper().startswith("PASS ") else line
            self._emit_debug(f">>> {masked}")
            return orig_putcmd(line)

        def logged_getresp() -> str:
            resp = orig_getresp()
            self._emit_debug(f"<<< {resp}")
            return resp

        ftp.putcmd = logged_putcmd  # type: ignore[method-assign]
        ftp.getresp = logged_getresp  # type: ignore[method-assign]

    def _connect(self, encoding: Optional[str] = None) -> ftplib.FTP:
        """建立并完成登录的 FTP/FTPS 会话，支持编码探测与指定编码回退。"""
        host, port, use_ftps = parse_host_and_port(
            self.params.host, self.params.port, self.params.use_ftps
        )
        if not host:
            raise FtpOperationError("主机地址不能为空。")

        ftp: ftplib.FTP = (
            _ReusableFTP_TLS(timeout=self.params.timeout)
            if use_ftps
            else ftplib.FTP(timeout=self.params.timeout)
        )
        ftp.encoding = encoding or "utf-8"
        self._attach_debug_hooks(ftp)
        self._emit_debug(
            f"准备连接 host={host}, port={port}, ftps={use_ftps}, pasv={self.params.passive_mode}, encoding={ftp.encoding}"
        )

        try:
            welcome = ftp.connect(host=host, port=port)
            self._emit_debug(f"TCP 连接成功，欢迎信息：{welcome}")
            user = self.params.username.strip() or "anonymous"
            ftp.login(user=user, passwd=self.params.password)
            if isinstance(ftp, ftplib.FTP_TLS):
                ftp.prot_p()
            ftp.set_pasv(self.params.passive_mode)
            if encoding is None:
                try:
                    ftp.sendcmd("OPTS UTF8 ON")
                except ftplib.all_errors:
                    # 服务端不支持 UTF-8 时优先切换为中文常用编码 gb18030
                    ftp.encoding = "gb18030"
                    self._emit_debug("服务端不支持 OPTS UTF8 ON，已切换编码为 gb18030")
            return ftp
        except (UnicodeDecodeError, UnicodeEncodeError) as exc:
            self._emit_debug(f"连接/登录阶段遇到编码异常：{exc}")
            try:
                ftp.close()
            except Exception:
                pass
            raise
        except Exception as exc:
            self._emit_debug(f"连接/登录异常：{exc.__class__.__name__}: {exc}")
            try:
                ftp.close()
            except Exception:
                pass
            raise FtpOperationError(_format_ftp_error("连接或登录 FTP", exc)) from exc

    def _run_with_encoding_fallback(
        self,
        action: str,
        operation: Callable[[ftplib.FTP], T],
    ) -> T:
        """执行 FTP 会话操作，遇到编码解码异常时自动降级为 GB18030/Big5/Latin-1 重试。"""
        tried: List[str] = []
        last_exc: Optional[Exception] = None

        candidates: List[Optional[str]] = [None, *self.FALLBACK_ENCODINGS]
        for enc in candidates:
            if enc is not None and enc in tried:
                continue
            ftp = self._connect(encoding=enc)
            actual_enc = getattr(ftp, "encoding", "utf-8")
            if actual_enc not in tried:
                tried.append(actual_enc)
            try:
                return operation(ftp)
            except (UnicodeDecodeError, UnicodeEncodeError) as exc:
                last_exc = exc
            finally:
                self._safe_quit(ftp)

        assert last_exc is not None
        raise FtpOperationError(_format_ftp_error(action, last_exc)) from last_exc

    def test_connection(self) -> str:
        """测试连接并返回当前远程工作目录。"""
        try:
            return self._run_with_encoding_fallback("获取远程目录", lambda ftp: ftp.pwd())
        except FtpOperationError:
            raise
        except Exception as exc:
            raise FtpOperationError(_format_ftp_error("获取远程目录", exc)) from exc

    def ensure_remote_dir(self, ftp: ftplib.FTP, remote_dir: str) -> str:
        """确保远程目录存在；不存在时逐级递归创建。"""
        target = normalize_remote_dir(remote_dir)
        if target == "/":
            return "/"

        original_pwd = ftp.pwd()
        try:
            ftp.cwd("/")
            for part in [p for p in target.split("/") if p]:
                try:
                    ftp.cwd(part)
                except ftplib.error_perm:
                    try:
                        ftp.mkd(part)
                        ftp.cwd(part)
                    except ftplib.error_perm as exc:
                        # 并发或部分服务端返回已存在时再次尝试 cwd
                        try:
                            ftp.cwd(part)
                        except ftplib.error_perm:
                            raise FtpOperationError(
                                _format_ftp_error(f"创建远程目录 '{target}'", exc)
                            ) from exc
            return target
        finally:
            try:
                ftp.cwd(original_pwd)
            except ftplib.all_errors:
                pass

    def create_remote_dir(self, remote_dir: str) -> str:
        """对外暴露的独立创建远程目录方法。"""
        return self._run_with_encoding_fallback(
            f"创建远程目录 '{remote_dir}'",
            lambda ftp: self.ensure_remote_dir(ftp, remote_dir),
        )

    def list_remote_dir(self, remote_dir: str = "/") -> List[RemoteEntry]:
        """列出指定远程目录下的子目录与文件（自动兼容编码、PWD 回退与 PASV/PORT 回退）。"""
        target = normalize_remote_dir(remote_dir)

        def _read_dir(ftp: ftplib.FTP) -> List[RemoteEntry]:
            try:
                return self._list_dir_with_session(ftp, target)
            except (UnicodeDecodeError, UnicodeEncodeError):
                raise
            except ftplib.error_perm:
                # 账号对 '/' 无权限时，自动回退读取登录后的当前工作目录（类似 FileZilla 默认行为）
                if target == "/":
                    pwd_dir = normalize_remote_dir(ftp.pwd())
                    if pwd_dir != "/":
                        return self._list_dir_with_session(ftp, pwd_dir)
                raise
            except (TimeoutError, socket.timeout, OSError):
                # 数据通道超时或被防火墙拦截时，切换一次主动/被动模式重试
                ftp.set_pasv(not self.params.passive_mode)
                return self._list_dir_with_session(ftp, target)

        try:
            return self._run_with_encoding_fallback(f"读取远程目录 '{target}'", _read_dir)
        except FtpOperationError:
            raise
        except Exception as exc:
            raise FtpOperationError(_format_ftp_error(f"读取远程目录 '{target}'", exc)) from exc

    def _list_dir_with_session(self, ftp: ftplib.FTP, target: str) -> List[RemoteEntry]:
        """使用已有会话列出目录内容，按 MLSD -> LIST -> NLST 三级兼容。"""
        entries: List[RemoteEntry] = []
        try:
            for name, facts in ftp.mlsd(target):
                if name in (".", ".."):
                    continue
                entry_type = str(facts.get("type", "")).lower()
                if entry_type in ("cdir", "pdir"):
                    continue
                is_dir = entry_type == "dir"
                size = int(facts.get("size", 0) or 0) if not is_dir else 0
                entries.append(
                    RemoteEntry(
                        name=name,
                        full_path=posixpath.join(target, name),
                        is_dir=is_dir,
                        size=size,
                    )
                )
            entries.sort(key=lambda item: (not item.is_dir, item.name.lower()))
            return entries
        except (UnicodeDecodeError, UnicodeEncodeError):
            raise
        except ftplib.error_perm as exc:
            # 550 权限/目录不存在直接向上抛出；500/502/504 等不支持 MLSD 再回退 LIST/NLST
            if str(exc).strip().startswith("550"):
                raise
        except (ftplib.error_reply, AttributeError, ValueError):
            pass

        # 二级回退：通用 LIST 命令（支持 Unix 与 Windows IIS 目录格式）
        try:
            ftp.cwd(target)
            lines: List[str] = []
            ftp.retrlines("LIST", lines.append)
            parsed = self._parse_list_lines(target, lines)
            if parsed is not None:
                parsed.sort(key=lambda item: (not item.is_dir, item.name.lower()))
                return parsed
        except ftplib.error_perm as exc:
            if self._is_empty_dir_perm_error(exc):
                return []
        except (ftplib.error_reply, AttributeError):
            pass

        # 三级回退：NLST + CWD 探测
        try:
            ftp.cwd(target)
            names = ftp.nlst()
            for raw_name in names:
                name = posixpath.basename(raw_name.rstrip("/"))
                if not name or name in (".", ".."):
                    continue
                full_path = posixpath.join(target, name)
                is_dir = self._probe_is_dir(ftp, full_path)
                entries.append(RemoteEntry(name=name, full_path=full_path, is_dir=is_dir))
            ftp.cwd(target)
        except ftplib.error_perm as exc:
            if self._is_empty_dir_perm_error(exc):
                return []
            raise

        entries.sort(key=lambda item: (not item.is_dir, item.name.lower()))
        return entries

    @staticmethod
    def _is_empty_dir_perm_error(exc: Exception) -> bool:
        """部分服务端在空目录执行 LIST/NLST 时返回 550/450，应视为正常空目录。"""
        msg = str(exc).lower()
        return any(key in msg for key in ("no files", "empty", "no such file", "450"))

    @staticmethod
    def _parse_list_lines(target: str, lines: List[str]) -> Optional[List[RemoteEntry]]:
        """解析 Unix 或 Windows IIS 风格的 FTP LIST 输出行。"""
        unix_re = re.compile(
            r"^([dl\-])[rwxstST\-]{9}[.+@]?\s+\d+\s+\S+\s+\S+\s+(\d+)\s+\S+\s+\S+\s+\S+\s+(.+)$"
        )
        win_re = re.compile(
            r"^\d{2,4}[-/]\d{2}[-/]\d{2,4}\s+\d{2}:\d{2}(?:[AP]M)?\s+(<DIR>|\d+)\s+(.+)$",
            re.IGNORECASE,
        )
        entries: List[RemoteEntry] = []
        for raw_line in lines:
            line = raw_line.strip("\r\n")
            if not line or line.lower().startswith("total "):
                continue
            m_unix = unix_re.match(line)
            if m_unix:
                kind, size_str, name = m_unix.groups()
                if kind == "l" and " -> " in name:
                    name = name.split(" -> ", 1)[0]
                if name in (".", ".."):
                    continue
                is_dir = kind == "d"
                entries.append(
                    RemoteEntry(
                        name=name,
                        full_path=posixpath.join(target, name),
                        is_dir=is_dir,
                        size=0 if is_dir else int(size_str),
                    )
                )
                continue
            m_win = win_re.match(line)
            if m_win:
                tag_or_size, name = m_win.groups()
                if name in (".", ".."):
                    continue
                is_dir = tag_or_size.upper() == "<DIR>"
                entries.append(
                    RemoteEntry(
                        name=name,
                        full_path=posixpath.join(target, name),
                        is_dir=is_dir,
                        size=0 if is_dir else int(tag_or_size),
                    )
                )
                continue
            return None
        return entries

    @staticmethod
    def _probe_is_dir(ftp: ftplib.FTP, path: str) -> bool:
        """通过尝试切换目录判断路径是否为文件夹。"""
        current = ftp.pwd()
        try:
            ftp.cwd(path)
            ftp.cwd(current)
            return True
        except ftplib.error_perm:
            return False

    def upload_file(
        self,
        local_file: str | Path,
        remote_dir: str,
        remote_filename: Optional[str] = None,
        progress_cb: Optional[ProgressCallback] = None,
        log_cb: Optional[LogCallback] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        """上传单个本地文件到指定的远程目录。"""
        src = Path(local_file)
        if not src.is_file():
            raise FtpOperationError(f"本地文件不存在或不是有效文件：{src}")

        target_name = (remote_filename or "").strip() or src.name
        remote_path = build_remote_file_path(remote_dir, target_name)
        remote_parent = posixpath.dirname(remote_path)

        def _run(ftp: ftplib.FTP) -> str:
            self.ensure_remote_dir(ftp, remote_parent)
            self._upload_single_with_session(
                ftp=ftp,
                src=src,
                remote_path=remote_path,
                transferred_before=0,
                total_bytes=src.stat().st_size,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            if log_cb:
                log_cb(f"上传成功：{src} -> {remote_path}")
            return remote_path

        try:
            return self._run_with_encoding_fallback(f"上传文件 '{src.name}'", _run)
        except (TransferCancelledError, FtpOperationError):
            raise
        except Exception as exc:
            raise FtpOperationError(_format_ftp_error(f"上传文件 '{src.name}'", exc)) from exc

    def upload_directory(
        self,
        local_dir: str | Path,
        remote_dir: str,
        include_root_folder: bool = True,
        progress_cb: Optional[ProgressCallback] = None,
        log_cb: Optional[LogCallback] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> int:
        """递归上传整个本地目录到指定远程目录，保留子目录结构。"""
        root = Path(local_dir)
        if not root.is_dir():
            raise FtpOperationError(f"本地目录不存在：{root}")

        base_remote = normalize_remote_dir(remote_dir)
        if include_root_folder:
            base_remote = posixpath.join(base_remote, root.name)

        files = sorted([p for p in root.rglob("*") if p.is_file()])
        dirs = sorted([p for p in root.rglob("*") if p.is_dir()])
        total_bytes = sum(f.stat().st_size for f in files)

        def _run(ftp: ftplib.FTP) -> int:
            uploaded_count = 0
            transferred_bytes = 0
            self.ensure_remote_dir(ftp, base_remote)
            if log_cb:
                log_cb(f"已确认远程目标目录：{base_remote}")

            # 先创建所有空目录/子目录结构
            for d in dirs:
                self._check_cancelled(cancel_event)
                rel = d.relative_to(root).as_posix()
                self.ensure_remote_dir(ftp, posixpath.join(base_remote, rel))

            for file_path in files:
                self._check_cancelled(cancel_event)
                rel = file_path.relative_to(root).as_posix()
                remote_file_path = posixpath.join(base_remote, rel)
                self.ensure_remote_dir(ftp, posixpath.dirname(remote_file_path))
                file_size = file_path.stat().st_size
                self._upload_single_with_session(
                    ftp=ftp,
                    src=file_path,
                    remote_path=remote_file_path,
                    transferred_before=transferred_bytes,
                    total_bytes=total_bytes,
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                )
                transferred_bytes += file_size
                uploaded_count += 1
                if log_cb:
                    log_cb(f"[{uploaded_count}/{len(files)}] 已上传：{rel} -> {remote_file_path}")

            return uploaded_count

        try:
            return self._run_with_encoding_fallback(f"批量上传目录 '{root.name}'", _run)
        except (TransferCancelledError, FtpOperationError):
            raise
        except Exception as exc:
            raise FtpOperationError(_format_ftp_error(f"批量上传目录 '{root.name}'", exc)) from exc

    def download_file(
        self,
        remote_file_path: str,
        local_target: str | Path,
        progress_cb: Optional[ProgressCallback] = None,
        log_cb: Optional[LogCallback] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        """下载单个远程文件到本地。"""
        remote_path = normalize_remote_dir(remote_file_path)
        target = Path(local_target)
        if target.is_dir() or str(local_target).endswith(("/", "\\")):
            target = target / posixpath.basename(remote_path)
        target.parent.mkdir(parents=True, exist_ok=True)

        def _run(ftp: ftplib.FTP) -> Path:
            total_size = self._try_get_remote_size(ftp, remote_path)
            self._download_single_with_session(
                ftp=ftp,
                remote_path=remote_path,
                dest=target,
                transferred_before=0,
                total_bytes=total_size,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            if log_cb:
                log_cb(f"下载成功：{remote_path} -> {target}")
            return target

        try:
            return self._run_with_encoding_fallback(f"下载文件 '{remote_path}'", _run)
        except (TransferCancelledError, FtpOperationError):
            raise
        except Exception as exc:
            raise FtpOperationError(_format_ftp_error(f"下载文件 '{remote_path}'", exc)) from exc

    def download_directory(
        self,
        remote_dir: str,
        local_dir: str | Path,
        progress_cb: Optional[ProgressCallback] = None,
        log_cb: Optional[LogCallback] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> int:
        """递归下载整个远程目录到本地文件夹。"""
        source_dir = normalize_remote_dir(remote_dir)
        dest_root = Path(local_dir)
        dest_root.mkdir(parents=True, exist_ok=True)

        ftp = self._connect()
        try:
            remote_files = self._collect_remote_files(ftp, source_dir, cancel_event)
            total_bytes = sum(item.size for item in remote_files)
            transferred_bytes = 0
            downloaded_count = 0

            for entry in remote_files:
                self._check_cancelled(cancel_event)
                rel = posixpath.relpath(entry.full_path, source_dir)
                local_file = dest_root / rel
                local_file.parent.mkdir(parents=True, exist_ok=True)
                self._download_single_with_session(
                    ftp=ftp,
                    remote_path=entry.full_path,
                    dest=local_file,
                    transferred_before=transferred_bytes,
                    total_bytes=total_bytes,
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                )
                transferred_bytes += entry.size
                downloaded_count += 1
                if log_cb:
                    log_cb(
                        f"[{downloaded_count}/{len(remote_files)}] 已下载：{entry.full_path} -> {local_file}"
                    )
            return downloaded_count
        except TransferCancelledError:
            raise
        except FtpOperationError:
            raise
        except Exception as exc:
            raise FtpOperationError(_format_ftp_error(f"下载目录 '{source_dir}'", exc)) from exc
        finally:
            self._safe_quit(ftp)

    def _collect_remote_files(
        self,
        ftp: ftplib.FTP,
        current_dir: str,
        cancel_event: Optional[threading.Event],
    ) -> List[RemoteEntry]:
        """递归收集远程目录下的所有文件。"""
        self._check_cancelled(cancel_event)
        collected: List[RemoteEntry] = []
        for entry in self._list_dir_with_session(ftp, current_dir):
            self._check_cancelled(cancel_event)
            if entry.is_dir:
                collected.extend(self._collect_remote_files(ftp, entry.full_path, cancel_event))
            else:
                if entry.size <= 0:
                    entry.size = self._try_get_remote_size(ftp, entry.full_path)
                collected.append(entry)
        return collected

    @staticmethod
    def _try_get_remote_size(ftp: ftplib.FTP, remote_path: str) -> int:
        """尝试获取远程文件大小，失败时返回 0。"""
        try:
            size = ftp.size(remote_path)
            return int(size or 0)
        except ftplib.all_errors:
            return 0

    def _upload_single_with_session(
        self,
        ftp: ftplib.FTP,
        src: Path,
        remote_path: str,
        transferred_before: int,
        total_bytes: int,
        progress_cb: Optional[ProgressCallback],
        cancel_event: Optional[threading.Event],
    ) -> None:
        """执行单文件 STOR 上传并推送进度。"""
        sent = 0

        def on_chunk(chunk: bytes) -> None:
            nonlocal sent
            self._check_cancelled(cancel_event)
            sent += len(chunk)
            if progress_cb:
                progress_cb(transferred_before + sent, total_bytes, src.name)

        with src.open("rb") as fp:
            ftp.storbinary(f"STOR {remote_path}", fp, blocksize=self.CHUNK_SIZE, callback=on_chunk)

    def _download_single_with_session(
        self,
        ftp: ftplib.FTP,
        remote_path: str,
        dest: Path,
        transferred_before: int,
        total_bytes: int,
        progress_cb: Optional[ProgressCallback],
        cancel_event: Optional[threading.Event],
    ) -> None:
        """执行单文件 RETR 下载并推送进度。"""
        received = 0
        filename = posixpath.basename(remote_path)
        with dest.open("wb") as fp:

            def on_chunk(chunk: bytes) -> None:
                nonlocal received
                self._check_cancelled(cancel_event)
                fp.write(chunk)
                received += len(chunk)
                if progress_cb:
                    progress_cb(transferred_before + received, total_bytes, filename)

            ftp.retrbinary(f"RETR {remote_path}", on_chunk, blocksize=self.CHUNK_SIZE)

    @staticmethod
    def _check_cancelled(cancel_event: Optional[threading.Event]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise TransferCancelledError("传输已取消。")

    @staticmethod
    def _safe_quit(ftp: ftplib.FTP) -> None:
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass
