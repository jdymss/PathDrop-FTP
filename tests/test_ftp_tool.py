"""FTP 传输工具单元测试（覆盖配置加密、路径规范化与目录上传/下载）。"""

from __future__ import annotations

import ftplib
import posixpath
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config_store import ConfigStore, HostProfile
from app.ftp_client import (
    FtpConnectionParams,
    FtpTransferClient,
    build_remote_file_path,
    normalize_remote_dir,
    parse_host_and_port,
)


class FakeFtpSession:
    """内存模拟 FTP 会话，用于验证目录创建、上传、下载与列表逻辑。"""

    def __init__(self) -> None:
        self.dirs: set[str] = {"/"}
        self.files: dict[str, bytes] = {}
        self.cwd_path: str = "/"
        self.encoding = "utf-8"

    def connect(self, host: str, port: int) -> None:
        return None

    def login(self, user: str, passwd: str) -> None:
        return None

    def set_pasv(self, val: bool) -> None:
        return None

    def sendcmd(self, cmd: str) -> str:
        return "200 OK"

    def pwd(self) -> str:
        return self.cwd_path

    def cwd(self, pathname: str) -> None:
        if pathname == "/":
            self.cwd_path = "/"
            return
        target = (
            pathname
            if pathname.startswith("/")
            else posixpath.normpath(posixpath.join(self.cwd_path, pathname))
        )
        if target not in self.dirs:
            raise ftplib.error_perm(f"550 Directory not found: {target}")
        self.cwd_path = target

    def mkd(self, dirname: str) -> str:
        target = (
            dirname
            if dirname.startswith("/")
            else posixpath.normpath(posixpath.join(self.cwd_path, dirname))
        )
        self.dirs.add(target)
        return target

    def storbinary(self, cmd: str, fp, blocksize: int = 8192, callback=None) -> str:
        remote_path = cmd.split(" ", 1)[1]
        chunks = []
        while True:
            data = fp.read(blocksize)
            if not data:
                break
            chunks.append(data)
            if callback:
                callback(data)
        self.files[remote_path] = b"".join(chunks)
        return "226 Transfer complete"

    def retrbinary(self, cmd: str, callback, blocksize: int = 8192) -> str:
        remote_path = cmd.split(" ", 1)[1]
        if remote_path not in self.files:
            raise ftplib.error_perm(f"550 File not found: {remote_path}")
        data = self.files[remote_path]
        for idx in range(0, len(data), blocksize):
            callback(data[idx : idx + blocksize])
        return "226 Transfer complete"

    def size(self, remote_path: str) -> int:
        if remote_path not in self.files:
            raise ftplib.error_perm("550 Not found")
        return len(self.files[remote_path])

    def mlsd(self, path: str):
        target = normalize_remote_dir(path)
        if target not in self.dirs:
            raise ftplib.error_perm("550 Not found")
        seen_dirs = set()
        for d in sorted(self.dirs):
            if d != target and posixpath.dirname(d) == target:
                name = posixpath.basename(d)
                seen_dirs.add(name)
                yield name, {"type": "dir"}
        for f, content in sorted(self.files.items()):
            if posixpath.dirname(f) == target:
                name = posixpath.basename(f)
                if name not in seen_dirs:
                    yield name, {"type": "file", "size": str(len(content))}

    def quit(self) -> str:
        return "221 Goodbye"

    def close(self) -> None:
        return None


