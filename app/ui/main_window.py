"""FTP 传输工具主窗口（简体中文 Tkinter 桌面界面）。"""

from __future__ import annotations

import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Optional

from app.config_store import AppConfig, ConfigStore, HostProfile
from app.ftp_client import (
    FtpConnectionParams,
    FtpOperationError,
    FtpTransferClient,
    TransferCancelledError,
    normalize_remote_dir,
)
from app.ui.remote_browser import RemoteBrowserDialog
from app.version import __version__


def get_asset_path(relative_path: str) -> Path:
    """获取资源文件路径，兼容源码运行与 PyInstaller 打包环境。"""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    return base / relative_path


def apply_window_icon(window: tk.Misc) -> None:
    """为 Tkinter 窗口应用高分辨率自定义图标，兼容源码运行与打包后重命名。"""
    ico_path = get_asset_path("assets/icon.ico")
    png_path = get_asset_path("assets/icon.png")

    if sys.platform.startswith("win"):
        # Windows 下使用 default= 一次应用到主窗口与所有子窗口，避免被 iconphoto 覆盖
        target_ico = str(ico_path) if ico_path.exists() else (
            sys.executable if getattr(sys, "frozen", False) else ""
        )
        if target_ico:
            try:
                window.iconbitmap(default=target_ico)
                return
            except tk.TclError:
                pass

    if png_path.exists():
        try:
            icon_img = tk.PhotoImage(file=str(png_path))
            window.iconphoto(True, icon_img)
            window._icon_image = icon_img  # 防止图片对象被垃圾回收
        except tk.TclError:
            pass


