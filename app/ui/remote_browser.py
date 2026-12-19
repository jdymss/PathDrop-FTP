"""远程 FTP 目录树浏览弹窗。"""

from __future__ import annotations

import posixpath
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from typing import Callable, Dict, List

from app.ftp_client import FtpConnectionParams, FtpTransferClient, RemoteEntry, normalize_remote_dir


class RemoteBrowserDialog(tk.Toplevel):
    """可视化浏览远程 FTP 目录树并选择目标上传目录。"""

    def __init__(
        self,
        master: tk.Misc,
        params: FtpConnectionParams,
        initial_dir: str,
        on_select: Callable[[str], None],
    ) -> None:
        super().__init__(master)
        self.title("浏览远程 FTP 目录")
        self.geometry("620x460")
        self.minsize(500, 360)
        self.transient(master)
        self.grab_set()

        self.client = FtpTransferClient(params)
        self.on_select = on_select
        self.current_dir = normalize_remote_dir(initial_dir)
        self.node_paths: Dict[str, str] = {}
        self.loaded_nodes: set[str] = set()

        self._build_ui()
        self._load_root()

    def _build_ui(self) -> None:
        top_bar = ttk.Frame(self, padding=(12, 10, 12, 6))
        top_bar.pack(fill=tk.X)

        ttk.Label(top_bar, text="当前远程目录：").pack(side=tk.LEFT)
        self.path_var = tk.StringVar(value=self.current_dir)
        path_entry = ttk.Entry(top_bar, textvariable=self.path_var)
        path_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))
        path_entry.bind("<Return>", lambda _e: self._jump_to_path())

        ttk.Button(top_bar, text="跳转", command=self._jump_to_path).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(top_bar, text="新建目录", command=self._create_folder).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(top_bar, text="刷新", command=self._load_root).pack(side=tk.LEFT)

        tree_frame = ttk.Frame(self, padding=(12, 4, 12, 6))
        tree_frame.pack(fill=tk.BOTH, expand=True)

        columns = ("type", "size")
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="tree headings")
        self.tree.heading("#0", text="名称")
        self.tree.heading("type", text="类型")
        self.tree.heading("size", text="大小")
        self.tree.column("#0", width=360, anchor=tk.W)
        self.tree.column("type", width=90, anchor=tk.CENTER)
        self.tree.column("size", width=110, anchor=tk.E)

        y_scroll = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=y_scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        y_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewOpen>>", self._on_node_expand)
        self.tree.bind("<<TreeviewSelect>>", self._on_node_select)
        self.tree.bind("<Double-1>", self._on_double_click)

        bottom_bar = ttk.Frame(self, padding=(12, 6, 12, 12))
        bottom_bar.pack(fill=tk.X)

        self.status_var = tk.StringVar(value="正在加载远程目录...")
        ttk.Label(bottom_bar, textvariable=self.status_var).pack(side=tk.LEFT)

        ttk.Button(bottom_bar, text="取消", command=self.destroy).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(bottom_bar, text="选定此目录", command=self._confirm_selection).pack(side=tk.RIGHT)

    def _jump_to_path(self) -> None:
        self.current_dir = normalize_remote_dir(self.path_var.get())
        self.path_var.set(self.current_dir)
        self._load_root()

    def _load_root(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.node_paths.clear()
        self.loaded_nodes.clear()

        root_path = self.current_dir
        root_id = self.tree.insert(
            "",
            tk.END,
            text=root_path,
            values=("目录", "-"),
            open=True,
        )
        self.node_paths[root_id] = root_path
        self._fetch_children_async(root_id, root_path)

    def _fetch_children_async(self, node_id: str, remote_path: str) -> None:
        self.status_var.set(f"正在读取：{remote_path}")

        def worker() -> None:
            try:
                entries = self.client.list_remote_dir(remote_path)
                self.after(0, lambda: self._populate_children(node_id, remote_path, entries))
            except Exception as exc:
                self.after(0, lambda: self._on_fetch_error(str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _populate_children(
        self, node_id: str, remote_path: str, entries: List[RemoteEntry]
    ) -> None:
        if not self.winfo_exists():
            return
        for child in self.tree.get_children(node_id):
            self.tree.delete(child)
        self.loaded_nodes.add(node_id)

        for entry in entries:
            kind = "目录" if entry.is_dir else "文件"
            size_str = "-" if entry.is_dir else self._format_size(entry.size)
            child_id = self.tree.insert(
                node_id,
                tk.END,
                text=entry.name,
                values=(kind, size_str),
            )
            self.node_paths[child_id] = entry.full_path
            if entry.is_dir:
                # 插入占位节点以显示展开箭头
                self.tree.insert(child_id, tk.END, text="加载中...", values=("", ""))

        self.status_var.set(f"已加载：{remote_path}（共 {len(entries)} 项）")

    def _on_fetch_error(self, message: str) -> None:
        if not self.winfo_exists():
            return
        self.status_var.set("读取目录失败")
        messagebox.showerror("读取远程目录失败", message, parent=self)

    def _on_node_expand(self, _event: tk.Event) -> None:
        selected = self.tree.focus()
        if not selected or selected in self.loaded_nodes:
            return
        remote_path = self.node_paths.get(selected)
        if remote_path:
            self._fetch_children_async(selected, remote_path)

    def _on_node_select(self, _event: tk.Event) -> None:
        selected = self.tree.focus()
        if not selected:
            return
        values = self.tree.item(selected, "values")
        remote_path = self.node_paths.get(selected, "/")
        if values and values[0] == "目录":
            self.current_dir = remote_path
        else:
            self.current_dir = posixpath.dirname(remote_path) or "/"
        self.path_var.set(self.current_dir)

    def _on_double_click(self, _event: tk.Event) -> None:
        selected = self.tree.focus()
        if not selected:
            return
        values = self.tree.item(selected, "values")
        if values and values[0] == "目录":
            self.current_dir = self.node_paths.get(selected, "/")
            self.path_var.set(self.current_dir)
            self._load_root()

    def _create_folder(self) -> None:
        base_dir = normalize_remote_dir(self.path_var.get())
        folder_name = simpledialog.askstring(
            "新建远程目录",
            f"将在 {base_dir} 下创建目录，请输入新目录名称：",
            parent=self,
        )
        if not folder_name:
            return
        target_dir = posixpath.join(base_dir, folder_name.strip().strip("/"))
        self.status_var.set(f"正在创建目录：{target_dir}")

        def worker() -> None:
            try:
                created = self.client.create_remote_dir(target_dir)
                self.after(0, lambda: self._on_folder_created(created))
            except Exception as exc:
                self.after(0, lambda: self._on_fetch_error(str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_folder_created(self, created_dir: str) -> None:
        if not self.winfo_exists():
            return
        self.current_dir = created_dir
        self.path_var.set(created_dir)
        self._load_root()

    def _confirm_selection(self) -> None:
        selected_dir = normalize_remote_dir(self.path_var.get())
        self.on_select(selected_dir)
        self.destroy()

    @staticmethod
    def _format_size(size: int) -> str:
        if size < 1024:
            return f"{size} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        if size < 1024 * 1024 * 1024:
            return f"{size / (1024 * 1024):.1f} MB"
        return f"{size / (1024 * 1024 * 1024):.2f} GB"