class TestConfigStore(unittest.TestCase):
    """测试主机配置加密持久化。"""

    def test_encrypt_and_persist_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(base_dir=Path(tmp))
            cfg = store.load()
            profile = HostProfile(
                name="测试主机",
                host="192.168.1.10",
                port=2121,
                username="cfa_user",
                password="MySecretPassword!123",
                remote_dir="/uploads/cfa",
                remember_password=True,
            )
            store.upsert_profile(cfg, profile)

            raw_json = store.config_path.read_text(encoding="utf-8")
            self.assertNotIn("MySecretPassword!123", raw_json)

            reloaded = store.load()
            self.assertEqual(len(reloaded.profiles), 1)
            self.assertEqual(reloaded.profiles[0].password, "MySecretPassword!123")
            self.assertEqual(reloaded.profiles[0].remote_dir, "/uploads/cfa")

    def test_do_not_save_password_when_unchecked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(base_dir=Path(tmp))
            cfg = store.load()
            profile = HostProfile(
                name="临时主机",
                host="10.0.0.5",
                username="guest",
                password="TempPassword",
                remember_password=False,
            )
            store.upsert_profile(cfg, profile)
            reloaded = store.load()
            self.assertEqual(reloaded.profiles[0].password, "")

    def test_delete_and_clear_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ConfigStore(base_dir=Path(tmp))
            cfg = store.load()
            for idx in range(3):
                cfg = store.append_history(
                    cfg,
                    direction="上传",
                    host="10.0.0.1",
                    local_path=f"/tmp/f{idx}.txt",
                    remote_path=f"/remote/f{idx}.txt",
                    status="成功",
                )
            cfg = store.delete_history_entries(cfg, {0, 2})
            reloaded = store.load()
            self.assertEqual(len(reloaded.history), 1)
            self.assertEqual(reloaded.history[0].local_path, "/tmp/f1.txt")

            cfg = store.clear_history(reloaded)
            self.assertEqual(len(store.load().history), 0)