class MainWindow(tk.Tk):
    """支持指定上传目录与批量目录传输的 FTP 桌面主界面。"""

    def __init__(self, store: Optional[ConfigStore] = None) -> None:
        super().__init__()
        self.title(f"PathDrop FTP v{__version__}")
        self.geometry("820x640")
        self.minsize(760, 580)
        apply_window_icon(self)

        self.store = store or ConfigStore()
        self.config_data: AppConfig = self.store.load()
        self.cancel_event = threading.Event()
        self.is_running = False

        self._init_vars()
        self._build_ui()
        self._load_profiles_into_ui()
        self._update_mode_state()

    def _init_vars(self) -> None:
        self.host_var = tk.StringVar()
        self.port_var = tk.StringVar(value="21")
        self.username_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.remember_pwd_var = tk.BooleanVar(value=True)
        self.use_ftps_var = tk.BooleanVar(value=False)
        self.passive_mode_var = tk.BooleanVar(value=True)
        self.debug_var = tk.BooleanVar(value=False)

        self.direction_var = tk.StringVar(value="upload")
        self.target_type_var = tk.StringVar(value="file")
        self.remote_dir_var = tk.StringVar(value="/")
        self.remote_filename_var = tk.StringVar()
        self.local_path_var = tk.StringVar()
        self.include_root_var = tk.BooleanVar(value=True)

        self.status_var = tk.StringVar(value="就绪")
        self.progress_var = tk.DoubleVar(value=0.0)

    def _build_ui(self) -> None:
        root_frame = ttk.Frame(self, padding=14)
        root_frame.pack(fill=tk.BOTH, expand=True)

        # 1. 服务器连接配置区
        conn_frame = ttk.LabelFrame(root_frame, text="服务器连接配置", padding=10)
        conn_frame.pack(fill=tk.X, pady=(0, 10))
        conn_frame.columnconfigure(1, weight=1)

        ttk.Label(conn_frame, text="主机地址：").grid(row=0, column=0, sticky=tk.W, pady=4)
        self.host_combo = ttk.Combobox(conn_frame, textvariable=self.host_var)
        self.host_combo.grid(row=0, column=1, sticky=tk.EW, padx=(4, 10), pady=4)
        self.host_combo.bind("<<ComboboxSelected>>", self._on_profile_selected)

        ttk.Label(conn_frame, text="端口：").grid(row=0, column=2, sticky=tk.W, pady=4)
        ttk.Entry(conn_frame, textvariable=self.port_var, width=8).grid(
            row=0, column=3, sticky=tk.W, padx=(4, 10), pady=4
        )

        btn_box = ttk.Frame(conn_frame)
        btn_box.grid(row=0, column=4, sticky=tk.E, pady=4)
        ttk.Button(btn_box, text="测试连接", command=self._test_connection).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_box, text="保存配置", command=self._save_current_profile).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_box, text="删除配置", command=self._delete_current_profile).pack(side=tk.LEFT, padx=2)

        ttk.Label(conn_frame, text="账号：").grid(row=1, column=0, sticky=tk.W, pady=4)
        ttk.Entry(conn_frame, textvariable=self.username_var).grid(
            row=1, column=1, sticky=tk.EW, padx=(4, 10), pady=4
        )

        ttk.Label(conn_frame, text="密码：").grid(row=1, column=2, sticky=tk.W, pady=4)
        pwd_box = ttk.Frame(conn_frame)
        pwd_box.grid(row=1, column=3, columnspan=2, sticky=tk.EW, padx=(4, 0), pady=4)
        pwd_box.columnconfigure(0, weight=1)
        self.password_visible = False
        self.password_entry = ttk.Entry(pwd_box, textvariable=self.password_var, show="*")
        self.password_entry.grid(row=0, column=0, sticky=tk.EW)
        self.toggle_pwd_btn = ttk.Button(
            pwd_box, text="显示", width=6, command=self._toggle_password_visibility
        )
        self.toggle_pwd_btn.grid(row=0, column=1, padx=(4, 0))

        opt_box = ttk.Frame(conn_frame)
        opt_box.grid(row=2, column=1, columnspan=4, sticky=tk.W, pady=(4, 0))
        ttk.Checkbutton(opt_box, text="记住密码（本地加密保存）", variable=self.remember_pwd_var).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Checkbutton(opt_box, text="启用 FTPS (显式 TLS)", variable=self.use_ftps_var).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Checkbutton(opt_box, text="被动模式 (PASV)", variable=self.passive_mode_var).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Checkbutton(opt_box, text="调试日志 (Debug)", variable=self.debug_var).pack(
            side=tk.LEFT
        )

        # 2. 传输方向与目录设置区
        transfer_frame = ttk.LabelFrame(root_frame, text="传输设置（支持指定上传目录）", padding=10)
        transfer_frame.pack(fill=tk.X, pady=(0, 10))
        transfer_frame.columnconfigure(1, weight=1)

        ttk.Label(transfer_frame, text="传输方向：").grid(row=0, column=0, sticky=tk.W, pady=4)
        dir_box = ttk.Frame(transfer_frame)
        dir_box.grid(row=0, column=1, columnspan=2, sticky=tk.W, pady=4)
        ttk.Radiobutton(
            dir_box,
            text="上传到服务器",
            value="upload",
            variable=self.direction_var,
            command=self._update_mode_state,
        ).pack(side=tk.LEFT, padx=(0, 16))
        ttk.Radiobutton(
            dir_box,
            text="从服务器下载",
            value="download",
            variable=self.direction_var,
            command=self._update_mode_state,
        ).pack(side=tk.LEFT, padx=(0, 24))

        ttk.Label(dir_box, text="传输对象：").pack(side=tk.LEFT, padx=(8, 6))
        ttk.Radiobutton(
            dir_box,
            text="单个文件",
            value="file",
            variable=self.target_type_var,
            command=self._update_mode_state,
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Radiobutton(
            dir_box,
            text="整个文件夹",
            value="folder",
            variable=self.target_type_var,
            command=self._update_mode_state,
        ).pack(side=tk.LEFT)

        ttk.Label(transfer_frame, text="远程目录：").grid(row=1, column=0, sticky=tk.W, pady=4)
        ttk.Entry(transfer_frame, textvariable=self.remote_dir_var).grid(
            row=1, column=1, sticky=tk.EW, padx=(4, 8), pady=4
        )
        ttk.Button(
            transfer_frame,
            text="浏览远程目录",
            command=self._open_remote_browser,
        ).grid(row=1, column=2, sticky=tk.EW, pady=4)

        ttk.Label(transfer_frame, text="远程文件名：").grid(row=2, column=0, sticky=tk.W, pady=4)
        self.remote_filename_entry = ttk.Entry(transfer_frame, textvariable=self.remote_filename_var)
        self.remote_filename_entry.grid(row=2, column=1, sticky=tk.EW, padx=(4, 8), pady=4)
        self.include_root_chk = ttk.Checkbutton(
            transfer_frame,
            text="上传时包含本地根文件夹",
            variable=self.include_root_var,
        )
        self.include_root_chk.grid(row=2, column=2, sticky=tk.W, pady=4)

        ttk.Label(transfer_frame, text="本地路径：").grid(row=3, column=0, sticky=tk.W, pady=4)
        ttk.Entry(transfer_frame, textvariable=self.local_path_var).grid(
            row=3, column=1, sticky=tk.EW, padx=(4, 8), pady=4
        )
        local_btn_box = ttk.Frame(transfer_frame)
        local_btn_box.grid(row=3, column=2, sticky=tk.EW, pady=4)
        ttk.Button(local_btn_box, text="选择文件", command=self._browse_local_file).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(local_btn_box, text="选择文件夹", command=self._browse_local_folder).pack(
            side=tk.LEFT
        )

        # 3. 执行控制与进度区
        action_frame = ttk.Frame(root_frame)
        action_frame.pack(fill=tk.X, pady=(0, 8))

        self.execute_btn = ttk.Button(action_frame, text="执行传输", command=self._start_transfer)
        self.execute_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.cancel_btn = ttk.Button(
            action_frame, text="取消传输", command=self._cancel_transfer, state=tk.DISABLED
        )
        self.cancel_btn.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(action_frame, text="查看历史记录", command=self._show_history_dialog).pack(
            side=tk.LEFT
        )
        ttk.Label(action_frame, textvariable=self.status_var).pack(side=tk.RIGHT)

        self.progress_bar = ttk.Progressbar(
            root_frame, variable=self.progress_var, maximum=100.0, mode="determinate"
        )
        self.progress_bar.pack(fill=tk.X, pady=(0, 8))

        # 4. 实时日志区
        log_frame = ttk.LabelFrame(root_frame, text="运行日志", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)
        log_toolbar = ttk.Frame(log_frame)
        log_toolbar.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(log_toolbar, text="复制日志", command=self._copy_logs).pack(side=tk.RIGHT, padx=(4, 0))
        ttk.Button(log_toolbar, text="清空日志", command=self._clear_logs).pack(side=tk.RIGHT)
        self.log_text = ScrolledText(log_frame, height=10, state=tk.DISABLED, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _load_profiles_into_ui(self) -> None:
        names = [p.name for p in self.config_data.profiles]
        self.host_combo["values"] = names
        selected_name = self.config_data.last_profile_name
        profile = next((p for p in self.config_data.profiles if p.name == selected_name), None)
        if profile is None and self.config_data.profiles:
            profile = self.config_data.profiles[0]
        if profile is not None:
            self._apply_profile(profile)

    def _apply_profile(self, profile: HostProfile) -> None:
        self.host_var.set(profile.host)
        self.port_var.set(str(profile.port))
        self.username_var.set(profile.username)
        self.password_var.set(profile.password)
        self.remote_dir_var.set(profile.remote_dir or "/")
        self.use_ftps_var.set(profile.use_ftps)
        self.passive_mode_var.set(profile.passive_mode)
        self.remember_pwd_var.set(profile.remember_password)

    def _toggle_password_visibility(self) -> None:
        self.password_visible = not self.password_visible
        self.password_entry.configure(show="" if self.password_visible else "*")
        self.toggle_pwd_btn.configure(text="隐藏" if self.password_visible else "显示")

    def _on_profile_selected(self, _event: tk.Event) -> None:
        selected_name = self.host_var.get().strip()
        profile = next((p for p in self.config_data.profiles if p.name == selected_name), None)
        if profile:
            self._apply_profile(profile)

    def _collect_connection_params(self) -> FtpConnectionParams:
        host = self.host_var.get().strip()
        if not host:
            raise ValueError("请输入或选择主机地址。")
        try:
            port = int(self.port_var.get().strip() or "21")
        except ValueError as exc:
            raise ValueError("端口号必须是有效的整数。") from exc
        return FtpConnectionParams(
            host=host,
            port=port,
            username=self.username_var.get().strip(),
            password=self.password_var.get(),
            use_ftps=self.use_ftps_var.get(),
            passive_mode=self.passive_mode_var.get(),
            debug=self.debug_var.get(),
            debug_cb=lambda msg: self.after(0, lambda m=msg: self._append_log(m)),
        )

    def _save_current_profile(self) -> None:
        try:
            params = self._collect_connection_params()
        except ValueError as exc:
            messagebox.showwarning("参数提示", str(exc), parent=self)
            return

        profile_name = f"{params.host}:{params.port}" if params.port != 21 else params.host
        profile = HostProfile(
            name=profile_name,
            host=params.host,
            port=params.port,
            username=params.username,
            password=params.password,
            remote_dir=normalize_remote_dir(self.remote_dir_var.get()),
            use_ftps=params.use_ftps,
            passive_mode=params.passive_mode,
            remember_password=self.remember_pwd_var.get(),
        )
        self.config_data = self.store.upsert_profile(self.config_data, profile)
        self.host_combo["values"] = [p.name for p in self.config_data.profiles]
        self._append_log(f"已保存主机配置：{profile.name}")
        messagebox.showinfo("保存成功", f"主机配置“{profile.name}”已加密保存。", parent=self)

    def _delete_current_profile(self) -> None:
        current = self.host_var.get().strip()
        if not current:
            return
        matched = next(
            (p for p in self.config_data.profiles if p.name == current or p.host == current),
            None,
        )
        if not matched:
            messagebox.showinfo("提示", "当前主机尚未保存在配置列表中。", parent=self)
            return
        if not messagebox.askyesno("确认删除", f"确定删除已保存的主机配置“{matched.name}”吗？", parent=self):
            return
        self.config_data = self.store.delete_profile(self.config_data, matched.name)
        self.host_combo["values"] = [p.name for p in self.config_data.profiles]
        self._append_log(f"已删除主机配置：{matched.name}")

    def _test_connection(self) -> None:
        try:
            params = self._collect_connection_params()
        except ValueError as exc:
            messagebox.showwarning("参数提示", str(exc), parent=self)
            return

        self.status_var.set("正在测试连接...")

        def worker() -> None:
            try:
                pwd = FtpTransferClient(params).test_connection()
                self.after(
                    0,
                    lambda: (
                        self.status_var.set("连接成功"),
                        self._append_log(f"连接测试成功，远程当前目录：{pwd}"),
                        messagebox.showinfo("连接成功", f"FTP 连接正常！\n远程工作目录：{pwd}", parent=self),
                    ),
                )
            except Exception as exc:
                self.after(
                    0,
                    lambda: (
                        self.status_var.set("连接失败"),
                        self._append_log(str(exc)),
                        messagebox.showerror("连接失败", str(exc), parent=self),
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _open_remote_browser(self) -> None:
        try:
            params = self._collect_connection_params()
        except ValueError as exc:
            messagebox.showwarning("参数提示", str(exc), parent=self)
            return
        RemoteBrowserDialog(
            master=self,
            params=params,
            initial_dir=self.remote_dir_var.get(),
            on_select=lambda chosen: self.remote_dir_var.set(chosen),
        )

    def _browse_local_file(self) -> None:
        if self.direction_var.get() == "upload":
            path = filedialog.askopenfilename(title="选择要上传的本地文件", parent=self)
            if path:
                self.target_type_var.set("file")
                self.local_path_var.set(path)
                if not self.remote_filename_var.get().strip():
                    self.remote_filename_var.set(Path(path).name)
        else:
            default_name = self.remote_filename_var.get().strip() or "download.dat"
            path = filedialog.asksaveasfilename(
                title="选择本地保存路径", initialfile=default_name, parent=self
            )
            if path:
                self.target_type_var.set("file")
                self.local_path_var.set(path)
        self._update_mode_state()

    def _browse_local_folder(self) -> None:
        path = filedialog.askdirectory(title="选择本地文件夹", parent=self)
        if path:
            self.target_type_var.set("folder")
            self.local_path_var.set(path)
            self._update_mode_state()

    def _update_mode_state(self) -> None:
        is_folder = self.target_type_var.get() == "folder"
        is_upload = self.direction_var.get() == "upload"
        if is_folder:
            self.remote_filename_entry.configure(state=tk.DISABLED)
            self.include_root_chk.configure(state=tk.NORMAL if is_upload else tk.DISABLED)
        else:
            self.remote_filename_entry.configure(state=tk.NORMAL)
            self.include_root_chk.configure(state=tk.DISABLED)

    def _start_transfer(self) -> None:
        if self.is_running:
            return
        try:
            params = self._collect_connection_params()
        except ValueError as exc:
            messagebox.showwarning("参数提示", str(exc), parent=self)
            return

        direction = self.direction_var.get()
        target_type = self.target_type_var.get()
        remote_dir = normalize_remote_dir(self.remote_dir_var.get())
        self.remote_dir_var.set(remote_dir)
        remote_filename = self.remote_filename_var.get().strip()
        local_path = self.local_path_var.get().strip()

        if not local_path:
            messagebox.showwarning("参数提示", "请选择本地文件或本地文件夹路径。", parent=self)
            return
        if direction == "download" and target_type == "file" and not remote_filename:
            messagebox.showwarning("参数提示", "下载单个文件时，请填写远程文件名。", parent=self)
            return

        self.is_running = True
        self.cancel_event.clear()
        self.progress_var.set(0.0)
        self.execute_btn.configure(state=tk.DISABLED)
        self.cancel_btn.configure(state=tk.NORMAL)
        self.status_var.set("正在传输...")

        def on_progress(done: int, total: int, current_name: str) -> None:
            pct = (done / total * 100.0) if total > 0 else 0.0
            self.after(
                0,
                lambda: (
                    self.progress_var.set(min(100.0, pct)),
                    self.status_var.set(f"传输中：{current_name} ({pct:.1f}%)"),
                ),
            )

        def on_log(msg: str) -> None:
            self.after(0, lambda: self._append_log(msg))

        def worker() -> None:
            client = FtpTransferClient(params)
            status_text = "成功"
            detail_text = ""
            remote_target_display = remote_dir
            try:
                if direction == "upload" and target_type == "file":
                    remote_target_display = client.upload_file(
                        local_file=local_path,
                        remote_dir=remote_dir,
                        remote_filename=remote_filename or None,
                        progress_cb=on_progress,
                        log_cb=on_log,
                        cancel_event=self.cancel_event,
                    )
                    detail_text = "单文件上传完成"
                elif direction == "upload" and target_type == "folder":
                    count = client.upload_directory(
                        local_dir=local_path,
                        remote_dir=remote_dir,
                        include_root_folder=self.include_root_var.get(),
                        progress_cb=on_progress,
                        log_cb=on_log,
                        cancel_event=self.cancel_event,
                    )
                    detail_text = f"目录上传完成，共 {count} 个文件"
                elif direction == "download" and target_type == "file":
                    remote_target_display = f"{remote_dir.rstrip('/')}/{remote_filename}"
                    client.download_file(
                        remote_file_path=remote_target_display,
                        local_target=local_path,
                        progress_cb=on_progress,
                        log_cb=on_log,
                        cancel_event=self.cancel_event,
                    )
                    detail_text = "单文件下载完成"
                else:
                    count = client.download_directory(
                        remote_dir=remote_dir,
                        local_dir=local_path,
                        progress_cb=on_progress,
                        log_cb=on_log,
                        cancel_event=self.cancel_event,
                    )
                    detail_text = f"目录下载完成，共 {count} 个文件"

                self.after(0, lambda: self._on_transfer_success(detail_text))
            except TransferCancelledError:
                status_text = "已取消"
                detail_text = "用户取消传输"
                self.after(0, lambda: self._on_transfer_cancelled())
            except (FtpOperationError, Exception) as exc:
                status_text = "失败"
                detail_text = str(exc)
                self.after(0, lambda: self._on_transfer_error(str(exc)))
            finally:
                self.after(
                    0,
                    lambda: self._record_history(
                        direction="上传" if direction == "upload" else "下载",
                        host=params.host,
                        local_path=local_path,
                        remote_path=remote_target_display,
                        status=status_text,
                        detail=detail_text,
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _cancel_transfer(self) -> None:
        self.cancel_event.set()
        self.status_var.set("正在取消...")
        self._append_log("正在请求取消当前传输任务...")

    def _on_transfer_success(self, detail: str) -> None:
        self.is_running = False
        self.progress_var.set(100.0)
        self.execute_btn.configure(state=tk.NORMAL)
        self.cancel_btn.configure(state=tk.DISABLED)
        self.status_var.set("传输完成")
        self._append_log(detail)
        messagebox.showinfo("完成", detail, parent=self)

    def _on_transfer_cancelled(self) -> None:
        self.is_running = False
        self.execute_btn.configure(state=tk.NORMAL)
        self.cancel_btn.configure(state=tk.DISABLED)
        self.status_var.set("已取消")
        self._append_log("传输已取消。")

    def _on_transfer_error(self, message: str) -> None:
        self.is_running = False
        self.execute_btn.configure(state=tk.NORMAL)
        self.cancel_btn.configure(state=tk.DISABLED)
        self.status_var.set("传输失败")
        self._append_log(message)
        messagebox.showerror("传输失败", message, parent=self)

    def _record_history(
        self,
        direction: str,
        host: str,
        local_path: str,
        remote_path: str,
        status: str,
        detail: str,
    ) -> None:
        self.config_data = self.store.append_history(
            self.config_data,
            direction=direction,
            host=host,
            local_path=local_path,
            remote_path=remote_path,
            status=status,
            detail=detail,
        )

    def _append_log(self, text: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"[{timestamp}] {text}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _copy_logs(self) -> None:
        content = self.log_text.get("1.0", tk.END).strip()
        if not content:
            return
        self.clipboard_clear()
        self.clipboard_append(content)
        self.status_var.set("日志已复制到剪贴板")

    def _clear_logs(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _show_history_dialog(self) -> None:
        win = tk.Toplevel(self)
        win.title("传输历史记录")
        win.geometry("820x420")
        win.minsize(640, 320)
        win.transient(self)

        cols = ("time", "direction", "host", "local", "remote", "status")
        tree_frame = ttk.Frame(win, padding=(10, 10, 10, 6))
        tree_frame.pack(fill=tk.BOTH, expand=True)

        tree = ttk.Treeview(tree_frame, columns=cols, show="headings", selectmode="extended")
        headers = {
            "time": ("时间", 135),
            "direction": ("方向", 55),
            "host": ("主机", 120),
            "local": ("本地路径", 190),
            "remote": ("远程路径", 190),
            "status": ("状态", 70),
        }
        for col, (title, width) in headers.items():
            tree.heading(col, text=title)
            tree.column(col, width=width, anchor=tk.W)

        y_scroll = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=y_scroll.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        y_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        row_to_index: dict[str, int] = {}
        count_var = tk.StringVar()

        def refresh_rows() -> None:
            tree.delete(*tree.get_children())
            row_to_index.clear()
            total = len(self.config_data.history)
            for idx in range(total - 1, -1, -1):
                entry = self.config_data.history[idx]
                item_id = tree.insert(
                    "",
                    tk.END,
                    values=(
                        entry.timestamp,
                        entry.direction,
                        entry.host,
                        entry.local_path,
                        entry.remote_path,
                        entry.status,
                    ),
                )
                row_to_index[item_id] = idx
            count_var.set(f"共 {total} 条记录（支持 Ctrl / Shift 多选）")

        def delete_selected() -> None:
            selected_ids = tree.selection()
            if not selected_ids:
                messagebox.showinfo("提示", "请先选择要清空的历史记录。", parent=win)
                return
            if not messagebox.askyesno(
                "确认删除",
                f"确定清空选中的 {len(selected_ids)} 条传输历史记录吗？",
                parent=win,
            ):
                return
            indices = {row_to_index[iid] for iid in selected_ids if iid in row_to_index}
            self.config_data = self.store.delete_history_entries(self.config_data, indices)
            refresh_rows()

        def clear_all() -> None:
            if not self.config_data.history:
                messagebox.showinfo("提示", "当前暂无传输历史记录。", parent=win)
                return
            if not messagebox.askyesno(
                "确认全部清空",
                "确定清空全部传输历史记录吗？此操作不可恢复。",
                parent=win,
            ):
                return
            self.config_data = self.store.clear_history(self.config_data)
            refresh_rows()

        btn_bar = ttk.Frame(win, padding=(10, 4, 10, 10))
        btn_bar.pack(fill=tk.X)
        ttk.Label(btn_bar, textvariable=count_var).pack(side=tk.LEFT)
        ttk.Button(btn_bar, text="关闭", command=win.destroy).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btn_bar, text="全部清空", command=clear_all).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btn_bar, text="清空选中", command=delete_selected).pack(side=tk.RIGHT)

        refresh_rows()