class TestFtpClient(unittest.TestCase):
    """测试 FTP 路径拼接、自动建目录与批量传输逻辑。"""

    def test_path_helpers(self) -> None:
        self.assertEqual(normalize_remote_dir(r"\cfa\2026\data"), "/cfa/2026/data")
        self.assertEqual(normalize_remote_dir(""), "/")
        self.assertEqual(
            build_remote_file_path("/cfa/upload", "report.csv"),
            "/cfa/upload/report.csv",
        )

    def test_upload_file_creates_remote_dir(self) -> None:
        fake = FakeFtpSession()
        params = FtpConnectionParams(host="127.0.0.1", username="u", password="p")
        client = FtpTransferClient(params)

        with tempfile.TemporaryDirectory() as tmp:
            local_file = Path(tmp) / "sample.txt"
            local_file.write_bytes(b"hello cfa ftp")

            with patch.object(client, "_connect", return_value=fake):
                remote_path = client.upload_file(local_file, "/new_dir/sub_dir")

        self.assertEqual(remote_path, "/new_dir/sub_dir/sample.txt")
        self.assertIn("/new_dir/sub_dir", fake.dirs)
        self.assertEqual(fake.files["/new_dir/sub_dir/sample.txt"], b"hello cfa ftp")

    def test_upload_and_download_directory_preserve_structure(self) -> None:
        fake = FakeFtpSession()
        params = FtpConnectionParams(host="127.0.0.1", username="u", password="p")
        client = FtpTransferClient(params)

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "batch_a"
            (src_dir / "nested").mkdir(parents=True)
            (src_dir / "root.txt").write_bytes(b"root-data")
            (src_dir / "nested" / "inner.bin").write_bytes(b"\x01\x02\x03")

            with patch.object(client, "_connect", return_value=fake):
                uploaded = client.upload_directory(
                    local_dir=src_dir,
                    remote_dir="/target_root",
                    include_root_folder=True,
                )
            self.assertEqual(uploaded, 2)
            self.assertEqual(fake.files["/target_root/batch_a/root.txt"], b"root-data")
            self.assertEqual(fake.files["/target_root/batch_a/nested/inner.bin"], b"\x01\x02\x03")

            with patch.object(client, "_connect", return_value=fake):
                entries = client.list_remote_dir("/target_root/batch_a")
            self.assertEqual([e.name for e in entries], ["nested", "root.txt"])

            dest_dir = Path(tmp) / "downloaded"
            with patch.object(client, "_connect", return_value=fake):
                downloaded = client.download_directory("/target_root/batch_a", dest_dir)
            self.assertEqual(downloaded, 2)
            self.assertEqual((dest_dir / "root.txt").read_bytes(), b"root-data")
            self.assertEqual((dest_dir / "nested" / "inner.bin").read_bytes(), b"\x01\x02\x03")

    def test_list_remote_dir_fallback_to_gb18030_on_utf8_decode_error(self) -> None:
        class EncodingSensitiveSession(FakeFtpSession):
            def __init__(self, enc: str) -> None:
                super().__init__()
                self.encoding = enc
                self.dirs.add("/中文目录")

            def mlsd(self, path: str):
                if self.encoding == "utf-8":
                    raise UnicodeDecodeError("utf-8", b"\xbe", 0, 1, "invalid start byte")
                yield from super().mlsd(path)

        params = FtpConnectionParams(host="127.0.0.1", username="u", password="p")
        client = FtpTransferClient(params)

        def fake_connect(encoding: str | None = None):
            return EncodingSensitiveSession(encoding or "utf-8")

        with patch.object(client, "_connect", side_effect=fake_connect):
            entries = client.list_remote_dir("/")

        self.assertEqual([e.name for e in entries], ["中文目录"])

    def test_parse_host_and_port(self) -> None:
        self.assertEqual(
            parse_host_and_port("ftp://192.168.1.10/data", 21, False),
            ("192.168.1.10", 21, False),
        )
        self.assertEqual(
            parse_host_and_port("ftps://ftp.example.com:2121", 21, False),
            ("ftp.example.com", 2121, True),
        )
        self.assertEqual(
            parse_host_and_port("10.0.0.5:2121", 21, False),
            ("10.0.0.5", 2121, False),
        )

    def test_list_remote_dir_fallback_to_list_and_empty_dir(self) -> None:
        class ListOnlySession(FakeFtpSession):
            def mlsd(self, path: str):
                raise ftplib.error_perm("500 MLSD not understood")

            def retrlines(self, cmd: str, callback):
                if self.cwd_path == "/empty":
                    raise ftplib.error_perm("550 No files found")
                for line in [
                    "drwxr-xr-x 2 root root 4096 Dec 22 14:00 报表目录",
                    "-rw-r--r-- 1 root root 1024 Dec 22 14:00 readme.txt",
                    "12-22-26  02:30PM       <DIR>          IIS子目录",
                ]:
                    callback(line)
                return "226 Transfer complete"

        fake = ListOnlySession()
        fake.dirs.add("/empty")
        client = FtpTransferClient(FtpConnectionParams(host="127.0.0.1"))

        with patch.object(client, "_connect", return_value=fake):
            entries = client.list_remote_dir("/")
        self.assertEqual([(e.name, e.is_dir, e.size) for e in entries], [
            ("IIS子目录", True, 0),
            ("报表目录", True, 0),
            ("readme.txt", False, 1024),
        ])

        with patch.object(client, "_connect", return_value=fake):
            empty_entries = client.list_remote_dir("/empty")
        self.assertEqual(empty_entries, [])

    def test_list_remote_dir_fallback_to_pwd_when_root_denied(self) -> None:
        class IsolatedUserSession(FakeFtpSession):
            def __init__(self) -> None:
                super().__init__()
                self.dirs = {"/user_home", "/user_home/uploads"}
                self.cwd_path = "/user_home"

            def cwd(self, pathname: str) -> None:
                if pathname == "/":
                    raise ftplib.error_perm("550 Access is denied")
                super().cwd(pathname)

            def mlsd(self, path: str):
                if path == "/":
                    raise ftplib.error_perm("550 Access is denied")
                yield from super().mlsd(path)

        fake = IsolatedUserSession()
        client = FtpTransferClient(FtpConnectionParams(host="127.0.0.1"))
        with patch.object(client, "_connect", return_value=fake):
            entries = client.list_remote_dir("/")
        self.assertEqual([e.name for e in entries], ["uploads"])

    def test_debug_hooks_mask_password(self) -> None:
        fake = FakeFtpSession()
        fake.putcmd = lambda line: None
        fake.getresp = lambda: "230 OK"
        logs: list[str] = []
        client = FtpTransferClient(
            FtpConnectionParams(
                host="127.0.0.1",
                debug=True,
                debug_cb=logs.append,
            )
        )
        client._attach_debug_hooks(fake)  # type: ignore[arg-type]
        fake.putcmd("USER alice")
        fake.putcmd("PASS SuperSecret123")
        fake.getresp()

        joined = "\n".join(logs)
        self.assertIn("USER alice", joined)
        self.assertIn("PASS ******", joined)
        self.assertNotIn("SuperSecret123", joined)
        self.assertIn("230 OK", joined)


if __name__ == "__main__":
    unittest.main()
