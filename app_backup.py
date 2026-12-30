from __future__ import annotations

import ctypes
from datetime import date, datetime
import json
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any
import webbrowser

from article_client import fetch_article_summary
from tracking_client import SelectionTracker, TrackingPick, TrackingReport
from news_client import NewsItem, fetch_all
from paths import DATA_DIR, RESOURCE_DIR
from premarket_client import PremarketQuote, fetch_board
from screening_client import STRATEGIES
from stock_client import StockQuote, fetch_stock, fetch_stocks


BASE_DIR = RESOURCE_DIR
CONFIG_PATH = RESOURCE_DIR / "config.json"
WATCHLIST_PATH = DATA_DIR / "watchlist.json"
SECTOR_VIEWS = {"昨日ETF": "昨日跟踪", "今日板块": "今日候选", "历史统计": "历史统计"}
MINI_KEY_COLOR = "#010203"


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as file:
        config = json.load(file)

    refresh_minutes = config.get("refresh_minutes", 10)
    timeout = config.get("request_timeout_seconds", 20)
    quote_refresh_seconds = config.get("quote_refresh_seconds", 1)
    limit = config.get("max_items_per_category", 40)
    if not isinstance(refresh_minutes, (int, float)) or not 1 <= refresh_minutes <= 1440:
        raise ValueError("refresh_minutes 必须是 1 到 1440 之间的数字")
    if not isinstance(timeout, int) or not 5 <= timeout <= 120:
        raise ValueError("request_timeout_seconds 必须是 5 到 120 之间的整数")
    if not isinstance(quote_refresh_seconds, int) or not 1 <= quote_refresh_seconds <= 300:
        raise ValueError("quote_refresh_seconds 必须是 1 到 300 之间的整数")
    if not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("max_items_per_category 必须是 1 到 100 之间的整数")

    feeds = config.get("feeds")
    if not isinstance(feeds, list) or not feeds:
        raise ValueError("feeds 至少需要配置一个新闻分类")
    categories: set[str] = set()
    for feed in feeds:
        if not isinstance(feed, dict):
            raise ValueError("每个新闻分类都必须是 JSON 对象")
        category = str(feed.get("category", "")).strip()
        if not category or category in categories:
            raise ValueError("新闻分类名称不能为空或重复")
        if not str(feed.get("url", "")).strip() and not str(feed.get("query", "")).strip():
            raise ValueError(f"分类“{category}”必须配置 query 或 url")
        categories.add(category)

    config["refresh_minutes"] = refresh_minutes
    config["request_timeout_seconds"] = timeout
    config["quote_refresh_seconds"] = quote_refresh_seconds
    config["max_items_per_category"] = limit
    return config


def format_price(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.3f}".rstrip("0").rstrip(".")


def format_percent(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "—"
    return f"{value:+.2f}%" if signed else f"{value:.2f}%"


def format_large_number(value: float | None) -> str:
    if value is None:
        return "—"
    absolute = abs(value)
    if absolute >= 1_0000_0000_0000:
        return f"{value / 1_0000_0000_0000:.2f} 万亿"
    if absolute >= 1_0000_0000:
        return f"{value / 1_0000_0000:.2f} 亿"
    if absolute >= 1_0000:
        return f"{value / 1_0000:.2f} 万"
    return f"{value:.0f}"


class NewsApp(tk.Tk):
    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__()
        self.config_data = config
        self.feeds = config["feeds"]
        self.feed_categories = [str(feed["category"]) for feed in self.feeds]
        self.search_category = "搜索结果"
        self.categories = self.feed_categories + [self.search_category]
        self.active_search_query = ""
        self.search_requested = False
        self.news: dict[str, list[NewsItem]] = {category: [] for category in self.categories}
        self.trees: dict[str, ttk.Treeview] = {}
        self.category_tabs: dict[str, tk.Frame] = {}
        self.current_item: NewsItem | None = None
        self.summary_cache: dict[str, str] = {}
        self.summary_errors: dict[str, str] = {}
        self.pending_summaries: set[str] = set()
        self.current_stock: StockQuote | None = None
        self.current_premarket: PremarketQuote | None = None
        self.premarket_sectors: list[PremarketQuote] = []
        self.premarket_companies: list[PremarketQuote] = []
        self.premarket_refreshing = False
        self.next_premarket_refresh_at: float | None = None
        self.screening_results: dict[tuple[str, str], TrackingReport] = {}
        self.current_screening: TrackingPick | None = None
        self.selection_tracker = SelectionTracker()
        self.sector_results: dict[str, TrackingReport] = {}
        self.current_sector_pick: TrackingPick | None = None
        self.sector_running = False
        self.sector_quote_running = False
        self.next_sector_quote_at: float | None = None
        self.screening_running = False
        self.screening_quote_running = False
        self.next_screening_quote_at: float | None = None
        self.stocks: dict[str, StockQuote] = {}
        self.mini_window: tk.Toplevel | None = None
        self.mini_tree: ttk.Treeview | None = None
        self.mini_drag_offset = (0, 0)
        self.mini_opacity_bar: tk.Frame | None = None
        self.mini_opacity_var: tk.DoubleVar | None = None
        self.mini_vopacity: tk.Scale | None = None
        self.mini_header: tk.Frame | None = None
        self.mini_index_label: tk.Label | None = None
        self.mini_title_label: tk.Label | None = None
        self.mini_hide_button: tk.Button | None = None
        self.mini_restore_button: tk.Button | None = None
        self.mini_hidden = False
        self.mini_hidden_height = 0
        self.mini_index_quote: StockQuote | None = None
        self.mini_index_inflight = False
        self.mini_index_fetched_at = 0.0
        self.mini_base_height = 0
        self.mini_selected = ""
        self.watchlist_path = WATCHLIST_PATH
        self.watchlist, self.watchlist_error = self._load_watchlist()
        self.stock_refreshing = False
        self.stock_adding = False
        self.quote_refresh_seconds = config["quote_refresh_seconds"]
        self.stock_refresh_started_at = 0.0
        self.next_stock_refresh_at: float | None = None
        self.stock_technical_updated_at = 0.0
        self.refreshing = False
        self.closed = False
        self.next_refresh_at: float | None = None

        self.title("全球要闻")
        self.geometry("1180x760")
        self.minsize(900, 580)
        self.configure(bg="#f1f5f9")
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._configure_styles()
        self._build_ui()
        self.after(150, self.start_refresh)
        self.after(300, self.start_stock_refresh)
        self.after(500, self.start_premarket_refresh)
        self.after(500, self._tick)

    def _load_watchlist(self) -> tuple[list[str], str]:
        if not self.watchlist_path.exists():
            return [], ""
        try:
            data = json.loads(self.watchlist_path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("自选股票文件格式不正确")
            secids = list(dict.fromkeys(item for item in data if isinstance(item, str) and "." in item))
            return secids[:50], ""
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return [], str(exc)

    def _save_watchlist(self) -> str:
        try:
            temporary_path = self.watchlist_path.with_suffix(".tmp")
            temporary_path.write_text(json.dumps(self.watchlist, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary_path.replace(self.watchlist_path)
            return ""
        except OSError as exc:
            return str(exc)

    def _configure_styles(self) -> None:
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure(
            "News.Treeview",
            font=("Microsoft YaHei UI", 10),
            rowheight=34,
            background="#ffffff",
            fieldbackground="#ffffff",
            borderwidth=0,
        )
        style.configure(
            "News.Treeview.Heading",
            font=("Microsoft YaHei UI", 10, "bold"),
            padding=(8, 9),
        )
        style.map(
            "News.Treeview",
            background=[("selected", "#dbeafe")],
            foreground=[("selected", "#0f172a")],
        )
        style.configure(
            "Compact.Treeview",
            font=("Microsoft YaHei UI", 9),
            rowheight=17,
            background="#ffffff",
            fieldbackground="#ffffff",
            borderwidth=0,
        )
        style.configure(
            "Compact.Treeview.Heading",
            font=("Microsoft YaHei UI", 9, "bold"),
            padding=(5, 2),
        )
        style.map(
            "Compact.Treeview",
            background=[("selected", "#dbeafe")],
            foreground=[("selected", "#0f172a")],
        )
        style.configure("TNotebook", background="#f1f5f9", borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            font=("Microsoft YaHei UI", 11, "bold"),
            padding=(24, 10),
        )

    def _build_ui(self) -> None:
        header = tk.Frame(self, bg="#0f172a", height=92)
        header.pack(fill="x")
        header.pack_propagate(False)

        title_group = tk.Frame(header, bg="#0f172a")
        title_group.pack(side="left", padx=24, pady=15)
        tk.Label(
            title_group,
            text="全球要闻",
            font=("Microsoft YaHei UI", 20, "bold"),
            fg="#f8fafc",
            bg="#0f172a",
        ).pack(anchor="w")
        tk.Label(
            title_group,
            text="经济 · 军事 · 金融　公开新闻源自动聚合",
            font=("Microsoft YaHei UI", 9),
            fg="#94a3b8",
            bg="#0f172a",
        ).pack(anchor="w", pady=(4, 0))

        self.refresh_button = tk.Button(
            header,
            text="立即刷新",
            command=self.start_refresh,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#ffffff",
            bg="#2563eb",
            activeforeground="#ffffff",
            activebackground="#1d4ed8",
            disabledforeground="#cbd5e1",
            relief="flat",
            cursor="hand2",
            padx=20,
            pady=9,
        )
        self.refresh_button.pack(side="right", padx=24, pady=24)

        toolbar = tk.Frame(self, bg="#f8fafc", padx=20, pady=9)
        toolbar.pack(fill="x")
        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            toolbar,
            text="自动刷新",
            variable=self.auto_var,
            command=self._toggle_auto,
            font=("Microsoft YaHei UI", 9),
            fg="#334155",
            bg="#f8fafc",
            activebackground="#f8fafc",
            activeforeground="#334155",
            selectcolor="#ffffff",
        ).pack(side="left")
        tk.Label(
            toolbar,
            text=f"每 {self.config_data['refresh_minutes']:g} 分钟更新",
            font=("Microsoft YaHei UI", 9),
            fg="#64748b",
            bg="#f8fafc",
        ).pack(side="left", padx=(4, 20))
        self.last_update_var = tk.StringVar(value="尚未更新")
        tk.Label(
            toolbar,
            textvariable=self.last_update_var,
            font=("Microsoft YaHei UI", 9),
            fg="#64748b",
            bg="#f8fafc",
        ).pack(side="left")

        self.search_button = tk.Button(
            toolbar,
            text="搜索",
            command=self.start_search,
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#ffffff",
            bg="#2563eb",
            activeforeground="#ffffff",
            activebackground="#1d4ed8",
            disabledforeground="#cbd5e1",
            relief="flat",
            cursor="hand2",
            padx=14,
            pady=4,
        )
        self.search_button.pack(side="right", padx=(8, 0))
        self.search_var = tk.StringVar()
        self.search_entry = tk.Entry(
            toolbar,
            textvariable=self.search_var,
            width=24,
            font=("Microsoft YaHei UI", 10),
            fg="#0f172a",
            bg="#ffffff",
            insertbackground="#0f172a",
            relief="solid",
            bd=1,
        )
        self.search_entry.pack(side="right", ipady=4)
        self.search_entry.bind("<Return>", lambda _event: self.start_search())
        tk.Label(
            toolbar,
            text="搜索新闻",
            font=("Microsoft YaHei UI", 9),
            fg="#475569",
            bg="#f8fafc",
        ).pack(side="right", padx=(0, 8))
        self.bind("<Control-f>", lambda _event: self.search_entry.focus_set())

        self.status_var = tk.StringVar(value="准备首次抓取…")
        self.countdown_var = tk.StringVar(value="")
        status_bar = tk.Frame(self, bg="#e2e8f0", padx=18, pady=8)
        status_bar.pack(side="bottom", fill="x")
        tk.Label(
            status_bar,
            textvariable=self.status_var,
            font=("Microsoft YaHei UI", 9),
            fg="#475569",
            bg="#e2e8f0",
            anchor="w",
        ).pack(side="left", fill="x", expand=True)
        tk.Label(
            status_bar,
            textvariable=self.countdown_var,
            font=("Microsoft YaHei UI", 9),
            fg="#475569",
            bg="#e2e8f0",
        ).pack(side="right")

        content = ttk.Panedwindow(self, orient="vertical")
        content.pack(fill="both", expand=True, padx=16, pady=(12, 10))
        self.content = content

        list_panel = tk.Frame(content, bg="#ffffff")
        self.notebook = ttk.Notebook(list_panel)
        self.notebook.pack(fill="both", expand=True)
        self.news_tab = tk.Frame(self.notebook, bg="#ffffff")
        self.notebook.add(self.news_tab, text="资讯")
        self.news_notebook = ttk.Notebook(self.news_tab)
        self.news_notebook.pack(fill="both", expand=True)
        for category in self.categories:
            self._create_category_tab(category)
        self._create_stock_tab()
        self.news_notebook.insert("end", self.category_tabs[self.search_category])
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self.news_notebook.bind("<<NotebookTabChanged>>", self._on_news_subtab_changed)
        content.add(list_panel, weight=4)

        detail_panel = tk.Frame(content, bg="#ffffff", padx=20, pady=14)
        content.add(detail_panel, weight=2)
        self.detail_panel = detail_panel
        self.detail_title = tk.Label(
            detail_panel,
            text="选择一条新闻查看详情",
            font=("Microsoft YaHei UI", 13, "bold"),
            fg="#0f172a",
            bg="#ffffff",
            justify="left",
            anchor="w",
            wraplength=1000,
        )
        self.detail_title.pack(fill="x")
        self.detail_title.bind(
            "<Configure>",
            lambda event: self.detail_title.configure(wraplength=max(event.width - 8, 300)),
        )
        self.detail_meta = tk.Label(
            detail_panel,
            text="",
            font=("Microsoft YaHei UI", 9),
            fg="#64748b",
            bg="#ffffff",
            anchor="w",
            justify="left",
        )
        self.detail_meta.pack(fill="x", pady=(6, 8))
        self.detail_section_label = tk.Label(
            detail_panel,
            text="内容梗概（自动提取正文，完整信息以原文为准）",
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#475569",
            bg="#ffffff",
            anchor="w",
        )
        self.detail_section_label.pack(fill="x", pady=(0, 6))
        self.summary = tk.Text(
            detail_panel,
            height=5,
            wrap="word",
            font=("Microsoft YaHei UI", 10),
            fg="#334155",
            bg="#f8fafc",
            relief="flat",
            padx=12,
            pady=10,
            cursor="arrow",
        )
        self.summary.pack(fill="both", expand=True)
        self.summary.insert("1.0", "新闻摘要会显示在这里。双击列表中的新闻可直接打开原文。")
        self.summary.configure(state="disabled")

        detail_actions = tk.Frame(detail_panel, bg="#ffffff")
        detail_actions.pack(fill="x", pady=(10, 0))
        self.open_button = tk.Button(
            detail_actions,
            text="打开原文",
            command=self.open_current,
            state="disabled",
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#ffffff",
            bg="#2563eb",
            activeforeground="#ffffff",
            activebackground="#1d4ed8",
            disabledforeground="#94a3b8",
            relief="flat",
            cursor="hand2",
            padx=16,
            pady=6,
        )
        self.open_button.pack(side="left")
        self.copy_button = tk.Button(
            detail_actions,
            text="复制链接",
            command=self.copy_current_link,
            state="disabled",
            font=("Microsoft YaHei UI", 9),
            fg="#334155",
            bg="#e2e8f0",
            activebackground="#cbd5e1",
            disabledforeground="#94a3b8",
            relief="flat",
            cursor="hand2",
            padx=16,
            pady=6,
        )
        self.copy_button.pack(side="left", padx=(8, 0))

    def _create_category_tab(self, category: str) -> None:
        tab = tk.Frame(self.news_notebook, bg="#ffffff")
        self.category_tabs[category] = tab
        self.news_notebook.add(tab, text=f"{category}　0")
        tree = ttk.Treeview(
            tab,
            columns=("published", "source", "title"),
            show="headings",
            selectmode="browse",
            style="News.Treeview",
        )
        tree.heading("published", text="发布时间")
        tree.heading("source", text="来源")
        tree.heading("title", text="标题")
        tree.column("published", width=135, minwidth=115, stretch=False, anchor="center")
        tree.column("source", width=150, minwidth=90, stretch=False, anchor="w")
        tree.column("title", width=760, minwidth=350, stretch=True, anchor="w")
        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        tree.tag_configure("alternate", background="#f8fafc")
        tree.bind("<<TreeviewSelect>>", lambda _event, name=category: self._on_select(name))
        tree.bind("<Double-1>", lambda _event, name=category: self.open_selected(name))
        tree.bind("<Return>", lambda _event, name=category: self.open_selected(name))
        self.trees[category] = tree

    def _create_stock_tab(self) -> None:
        tab = tk.Frame(self.notebook, bg="#ffffff")
        self.stock_tab = tab
        self.notebook.add(tab, text="投资")
        self.stock_subnotebook = ttk.Notebook(tab)
        self.stock_subnotebook.pack(fill="both", expand=True)
        watchlist_tab = tk.Frame(self.stock_subnotebook, bg="#ffffff")
        premarket_tab = tk.Frame(self.stock_subnotebook, bg="#ffffff")
        screener_tab = tk.Frame(self.stock_subnotebook, bg="#ffffff")
        sector_tab = tk.Frame(self.stock_subnotebook, bg="#ffffff")
        self.stock_subnotebook.add(watchlist_tab, text="自选股票")
        self.stock_subnotebook.add(premarket_tab, text="美股盘前")
        self.stock_subnotebook.add(screener_tab, text="选股")
        self.stock_subnotebook.add(sector_tab, text="板块")
        self.stock_subnotebook.bind("<<NotebookTabChanged>>", self._on_stock_subtab_changed)
        controls = tk.Frame(watchlist_tab, bg="#f8fafc", padx=12, pady=10)
        controls.pack(fill="x")
        tk.Label(
            controls,
            text="股票代码",
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#334155",
            bg="#f8fafc",
        ).pack(side="left")
        self.stock_symbol_var = tk.StringVar()
        self.stock_entry = tk.Entry(
            controls,
            textvariable=self.stock_symbol_var,
            width=18,
            font=("Microsoft YaHei UI", 10),
            relief="solid",
            bd=1,
        )
        self.stock_entry.pack(side="left", padx=(8, 8), ipady=3)
        self.stock_entry.bind("<Return>", lambda _event: self.add_stock())
        self.add_stock_button = tk.Button(
            controls,
            text="添加",
            command=self.add_stock,
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#ffffff",
            bg="#2563eb",
            activeforeground="#ffffff",
            activebackground="#1d4ed8",
            relief="flat",
            cursor="hand2",
            padx=14,
            pady=4,
        )
        self.add_stock_button.pack(side="left")
        self.delete_stock_button = tk.Button(
            controls,
            text="删除选中",
            command=self.delete_selected_stock,
            state="disabled",
            font=("Microsoft YaHei UI", 9),
            fg="#b91c1c",
            bg="#fee2e2",
            activebackground="#fecaca",
            disabledforeground="#94a3b8",
            relief="flat",
            cursor="hand2",
            padx=12,
            pady=4,
        )
        self.delete_stock_button.pack(side="left", padx=(8, 0))
        self.refresh_stock_button = tk.Button(
            controls,
            text="刷新行情",
            command=self.start_stock_refresh,
            font=("Microsoft YaHei UI", 9),
            fg="#334155",
            bg="#e2e8f0",
            activebackground="#cbd5e1",
            disabledforeground="#94a3b8",
            relief="flat",
            cursor="hand2",
            padx=12,
            pady=4,
        )
        self.refresh_stock_button.pack(side="left", padx=(8, 0))
        tk.Button(
            controls,
            text="摸鱼模式",
            command=self.enter_mini_mode,
            font=("Microsoft YaHei UI", 9),
            fg="#334155",
            bg="#e2e8f0",
            activebackground="#cbd5e1",
            relief="flat",
            cursor="hand2",
            padx=12,
            pady=4,
        ).pack(side="left", padx=(8, 0))
        tk.Label(
            controls,
            text="秒/次",
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#f8fafc",
        ).pack(side="right", padx=(4, 0))
        self.quote_interval_var = tk.StringVar(value=str(self.quote_refresh_seconds))
        quote_interval = ttk.Combobox(
            controls,
            textvariable=self.quote_interval_var,
            values=(1, 3, 5, 10, 30, 60),
            state="readonly",
            width=4,
            font=("Microsoft YaHei UI", 9),
        )
        quote_interval.pack(side="right")
        quote_interval.bind("<<ComboboxSelected>>", self._update_quote_interval)
        tk.Label(
            controls,
            text="行情刷新",
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#f8fafc",
        ).pack(side="right", padx=(0, 5))
        tk.Label(
            controls,
            text="A股 600519　港股 00700　美股 AAPL",
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#f8fafc",
        ).pack(side="right")

        initial_status = self.watchlist_error or f"行情每 {self.quote_refresh_seconds} 秒更新；技术指标每 10 分钟更新。数据来源：东方财富/腾讯，可能有延迟。"
        self.stock_status_var = tk.StringVar(value=initial_status)
        tk.Label(
            watchlist_tab,
            textvariable=self.stock_status_var,
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#ffffff",
            anchor="w",
            padx=12,
            pady=5,
        ).pack(fill="x")

        tree_frame = tk.Frame(watchlist_tab, bg="#ffffff")
        tree_frame.pack(fill="both", expand=True)
        columns = (
            "symbol", "name", "price", "change_percent", "open", "high", "low",
            "pe", "pb", "ma5", "ma20", "rsi14", "macd_hist",
        )
        headings = {
            "symbol": "代码", "name": "名称", "price": "最新价", "change_percent": "涨跌幅",
            "open": "今开", "high": "最高", "low": "最低", "pe": "市盈率", "pb": "市净率",
            "ma5": "MA5", "ma20": "MA20", "rsi14": "RSI14", "macd_hist": "MACD柱",
        }
        self.stock_tree = ttk.Treeview(
            tree_frame,
            columns=columns,
            show="headings",
            selectmode="browse",
            style="News.Treeview",
        )
        for column in columns:
            self.stock_tree.heading(column, text=headings[column])
            width = 110 if column == "name" else 85
            self.stock_tree.column(column, width=width, minwidth=70, stretch=False, anchor="center")
        vertical_scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.stock_tree.yview)
        horizontal_scrollbar = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.stock_tree.xview)
        self.stock_tree.configure(yscrollcommand=vertical_scrollbar.set, xscrollcommand=horizontal_scrollbar.set)
        self.stock_tree.grid(row=0, column=0, sticky="nsew")
        vertical_scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.stock_tree.tag_configure("up", foreground="#dc2626")
        self.stock_tree.tag_configure("down", foreground="#15803d")
        self.stock_tree.bind("<<TreeviewSelect>>", self._on_stock_select)
        self.stock_tree.bind("<Double-1>", self.open_selected_stock)
        self.stock_tree.bind("<Delete>", lambda _event: self.delete_selected_stock())
        self._create_premarket_tab(premarket_tab)
        self._create_screening_tab(screener_tab)
        self._create_sector_tab(sector_tab)

    def _create_screening_tab(self, parent: tk.Frame) -> None:
        controls = tk.Frame(parent, bg="#f8fafc", padx=12, pady=10)
        controls.pack(fill="x")
        tk.Label(
            controls,
            text="选股方法",
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#334155",
            bg="#f8fafc",
        ).pack(side="left")
        self.screening_method_var = tk.StringVar(value="尾盘选股")
        method_box = ttk.Combobox(
            controls,
            textvariable=self.screening_method_var,
            values=tuple(STRATEGIES),
            state="readonly",
            width=14,
            font=("Microsoft YaHei UI", 10),
        )
        method_box.pack(side="left", padx=8)
        method_box.bind("<<ComboboxSelected>>", self._on_screening_method_changed)
        self.screening_view_var = tk.StringVar(value="昨日跟踪")
        view_box = ttk.Combobox(
            controls,
            textvariable=self.screening_view_var,
            values=("昨日跟踪", "今日候选", "历史统计"),
            state="readonly",
            width=10,
            font=("Microsoft YaHei UI", 9),
        )
        view_box.pack(side="left", padx=(0, 8))
        view_box.bind("<<ComboboxSelected>>", self._on_screening_view_changed)
        self.screening_button = tk.Button(
            controls,
            text="开始选股",
            command=self.start_screening,
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#ffffff",
            bg="#2563eb",
            activeforeground="#ffffff",
            activebackground="#1d4ed8",
            disabledforeground="#94a3b8",
            relief="flat",
            cursor="hand2",
            padx=14,
            pady=4,
        )
        self.screening_button.pack(side="left")
        self.screening_show_reasons_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            controls,
            text="评分依据",
            variable=self.screening_show_reasons_var,
            command=self._toggle_screening_reasons,
            font=("Microsoft YaHei UI", 8),
            fg="#475569",
            bg="#f8fafc",
            activebackground="#f8fafc",
            selectcolor="#ffffff",
        ).pack(side="left", padx=(10, 0))
        tk.Button(
            controls,
            text="实现细节",
            command=self._show_strategy_details,
            font=("Microsoft YaHei UI", 8),
            fg="#334155",
            bg="#e2e8f0",
            activebackground="#cbd5e1",
            relief="flat",
            cursor="hand2",
            padx=10,
            pady=3,
        ).pack(side="left", padx=(6, 0))
        self.screening_status_var = tk.StringVar(value="每种方法每天首次运行时保存 5 只；当天重复运行不改变名单。")
        tk.Label(
            controls,
            textvariable=self.screening_status_var,
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#f8fafc",
        ).pack(side="right")
        self.screening_description_var = tk.StringVar(value=STRATEGIES["尾盘选股"] + " 从今天起每日真实记录，不回补历史；满 20 个交易日后形成统计。")
        tk.Label(
            parent,
            textvariable=self.screening_description_var,
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#ffffff",
            anchor="w",
            justify="left",
            padx=12,
            pady=6,
            wraplength=1050,
        ).pack(fill="x")

        self.screening_summary_var = tk.StringVar(value="已记录 0/20 个交易日；从今天开始累计，不回补历史")
        tk.Label(
            parent,
            textvariable=self.screening_summary_var,
            font=("Microsoft YaHei UI", 11, "bold"),
            fg="#1d4ed8",
            bg="#ffffff",
            anchor="w",
            padx=12,
            pady=5,
        ).pack(fill="x")
        columns = ("rank", "symbol", "name", "baseline", "previous_close", "open", "current", "daily_change", "open_return", "return", "result", "reasons")
        headings = ("排名", "代码", "名称", "基准价", "昨收", "今开", "当前价", "当日涨幅", "开盘收益", "选股收益", "验证", "主要评分依据（可折叠）")
        widths = (45, 70, 90, 75, 70, 70, 70, 80, 80, 80, 60, 260)
        self.screening_tree = ttk.Treeview(parent, columns=columns, show="headings", selectmode="browse", style="News.Treeview")
        self.screening_tree.configure(displaycolumns=tuple(column for column in columns if column != "reasons"))
        for column, heading, width in zip(columns, headings, widths):
            self.screening_tree.heading(column, text=heading)
            self.screening_tree.column(
                column,
                width=width,
                minwidth=45,
                stretch=column == "reasons",
                anchor="w" if column in {"name", "reasons"} else "center",
            )
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=self.screening_tree.yview)
        self.screening_tree.configure(yscrollcommand=scrollbar.set)
        self.screening_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.screening_tree.tag_configure("up", foreground="#dc2626")
        self.screening_tree.tag_configure("down", foreground="#15803d")
        self.screening_tree.bind("<<TreeviewSelect>>", self._on_screening_select)
        self.screening_tree.bind("<Double-1>", self.open_selected_screening)

    def _show_strategy_details(self, method: str | None = None) -> None:
        method = method or self.screening_method_var.get()
        existing = getattr(self, "strategy_details_window", None)
        if existing and existing.winfo_exists():
            existing.destroy()
        try:
            with (BASE_DIR / "strategy_details.json").open("r", encoding="utf-8") as file:
                details = json.load(file)
            method_details = details["methods"][method]
        except (OSError, KeyError, json.JSONDecodeError) as exc:
            messagebox.showerror("无法打开实现细节", str(exc), parent=self)
            return

        window = tk.Toplevel(self)
        self.strategy_details_window = window
        window.title(f"{method} · 实现细节")
        window.geometry("840x680")
        window.minsize(680, 480)
        window.configure(bg="#f8fafc")
        tk.Label(
            window,
            text=f"{method} · 算法实现细节",
            font=("Microsoft YaHei UI", 16, "bold"),
            fg="#0f172a",
            bg="#f8fafc",
            anchor="w",
        ).pack(fill="x", padx=20, pady=(16, 2))
        tk.Label(
            window,
            text=f"版本 {details['version']}　更新日期 {details['updated']}　说明对应本地当前实现",
            font=("Microsoft YaHei UI", 9),
            fg="#64748b",
            bg="#f8fafc",
            anchor="w",
        ).pack(fill="x", padx=20, pady=(0, 10))

        body = tk.Frame(window, bg="#ffffff")
        body.pack(fill="both", expand=True, padx=16, pady=(0, 12))
        text = tk.Text(
            body,
            wrap="word",
            font=("Microsoft YaHei UI", 10),
            fg="#334155",
            bg="#ffffff",
            relief="flat",
            padx=16,
            pady=14,
            spacing1=3,
            spacing3=8,
        )
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scrollbar.set)
        text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        text.tag_configure("heading", font=("Microsoft YaHei UI", 11, "bold"), foreground="#1d4ed8")
        text.tag_configure("summary", font=("Microsoft YaHei UI", 10, "bold"), foreground="#0f172a")

        text.insert("end", "方法概述\n", "heading")
        text.insert("end", method_details["summary"] + "\n\n", "summary")
        sections = (
            ("candidate_pool", "1. 候选股票池"),
            ("filters", "2. 初筛条件"),
            ("indicators", "3. 指标与公式"),
            ("scoring", "4. 评分规则"),
        )
        for key, title in sections:
            text.insert("end", title + "\n", "heading")
            for entry in method_details[key]:
                text.insert("end", f"• {entry}\n")
            text.insert("end", "\n")
        text.insert("end", "5. 最终排序\n", "heading")
        text.insert("end", method_details["ranking"] + "\n\n")
        text.insert("end", "6. 锁定、次日跟踪与统计\n", "heading")
        for entry in details["common_tracking"]:
            text.insert("end", f"• {entry}\n")
        text.insert("end", "\n7. 对应本地代码\n", "heading")
        text.insert("end", "、".join(method_details["source_files"]) + "\n")
        text.configure(state="disabled")
        tk.Button(
            window,
            text="关闭",
            command=window.destroy,
            font=("Microsoft YaHei UI", 9),
            padx=20,
            pady=6,
        ).pack(pady=(0, 12))

    def _toggle_screening_reasons(self) -> None:
        columns = tuple(self.screening_tree.cget("columns"))
        display = columns if self.screening_show_reasons_var.get() else tuple(column for column in columns if column != "reasons")
        self.screening_tree.configure(displaycolumns=display)

    def _screening_key(self) -> tuple[str, str]:
        return self.screening_method_var.get(), self.screening_view_var.get()

    def _on_screening_view_changed(self, _event: tk.Event | None = None) -> None:
        self.current_screening = None
        self._render_screening()
        self.start_screening()

    def _on_screening_method_changed(self, _event: tk.Event | None = None) -> None:
        method = self.screening_method_var.get()
        self.current_screening = None
        self.next_screening_quote_at = time.monotonic() + 10 if self._screening_key() in self.screening_results else None
        self.screening_description_var.set(STRATEGIES[method] + " 从今天起每日真实记录，不回补历史；满 20 个交易日后形成统计。")
        self._render_screening()

    def start_screening(self) -> None:
        if self.screening_running:
            return
        method, view = self._screening_key()
        self.screening_running = True
        self.screening_button.configure(state="disabled", text="加载中…")
        self.screening_status_var.set("正在读取真实记录并更新行情；今日候选首次运行时会保存 5 只…")
        thread = threading.Thread(target=self._screening_worker, args=(method, view), daemon=True)
        thread.start()

    def _screening_worker(self, method: str, view: str) -> None:
        try:
            results = self.selection_tracker.get_report(
                method,
                self.config_data["request_timeout_seconds"],
                view=view,
                allow_selection=True,
            )
            error = ""
        except Exception as exc:
            results = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_screening(method, view, results, error))
        except tk.TclError:
            pass

    def _finish_screening(self, method: str, view: str, report: TrackingReport | None, error: str) -> None:
        if self.closed:
            return
        self.screening_running = False
        self.screening_button.configure(state="normal", text="开始选股")
        if error or report is None:
            self.screening_status_var.set(f"加载失败：{error or '没有可用结果'}")
            return
        self.screening_results[(method, view)] = report
        self.next_screening_quote_at = time.monotonic() + 10
        lock_status = "真实记录统计" if view == "历史统计" else "已锁定" if report.picks and report.picks[0].locked else "预览，尚未锁定"
        date_status = " · 今日记录，次日 9:25 后补充今开" if view == "昨日跟踪" and report.target_date == date.today().isoformat() else ""
        self.screening_status_var.set(f"{datetime.now().strftime('%H:%M:%S')} 更新 · {view} · {lock_status}{date_status}；当前价每 10 秒刷新。")
        if self._screening_key() == (method, view):
            self._render_screening()

    def _render_screening(self) -> None:
        method, view = self._screening_key()
        report = self.screening_results.get((method, view))
        is_history = view == "历史统计"
        rows = report.daily_stats if report and is_history else report.picks if report else []
        if report:
            progress = "20 日统计已完成" if report.complete else f"已记录 {report.recorded_days}/20 个交易日"
            self.screening_summary_var.set(
                f"{progress}　｜　次日开盘正式胜率 {report.success_rate:.1f}%　"
                f"成功 {report.wins}　失败 {report.losses}　持平 {report.neutral}　"
                f"已结算样本 {report.total_picks}　｜　{report.period_start} 起"
            )
        else:
            self.screening_summary_var.set("已记录 0/20 个交易日；从今天开始累计，不回补历史")
        previous_selection = self.screening_tree.selection()[0] if self.screening_tree.selection() else "0"
        self.screening_tree.delete(*self.screening_tree.get_children())
        for index, item in enumerate(rows):
            if is_history:
                result = item.average_return
                values = (
                    index + 1, item.day, "5只/日", "—", "—", "—", "—", "—",
                    format_percent(item.average_return), "—",
                    f"{item.wins}胜/{item.losses}负", "",
                )
            else:
                quote = item.current_quote
                result = item.return_percent
                values = (
                    index + 1, quote.symbol, quote.name, format_price(item.baseline_price),
                    format_price(quote.previous_close), format_price(item.open_price), format_price(item.current_price),
                    format_percent(quote.change_percent), format_percent(item.open_return), format_percent(result),
                    "成功" if result is not None and result > 0 else "失败" if result is not None and result < 0 else "持平" if result is not None else "暂无",
                    "；".join(item.selected.reasons),
                )
            tag = "up" if result is not None and result > 0 else "down" if result is not None and result < 0 else "flat"
            self.screening_tree.insert("", "end", iid=str(index), values=values, tags=(tag,))
        if rows and self._is_screening_visible():
            selected_index = int(previous_selection) if previous_selection.isdigit() and int(previous_selection) < len(rows) else 0
            self.screening_tree.selection_set(str(selected_index))
            if is_history:
                self._show_daily_stat(rows[selected_index])
            else:
                self._show_screened(rows[selected_index])
        elif not rows and self._is_screening_visible():
            messages = {
                "今日候选": "点击“开始选股”生成今日预览；14:45～14:55 点击可将 5 只股票正式锁定。",
                "昨日跟踪": "暂无可跟踪的已锁定记录。今日尾盘锁定后，明天早盘即可在这里查看。",
                "历史统计": "暂无已结算记录。正式胜率按次日开盘价计算，满 20 个真实记录日后形成统计。",
            }
            self._show_message(view, messages[view])

    def _is_screening_visible(self) -> bool:
        return (
            self.notebook.index("current") == self.notebook.index(self.stock_tab)
            and self.stock_subnotebook.index("current") == 2
        )

    def _on_screening_select(self, _event: tk.Event | None = None) -> None:
        if not self._is_screening_visible():
            return
        selection = self.screening_tree.selection()
        report = self.screening_results.get(self._screening_key())
        rows = report.daily_stats if report and report.view == "历史统计" else report.picks if report else []
        if selection and int(selection[0]) < len(rows):
            if report.view == "历史统计":
                self._show_daily_stat(rows[int(selection[0])])
            else:
                self._show_screened(rows[int(selection[0])])

    def _show_daily_stat(self, item) -> None:
        self.current_item = None
        self.current_stock = None
        self.current_premarket = None
        self.current_screening = None
        self.detail_section_label.configure(text="每日真实记录统计")
        self.detail_title.configure(text=f"{item.day}　平均次日开盘收益 {format_percent(item.average_return)}")
        self.detail_meta.configure(text=f"成功 {item.wins}　失败 {item.losses}　持平 {item.neutral}　已结算 {item.total}/5")
        self._set_summary("正式成绩按锁定价格到次日开盘价计算。未锁定预览、停牌及缺少行情的数据不计入正式胜率。")
        self.open_button.configure(state="disabled")
        self.copy_button.configure(state="disabled")

    def _show_screened(self, item: TrackingPick) -> None:
        self.current_item = None
        self.current_premarket = None
        self.current_stock = item.current_quote
        self.current_screening = item
        method = self.screening_method_var.get()
        selected = item.selected
        quote = item.current_quote
        result_text = "成功" if item.return_percent is not None and item.return_percent > 0 else "失败" if item.return_percent is not None and item.return_percent < 0 else "持平"
        self.detail_section_label.configure(text="每日选股记录与评分依据（不构成投资建议）")
        self.open_button.configure(state="normal", text="查看行情")
        self.copy_button.configure(state="normal")
        self.detail_title.configure(text=f"{quote.name}（{quote.symbol}）　选股收益 {format_percent(item.return_percent)}（{result_text}）")
        lock_text = "已锁定" if item.locked else "预览未锁定"
        self.detail_meta.configure(text=f"{method}　|　选股日 {item.selection_date}　|　{lock_text}　|　综合评分 {selected.score:.0f}")
        reasons = "\n".join(f"{index}. {reason}" for index, reason in enumerate(selected.reasons, 1))
        content = (
            f"选股时记录价格：{format_price(item.baseline_price)}　　昨收：{format_price(quote.previous_close)}\n"
            f"选股时最高/最低：{format_price(selected.quote.high)} / {format_price(selected.quote.low)}　　换手率：{format_percent(selected.quote.turnover_rate, False)}　　量比：{format_price(selected.quote.volume_ratio)}\n"
            f"次日开盘价：{format_price(item.open_price)}　　开盘涨幅：{format_percent(item.open_return)}\n"
            f"当前价：{format_price(item.current_price)}　　当日涨幅：{format_percent(quote.change_percent)}\n"
            f"选股收益：{format_percent(item.return_percent)}　　实时状态：{result_text}\n\n"
            f"当时主要评分依据：\n{reasons}\n\n"
            f"当时换手率：{format_percent(selected.quote.turnover_rate, False)}　　量比：{format_price(selected.quote.volume_ratio)}　　RSI14：{format_price(selected.quote.rsi14)}\n"
            f"MA5：{format_price(selected.quote.ma5)}　　MA10：{format_price(selected.quote.ma10)}　　MA20：{format_price(selected.quote.ma20)}　　MA60：{format_price(selected.quote.ma60)}\n\n"
            "记录从首次使用之日开始，不回补历史。实时红绿只表示当前价相对基准价的状态；正式胜率按已锁定名单的次日开盘价结算。程序需在次日 9:25 后运行一次以保存开盘价；预览不计入统计。"
        )
        self._set_summary(content)

    def open_selected_screening(self, _event: tk.Event | None = None) -> None:
        self._on_screening_select()
        self.open_current()

    def start_screening_quote_refresh(self) -> None:
        key = self._screening_key()
        report = self.screening_results.get(key)
        if self.screening_quote_running or self.screening_running or self.closed or not report:
            return
        self.screening_quote_running = True
        thread = threading.Thread(target=self._screening_quote_worker, args=(key, report), daemon=True)
        thread.start()

    def _screening_quote_worker(self, key: tuple[str, str], report: TrackingReport) -> None:
        method, view = key
        try:
            updated_report = self.selection_tracker.get_report(
                method,
                self.config_data["request_timeout_seconds"],
                view=view,
                allow_selection=False,
            )
            error = ""
        except Exception as exc:
            updated_report = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_screening_quote_refresh(key, report, updated_report, error))
        except tk.TclError:
            pass

    def _finish_screening_quote_refresh(
        self,
        key: tuple[str, str],
        report: TrackingReport,
        updated_report: TrackingReport | None,
        error: str,
    ) -> None:
        if self.closed:
            return
        self.screening_quote_running = False
        self.next_screening_quote_at = time.monotonic() + 10
        if self.screening_results.get(key) is not report:
            return
        if updated_report is None:
            self.screening_status_var.set(f"当前价暂未更新：{error}")
            return
        self.screening_results[key] = updated_report
        if self._screening_key() == key:
            self._render_screening()
            self.screening_status_var.set(f"当前价更新于 {datetime.now().strftime('%H:%M:%S')}；每 10 秒刷新，当天名单不变。")

    def _create_sector_tab(self, parent: tk.Frame) -> None:
        controls = tk.Frame(parent, bg="#f8fafc", padx=12, pady=10)
        controls.pack(fill="x")
        tk.Label(
            controls,
            text="行业ETF轮动",
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#334155",
            bg="#f8fafc",
        ).pack(side="left")
        self.sector_view_var = tk.StringVar(value="昨日ETF")
        view_box = ttk.Combobox(
            controls,
            textvariable=self.sector_view_var,
            values=tuple(SECTOR_VIEWS),
            state="readonly",
            width=10,
            font=("Microsoft YaHei UI", 9),
        )
        view_box.pack(side="left", padx=8)
        view_box.bind("<<ComboboxSelected>>", self._on_sector_view_changed)
        self.sector_button = tk.Button(
            controls,
            text="计算板块",
            command=self.start_sector,
            font=("Microsoft YaHei UI", 9, "bold"),
            fg="#ffffff",
            bg="#2563eb",
            activeforeground="#ffffff",
            activebackground="#1d4ed8",
            relief="flat",
            cursor="hand2",
            padx=14,
            pady=4,
        )
        self.sector_button.pack(side="left")
        self.sector_show_reasons_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            controls,
            text="评分依据",
            variable=self.sector_show_reasons_var,
            command=self._toggle_sector_reasons,
            font=("Microsoft YaHei UI", 8),
            fg="#475569",
            bg="#f8fafc",
            activebackground="#f8fafc",
            selectcolor="#ffffff",
        ).pack(side="left", padx=8)
        tk.Button(
            controls,
            text="实现细节",
            command=lambda: self._show_strategy_details("板块轮动"),
            font=("Microsoft YaHei UI", 8),
            bg="#e2e8f0",
            relief="flat",
            cursor="hand2",
            padx=10,
            pady=3,
        ).pack(side="left")
        self.sector_status_var = tk.StringVar(value="以9个行业ETF计算轮动强度，记录5个；真实成绩按ETF次日开盘价结算。")
        tk.Label(
            controls,
            textvariable=self.sector_status_var,
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#f8fafc",
        ).pack(side="right")

        self.sector_summary_var = tk.StringVar(value="板块真实记录 0/20；不回补历史")
        tk.Label(
            parent,
            textvariable=self.sector_summary_var,
            font=("Microsoft YaHei UI", 11, "bold"),
            fg="#1d4ed8",
            bg="#ffffff",
            anchor="w",
            padx=12,
            pady=8,
        ).pack(fill="x")
        tk.Label(
            parent,
            text="轮动强度 = 当日30% + 5日25% + 20日15% + 成交量10% + 日内位置10% + 近3日持续性10%（各项按横截面百分位）。",
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#ffffff",
            anchor="w",
            padx=12,
            pady=4,
        ).pack(fill="x")

        columns = ("rank", "symbol", "name", "baseline", "previous_close", "open", "current", "daily_change", "open_return", "return", "result", "reasons")
        headings = ("排名", "ETF代码", "ETF名称", "基准价", "昨收", "今开", "当前价", "当日涨幅", "开盘收益", "选股收益", "验证", "板块与评分依据（可折叠）")
        widths = (45, 75, 120, 75, 70, 70, 70, 80, 80, 80, 60, 260)
        self.sector_tree = ttk.Treeview(parent, columns=columns, show="headings", selectmode="browse", style="News.Treeview")
        self.sector_tree.configure(displaycolumns=tuple(column for column in columns if column != "reasons"))
        for column, heading, width in zip(columns, headings, widths):
            self.sector_tree.heading(column, text=heading)
            self.sector_tree.column(column, width=width, minwidth=45, stretch=column == "reasons", anchor="w" if column in {"name", "reasons"} else "center")
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=self.sector_tree.yview)
        self.sector_tree.configure(yscrollcommand=scrollbar.set)
        self.sector_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.sector_tree.tag_configure("up", foreground="#dc2626")
        self.sector_tree.tag_configure("down", foreground="#15803d")
        self.sector_tree.bind("<<TreeviewSelect>>", self._on_sector_select)
        self.sector_tree.bind("<Double-1>", self.open_selected_sector)

    def _toggle_sector_reasons(self) -> None:
        columns = tuple(self.sector_tree.cget("columns"))
        self.sector_tree.configure(
            displaycolumns=columns if self.sector_show_reasons_var.get() else tuple(column for column in columns if column != "reasons")
        )

    def _on_sector_view_changed(self, _event: tk.Event | None = None) -> None:
        self.current_sector_pick = None
        self._render_sector()
        self.start_sector()

    def start_sector(self) -> None:
        if self.sector_running:
            return
        view = SECTOR_VIEWS[self.sector_view_var.get()]
        self.sector_running = True
        self.sector_button.configure(state="disabled", text="计算中…")
        self.sector_status_var.set("正在读取真实板块记录并更新行业 ETF 行情…")
        thread = threading.Thread(target=self._sector_worker, args=(view,), daemon=True)
        thread.start()

    def _sector_worker(self, view: str) -> None:
        try:
            report = self.selection_tracker.get_report(
                "板块轮动", self.config_data["request_timeout_seconds"], view=view, allow_selection=True
            )
            error = ""
        except Exception as exc:
            report = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_sector(view, report, error))
        except tk.TclError:
            pass

    def _finish_sector(self, view: str, report: TrackingReport | None, error: str) -> None:
        if self.closed:
            return
        self.sector_running = False
        self.sector_button.configure(state="normal", text="计算板块")
        if error or report is None:
            self.sector_status_var.set(f"板块加载失败：{error or '没有可用结果'}")
            return
        self.sector_results[view] = report
        self.next_sector_quote_at = time.monotonic() + 10
        self.sector_status_var.set(f"{datetime.now().strftime('%H:%M:%S')} 更新 · {view} · 当前价每10秒刷新")
        if SECTOR_VIEWS[self.sector_view_var.get()] == view:
            self._render_sector()

    def _render_sector(self) -> None:
        view = SECTOR_VIEWS[self.sector_view_var.get()]
        report = self.sector_results.get(view)
        is_history = view == "历史统计"
        rows = report.daily_stats if report and is_history else report.picks if report else []
        if report:
            progress = "20日统计已完成" if report.complete else f"真实记录 {report.recorded_days}/20"
            self.sector_summary_var.set(
                f"{progress}　｜　ETF次日开盘胜率 {report.success_rate:.1f}%　"
                f"成功 {report.wins}　失败 {report.losses}　持平 {report.neutral}　样本 {report.total_picks}"
            )
        else:
            self.sector_summary_var.set("板块真实记录 0/20；不回补历史")
        self.sector_tree.delete(*self.sector_tree.get_children())
        for index, item in enumerate(rows):
            if is_history:
                result = item.average_return
                values = (index + 1, item.day, "5只/日", "—", "—", "—", "—", "—", format_percent(item.average_return), "—", f"{item.wins}胜/{item.losses}负", "")
            else:
                quote = item.current_quote
                result = item.return_percent
                values = (
                    index + 1, quote.symbol, quote.name, format_price(item.baseline_price),
                    format_price(quote.previous_close), format_price(item.open_price), format_price(item.current_price),
                    format_percent(quote.change_percent), format_percent(item.open_return), format_percent(result),
                    "成功" if result is not None and result > 0 else "失败" if result is not None and result < 0 else "持平" if result is not None else "暂无",
                    "；".join(item.selected.reasons),
                )
            tag = "up" if result is not None and result > 0 else "down" if result is not None and result < 0 else "flat"
            self.sector_tree.insert("", "end", iid=str(index), values=values, tags=(tag,))
        if rows and self._is_sector_visible():
            self.sector_tree.selection_set("0")
            if is_history:
                self._show_daily_stat(rows[0])
            else:
                self._show_sector_pick(rows[0])
        elif not rows and self._is_sector_visible():
            self._show_message("板块轮动", "选择“今日板块”并点击“计算板块”；次日通过“昨日ETF”跟踪真实收益。")

    def _is_sector_visible(self) -> bool:
        return (
            self.notebook.index("current") == self.notebook.index(self.stock_tab)
            and self.stock_subnotebook.index("current") == 3
        )

    def _on_sector_select(self, _event: tk.Event | None = None) -> None:
        if not self._is_sector_visible():
            return
        report = self.sector_results.get(SECTOR_VIEWS[self.sector_view_var.get()])
        selection = self.sector_tree.selection()
        rows = report.daily_stats if report and report.view == "历史统计" else report.picks if report else []
        if selection and int(selection[0]) < len(rows):
            if report.view == "历史统计":
                self._show_daily_stat(rows[int(selection[0])])
            else:
                self._show_sector_pick(rows[int(selection[0])])

    def _show_sector_pick(self, item: TrackingPick) -> None:
        self.current_item = None
        self.current_premarket = None
        self.current_stock = item.current_quote
        self.current_sector_pick = item
        quote = item.current_quote
        self.detail_section_label.configure(text="行业ETF轮动记录与评分依据")
        self.open_button.configure(state="normal", text="查看ETF行情")
        self.copy_button.configure(state="normal")
        self.detail_title.configure(text=f"{quote.name}（{quote.symbol}）　选股收益 {format_percent(item.return_percent)}")
        self.detail_meta.configure(text=f"板块轮动　|　记录日 {item.selection_date}　|　轮动评分 {item.selected.score:.0f}")
        reasons = "\n".join(f"{index}. {reason}" for index, reason in enumerate(item.selected.reasons, 1))
        self._set_summary(
            f"基准价：{format_price(item.baseline_price)}　昨收：{format_price(quote.previous_close)}\n"
            f"今开：{format_price(item.open_price)}　开盘涨幅：{format_percent(item.open_return)}\n"
            f"当前价：{format_price(item.current_price)}　当日涨幅：{format_percent(quote.change_percent)}　选股收益：{format_percent(item.return_percent)}\n\n"
            f"评分依据：\n{reasons}\n\n"
            "行业ETF同时作为板块代理和收益标的，不代表官方行业指数。实时红绿不修改已保存的次日开盘成绩。"
        )

    def open_selected_sector(self, _event: tk.Event | None = None) -> None:
        self._on_sector_select()
        self.open_current()

    def start_sector_quote_refresh(self) -> None:
        view = SECTOR_VIEWS[self.sector_view_var.get()]
        report = self.sector_results.get(view)
        if self.sector_quote_running or self.sector_running or self.closed or not report:
            return
        self.sector_quote_running = True
        thread = threading.Thread(target=self._sector_quote_worker, args=(view, report), daemon=True)
        thread.start()

    def _sector_quote_worker(self, view: str, report: TrackingReport) -> None:
        try:
            updated = self.selection_tracker.get_report(
                "板块轮动", self.config_data["request_timeout_seconds"], view=view, allow_selection=False
            )
            error = ""
        except Exception as exc:
            updated = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_sector_quote_refresh(view, report, updated, error))
        except tk.TclError:
            pass

    def _finish_sector_quote_refresh(self, view: str, report: TrackingReport, updated: TrackingReport | None, error: str) -> None:
        if self.closed:
            return
        self.sector_quote_running = False
        self.next_sector_quote_at = time.monotonic() + 10
        if self.sector_results.get(view) is not report:
            return
        if updated is None:
            self.sector_status_var.set(f"ETF当前价暂未更新：{error}")
            return
        self.sector_results[view] = updated
        if SECTOR_VIEWS[self.sector_view_var.get()] == view:
            self._render_sector()

    def _create_premarket_tab(self, parent: tk.Frame) -> None:
        controls = tk.Frame(parent, bg="#f8fafc", padx=12, pady=5)
        controls.pack(fill="x")
        self.refresh_premarket_button = tk.Button(
            controls,
            text="刷新盘前数据",
            command=self.start_premarket_refresh,
            font=("Microsoft YaHei UI", 9),
            fg="#334155",
            bg="#e2e8f0",
            activebackground="#cbd5e1",
            disabledforeground="#94a3b8",
            relief="flat",
            cursor="hand2",
            padx=12,
            pady=4,
        )
        self.refresh_premarket_button.pack(side="left")
        tk.Label(
            controls,
            text="每 60 秒更新 · Yahoo 美股分钟行情 · 可能有延迟",
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#f8fafc",
        ).pack(side="left", padx=(12, 0))
        self.premarket_status_var = tk.StringVar(value="正在准备美股盘前行情…")
        tk.Label(
            controls,
            textvariable=self.premarket_status_var,
            font=("Microsoft YaHei UI", 8),
            fg="#475569",
            bg="#f8fafc",
        ).pack(side="right")

        tk.Label(
            parent,
            text="板块以美国行业 ETF 为代理；CPO/光通信为 COHR、LITE、FN、AAOI 等权组合，并非官方板块指数。",
            font=("Microsoft YaHei UI", 8),
            fg="#64748b",
            bg="#ffffff",
            anchor="w",
            padx=12,
            pady=2,
        ).pack(fill="x")
        paned = ttk.Panedwindow(parent, orient="horizontal")
        paned.pack(fill="both", expand=True)
        sector_panel = tk.Frame(paned, bg="#ffffff")
        company_panel = tk.Frame(paned, bg="#ffffff")
        self.premarket_sector_tree = self._create_premarket_table(sector_panel, "主要板块", "sector")
        self.premarket_company_tree = self._create_premarket_table(company_panel, "当前热门公司 Top 20（按活跃度）", "company")
        paned.add(sector_panel, weight=1)
        paned.add(company_panel, weight=1)

    def _create_premarket_table(self, parent: tk.Frame, title: str, kind: str) -> ttk.Treeview:
        columns = ("name", "change_percent")
        headings = (title, "涨跌幅")
        tree = ttk.Treeview(parent, columns=columns, show="headings", selectmode="browse", style="Compact.Treeview")
        widths = (260, 110)
        for column, heading, width in zip(columns, headings, widths):
            tree.heading(column, text=heading)
            tree.column(column, width=width, minwidth=90, stretch=column == "name", anchor="w" if column == "name" else "center")
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        tree.tag_configure("up", foreground="#dc2626")
        tree.tag_configure("down", foreground="#15803d")
        tree.bind("<<TreeviewSelect>>", lambda _event, group=kind: self._on_premarket_select(group))
        tree.bind("<Double-1>", lambda _event, group=kind: self.open_selected_premarket(group))
        return tree

    def start_premarket_refresh(self) -> None:
        if self.premarket_refreshing or self.closed:
            return
        self.premarket_refreshing = True
        self.refresh_premarket_button.configure(state="disabled", text="刷新中…")
        self.premarket_status_var.set("正在获取美股板块及公司行情…")
        thread = threading.Thread(target=self._premarket_worker, daemon=True)
        thread.start()

    def _premarket_worker(self) -> None:
        try:
            sectors, companies, errors = fetch_board(self.config_data["request_timeout_seconds"])
        except Exception as exc:
            sectors, companies = [], []
            errors = {"全部": str(exc)}
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_premarket_refresh(sectors, companies, errors))
        except tk.TclError:
            pass

    def _finish_premarket_refresh(
        self,
        sectors: list[PremarketQuote],
        companies: list[PremarketQuote],
        errors: dict[str, str],
    ) -> None:
        if self.closed:
            return
        self.premarket_refreshing = False
        self.refresh_premarket_button.configure(state="normal", text="刷新盘前数据")
        if sectors:
            self.premarket_sectors = sectors
        if companies:
            self.premarket_companies = companies
        self.next_premarket_refresh_at = time.monotonic() + 60
        self._render_premarket()
        sessions = {quote.session_label for quote in companies if quote.session != "error"}
        session_text = "、".join(sorted(sessions)) or "暂无数据"
        status = f"{datetime.now().strftime('%H:%M:%S')} 更新 · 时段：{session_text}"
        if errors:
            status += f" · {len(errors)} 项未更新"
        self.premarket_status_var.set(status)

    def _render_premarket(self) -> None:
        for group, tree, rows in (
            ("sector", self.premarket_sector_tree, self.premarket_sectors),
            ("company", self.premarket_company_tree, self.premarket_companies),
        ):
            selected = tree.selection()
            selected_symbol = rows[int(selected[0])].symbol if selected and int(selected[0]) < len(rows) else ""
            tree.delete(*tree.get_children())
            selected_iid = ""
            for index, quote_data in enumerate(rows):
                if quote_data.change_percent is not None and quote_data.change_percent > 0:
                    tag = "up"
                elif quote_data.change_percent is not None and quote_data.change_percent < 0:
                    tag = "down"
                else:
                    tag = "flat"
                tree.insert(
                    "",
                    "end",
                    iid=str(index),
                    values=(quote_data.name, format_percent(quote_data.change_percent)),
                    tags=(tag,),
                )
                if quote_data.symbol == selected_symbol:
                    selected_iid = str(index)
            if selected_iid:
                tree.selection_set(selected_iid)

    def _on_premarket_select(self, group: str) -> None:
        if not self._is_premarket_visible():
            return
        tree = self.premarket_sector_tree if group == "sector" else self.premarket_company_tree
        rows = self.premarket_sectors if group == "sector" else self.premarket_companies
        selection = tree.selection()
        if selection and int(selection[0]) < len(rows):
            self._show_premarket(rows[int(selection[0])])

    def _show_premarket(self, quote_data: PremarketQuote) -> None:
        self.current_item = None
        self.current_stock = None
        self.current_premarket = quote_data
        self.detail_section_label.configure(text="美股扩展时段行情")
        self.detail_title.configure(text=f"{quote_data.name}（{quote_data.symbol}）")
        updated = quote_data.updated.astimezone().strftime("%Y-%m-%d %H:%M:%S") if quote_data.updated else "时间未知"
        self.detail_meta.configure(text=f"美股{quote_data.session_label}　|　行情时间：{updated}")
        if quote_data.components:
            content = (
                f"当前等权涨跌幅：{format_percent(quote_data.change_percent)}\n"
                f"成分：{quote_data.components}\n\n"
                "该数值为成分股涨跌幅的算术平均，用于观察 CPO/光通信方向，不是官方指数，也不代表可交易产品价格。"
            )
        else:
            content = (
                f"当前时段：{quote_data.session_label}\n"
                f"最新价：{format_price(quote_data.price)} USD　　涨跌额：{format_price(quote_data.change)}　　涨跌幅：{format_percent(quote_data.change_percent)}\n"
                f"最近正式交易时段价格：{format_price(quote_data.regular_price)} USD\n\n"
                "盘前、盘后和休市状态由数据源交易时段判断；非盘前时段不会标记为盘前。行情可能延迟，仅供参考。"
            )
        self._set_summary(content)
        can_open = bool(quote_data.page_url)
        self.open_button.configure(state="normal" if can_open else "disabled", text="查看行情")
        self.copy_button.configure(state="normal" if can_open else "disabled")

    def open_selected_premarket(self, group: str) -> None:
        self._on_premarket_select(group)
        self.open_current()

    def _is_premarket_visible(self) -> bool:
        return (
            self.notebook.index("current") == self.notebook.index(self.stock_tab)
            and self.stock_subnotebook.index("current") == 1
        )

    def _set_detail_panel_visible(self, visible: bool) -> None:
        panels = {str(panel) for panel in self.content.panes()}
        is_visible = str(self.detail_panel) in panels
        if visible and not is_visible:
            self.content.add(self.detail_panel, weight=2)
        elif not visible and is_visible:
            self.content.forget(self.detail_panel)

    def _on_stock_subtab_changed(self, _event: tk.Event | None = None) -> None:
        self._set_detail_panel_visible(not self._is_premarket_visible())
        if self._is_premarket_visible():
            selection = self.premarket_company_tree.selection() or self.premarket_sector_tree.selection()
            if self.current_premarket and selection:
                self._show_premarket(self.current_premarket)
            else:
                self._show_message(
                    "美股盘前",
                    "查看主要板块和热门前 20 家公司的盘前行情。非盘前时段会显示盘中、盘后或休市状态；点击任意一行查看详情。",
                )
        elif self._is_screening_visible():
            if self.current_screening:
                self._show_screened(self.current_screening)
            else:
                self._show_message("A股选股", "选择一种方法并点击“开始选股”，系统会按当前行情输出评分前 5 只股票。")
        elif self._is_sector_visible():
            if self.current_sector_pick:
                self._show_sector_pick(self.current_sector_pick)
            else:
                self._show_message("板块轮动", "选择“今日板块”并点击“计算板块”；次日通过“昨日ETF”跟踪真实收益。")
        else:
            self._on_stock_select()
            if not self.stock_tree.selection():
                self._show_message("暂无自选股票", "在上方输入股票代码并点击“添加”，可同时添加多只股票。")

    def enter_mini_mode(self) -> None:
        if not self.stocks:
            self.stock_status_var.set("请先添加自选股票，再进入摸鱼模式。")
            return
        if self.mini_window and self.mini_window.winfo_exists():
            self.mini_window.lift()
            return

        window = tk.Toplevel(self)
        self.mini_window = window
        window.title("迷你行情")
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        window.attributes("-alpha", 0.88)
        # 背景使用色键透明：该颜色像素完全透出后面窗口，文字保持实色，仅列表区透明，
        # 标题栏与透明度条保持深色以保证可点击（色键像素在 Windows 上同时会穿透鼠标）。
        window.attributes("-transparentcolor", MINI_KEY_COLOR)
        window.configure(bg=MINI_KEY_COLOR, bd=1, highlightthickness=1, highlightbackground="#475569")
        window.protocol("WM_DELETE_WINDOW", self.exit_mini_mode)
        window.bind("<Escape>", lambda _event: self.exit_mini_mode())

        header = tk.Frame(window, bg="#111827", height=28)
        header.pack(fill="x")
        self.mini_header = header
        title = tk.Label(
            header,
            text="股票 / 当日涨幅",
            font=("Microsoft YaHei UI", 8, "bold"),
            fg="#cbd5e1",
            bg="#111827",
        )
        title.pack(side="left", padx=8, pady=5)
        self.mini_title_label = title
        self.mini_hidden = False
        self.mini_hide_button = tk.Button(
            header,
            text="隐藏",
            command=self._toggle_mini_hide,
            font=("Microsoft YaHei UI", 8, "bold"),
            fg="#cbd5e1",
            bg="#111827",
            activebackground="#1f2937",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            padx=4,
            pady=0,
        )
        self.mini_hide_button.pack(side="left", padx=(2, 0), pady=3)
        self.mini_index_label = tk.Label(
            header,
            text="—",
            font=("Microsoft YaHei UI", 8, "bold"),
            fg="#94a3b8",
            bg="#111827",
        )
        self.mini_index_label.pack(side="left", padx=(6, 0), pady=5)
        self.mini_restore_button = tk.Button(
            header,
            text="还原",
            command=self.exit_mini_mode,
            font=("Microsoft YaHei UI", 8),
            fg="#cbd5e1",
            bg="#1f2937",
            activebackground="#374151",
            relief="flat",
            cursor="hand2",
            padx=7,
            pady=1,
        )
        self.mini_restore_button.pack(side="right", padx=4, pady=3)
        for widget in (header, title):
            widget.bind("<ButtonPress-1>", self._start_mini_drag)
            widget.bind("<B1-Motion>", self._drag_mini_window)
            widget.bind("<ButtonRelease-1>", self._snap_mini_window)

        style = ttk.Style(window)
        style.configure(
            "Mini.Treeview",
            font=("Microsoft YaHei UI", 9),
            rowheight=24,
            background=MINI_KEY_COLOR,
            fieldbackground=MINI_KEY_COLOR,
            foreground="#e5e7eb",
            borderwidth=0,
        )
        style.map("Mini.Treeview", background=[("selected", "#1f2937")])
        rows = min(max(len(self.stocks), 1), 10)
        tree = ttk.Treeview(
            window,
            columns=("name", "change"),
            show="",
            height=rows,
            selectmode="browse",
            style="Mini.Treeview",
        )
        tree.column("name", width=215, minwidth=100, stretch=True, anchor="w")
        tree.column("change", width=95, minwidth=70, stretch=True, anchor="e")
        tree.tag_configure("up", foreground="#f87171")
        tree.tag_configure("down", foreground="#4ade80")
        tree.tag_configure("flat", foreground="#cbd5e1")
        tree.pack(fill="both", expand=True, padx=(5, 0))
        tree.bind("<<TreeviewSelect>>", self._on_mini_select)
        self.mini_tree = tree

        opacity_bar = tk.Frame(window, bg="#111827")
        opacity_bar.pack(fill="x", padx=7, pady=4)
        self.mini_opacity_bar = opacity_bar
        tk.Label(
            opacity_bar,
            text="透明度",
            font=("Microsoft YaHei UI", 8),
            fg="#94a3b8",
            bg="#111827",
        ).pack(side="left")
        self.mini_opacity_label = tk.Label(
            opacity_bar,
            text="88%",
            font=("Microsoft YaHei UI", 8),
            fg="#94a3b8",
            bg="#111827",
            width=4,
        )
        self.mini_opacity_label.pack(side="right")
        self.mini_opacity_var = tk.DoubleVar(value=88)
        opacity = tk.Scale(
            opacity_bar,
            from_=35,
            to=100,
            orient="horizontal",
            variable=self.mini_opacity_var,
            command=self._set_mini_opacity,
            bg="#111827",
            fg="#94a3b8",
            troughcolor="#1f2937",
            activebackground="#374151",
            highlightthickness=0,
            bd=0,
            relief="flat",
            showvalue=0,
            width=8,
            sliderlength=12,
            resolution=1,
        )
        opacity.pack(side="left", fill="x", expand=True, padx=6)
        self.mini_vopacity = tk.Scale(
            window,
            from_=35,
            to=100,
            orient="vertical",
            variable=self.mini_opacity_var,
            command=self._set_mini_opacity,
            bg="#111827",
            fg="#94a3b8",
            troughcolor="#1f2937",
            activebackground="#374151",
            highlightthickness=0,
            bd=0,
            relief="flat",
            showvalue=0,
            width=6,
            sliderlength=8,
            resolution=1,
        )

        height = 32 + rows * 24 + 30
        self.mini_base_height = height
        self.mini_hidden_height = 32 + rows * 24 + 4
        x = 16
        y = max(8, window.winfo_screenheight() - height - 56)
        window.geometry(f"360x{height}+{x}+{y}")
        self._update_mini_quotes()
        self.withdraw()
        window.lift()

    def exit_mini_mode(self) -> None:
        if self.mini_window and self.mini_window.winfo_exists():
            self.mini_window.destroy()
        self.mini_window = None
        self.mini_tree = None
        self.mini_opacity_bar = None
        self.mini_opacity_var = None
        self.mini_vopacity = None
        self.mini_header = None
        self.mini_index_label = None
        self.mini_title_label = None
        self.mini_hide_button = None
        self.mini_restore_button = None
        self.mini_hidden = False
        self.mini_selected = ""
        self.deiconify()
        self.lift()

    def _toggle_mini_hide(self) -> None:
        window = self.mini_window
        tree = self.mini_tree
        if not window or not window.winfo_exists() or not tree or not tree.winfo_exists():
            return
        self.mini_hidden = not self.mini_hidden
        if self.mini_hidden:
            tree.configure(displaycolumns=("change",))
            if self.mini_title_label is not None:
                self.mini_title_label.pack_forget()
            if self.mini_opacity_bar is not None:
                self.mini_opacity_bar.pack_forget()
            if self.mini_vopacity is not None:
                self.mini_vopacity.pack(side="left", fill="y", padx=(4, 2), pady=2, before=tree)
            if self.mini_hide_button is not None:
                self.mini_hide_button.configure(text="显示")
            if self.mini_restore_button is not None:
                self.mini_restore_button.pack_forget()
            self._render_mini_index()
            window.update_idletasks()
            button_width = self.mini_hide_button.winfo_reqwidth() if self.mini_hide_button is not None else 40
            index_width = self.mini_index_label.winfo_reqwidth() if self.mini_index_label is not None else 60
            width = max(button_width + index_width + 22, 110)
            tree.column("change", width=max(width - 23, 60))
            window.after(10, lambda: self._apply_mini_hidden_size(width))
        else:
            tree.configure(displaycolumns=("name", "change"))
            if self.mini_title_label is not None and self.mini_hide_button is not None:
                self.mini_title_label.pack(side="left", padx=8, pady=5, before=self.mini_hide_button)
            if self.mini_index_label is not None and self.mini_hide_button is not None:
                self.mini_index_label.pack(side="left", padx=(6, 0), pady=5, after=self.mini_hide_button)
            if self.mini_vopacity is not None:
                self.mini_vopacity.pack_forget()
            if self.mini_opacity_bar is not None:
                self.mini_opacity_bar.pack(fill="x", padx=7, pady=4)
            if self.mini_restore_button is not None:
                self.mini_restore_button.pack(side="right", padx=4, pady=3)
            if self.mini_hide_button is not None:
                self.mini_hide_button.configure(text="隐藏")
            window.geometry(f"360x{self.mini_base_height}")
            window.update_idletasks()
            tree.column("change", width=95)
            tree.column("name", width=max(tree.winfo_width() - 95, 100))
            self._render_mini_index()

    def _apply_mini_hidden_size(self, width: int) -> None:
        window = self.mini_window
        if not self.mini_hidden or not window or not window.winfo_exists():
            return
        window.geometry(f"{width}x{self.mini_hidden_height}")

    def _set_mini_opacity(self, value: str) -> None:
        if self.mini_window and self.mini_window.winfo_exists():
            opacity = int(float(value))
            self.mini_window.attributes("-alpha", opacity / 100)
            self.mini_opacity_label.configure(text=f"{opacity}%")

    def _start_mini_drag(self, event: tk.Event) -> None:
        if self.mini_window:
            self.mini_drag_offset = (
                event.x_root - self.mini_window.winfo_x(),
                event.y_root - self.mini_window.winfo_y(),
            )

    def _drag_mini_window(self, event: tk.Event) -> None:
        if self.mini_window:
            x = event.x_root - self.mini_drag_offset[0]
            y = event.y_root - self.mini_drag_offset[1]
            self.mini_window.geometry(f"+{x}+{y}")

    def _snap_mini_window(self, _event: tk.Event | None = None) -> None:
        # 不再吸附屏幕边角：松手后保持拖到的任意位置，支持跨显示器拖动。
        return

    def _update_mini_quotes(self) -> None:
        tree = self.mini_tree
        if not tree or not tree.winfo_exists():
            return
        try:
            current = tree.selection()[0]
        except (IndexError, tk.TclError):
            current = ""
        previous = current or self.mini_selected
        tree.delete(*tree.get_children())
        for secid in self.watchlist:
            quote = self.stocks.get(secid)
            if quote is None:
                continue
            change = quote.change_percent
            tag = "up" if change is not None and change > 0 else "down" if change is not None and change < 0 else "flat"
            tree.insert("", "end", iid=secid, values=(quote.name, format_percent(change)), tags=(tag,))
        children = tree.get_children()
        if children:
            target = previous if previous in children else children[0]
            if tree.selection() != (target,):
                tree.selection_set(target)
                tree.focus(target)
            self.mini_selected = target
        else:
            self.mini_selected = ""
        self._refresh_mini_index()

    def _refresh_mini_index(self) -> None:
        if not self.mini_window or not self.mini_window.winfo_exists():
            return
        if self.mini_index_inflight:
            return
        if time.monotonic() - self.mini_index_fetched_at < 5.0:
            return
        self.mini_index_inflight = True
        thread = threading.Thread(target=self._mini_index_worker, daemon=True)
        thread.start()

    def _mini_index_worker(self) -> None:
        quote = None
        try:
            quotes, _errors = fetch_stocks(
                ["1.000001"],
                self.config_data["request_timeout_seconds"],
                include_technicals=False,
            )
            quote = quotes.get("1.000001")
        except Exception:
            quote = None
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_mini_index(quote))
        except tk.TclError:
            pass

    def _finish_mini_index(self, quote: StockQuote | None) -> None:
        self.mini_index_inflight = False
        self.mini_index_fetched_at = time.monotonic()
        if quote is not None:
            self.mini_index_quote = quote
        if self.closed:
            return
        self._render_mini_index()

    def _render_mini_index(self) -> None:
        label = self.mini_index_label
        if not label or not label.winfo_exists():
            return
        quote = self.mini_index_quote
        if quote is None:
            label.configure(text="—", fg="#94a3b8")
            return
        change = quote.change_percent
        color = "#f87171" if change is not None and change > 0 else "#4ade80" if change is not None and change < 0 else "#cbd5e1"
        if self.mini_hidden:
            label.configure(text=format_percent(change), fg=color)
        else:
            label.configure(text=f"{format_price(quote.price)} {format_percent(change)}", fg=color)

    def _on_mini_select(self, _event: tk.Event | None = None) -> None:
        tree = self.mini_tree
        if not tree or not tree.winfo_exists():
            return
        selection = tree.selection()
        if not selection:
            return
        self.mini_selected = selection[0]

    def _update_quote_interval(self, _event: tk.Event | None = None) -> None:
        self.quote_refresh_seconds = int(self.quote_interval_var.get())
        if self.next_stock_refresh_at is not None:
            self.next_stock_refresh_at = min(
                self.next_stock_refresh_at,
                time.monotonic() + self.quote_refresh_seconds,
            )
        self.stock_status_var.set(f"行情刷新间隔已设为 {self.quote_refresh_seconds} 秒；数据源实际更新可能存在延迟。")

    def add_stock(self) -> None:
        if self.stock_adding:
            return
        user_input = self.stock_symbol_var.get().strip()
        if not user_input:
            self.stock_status_var.set("请输入股票代码，例如 600519、00700 或 AAPL。")
            self.stock_entry.focus_set()
            return
        if len(self.watchlist) >= 50:
            self.stock_status_var.set("自选列表最多添加 50 只股票。")
            return
        self.stock_adding = True
        self.add_stock_button.configure(state="disabled", text="添加中…")
        self.stock_status_var.set(f"正在查询 {user_input}…")
        thread = threading.Thread(target=self._stock_add_worker, args=(user_input,), daemon=True)
        thread.start()

    def _stock_add_worker(self, user_input: str) -> None:
        try:
            quote = fetch_stock(user_input, self.config_data["request_timeout_seconds"])
            error = ""
        except Exception as exc:
            quote = None
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_add_stock(quote, error))
        except tk.TclError:
            pass

    def _finish_add_stock(self, quote: StockQuote | None, error: str) -> None:
        if self.closed:
            return
        self.stock_adding = False
        self.add_stock_button.configure(state="normal", text="添加")
        if quote is None:
            self.stock_status_var.set(f"添加失败：{error}")
            return
        if quote.secid not in self.watchlist:
            self.watchlist.append(quote.secid)
        self.stocks[quote.secid] = quote
        save_error = self._save_watchlist()
        self.stock_symbol_var.set("")
        self.next_stock_refresh_at = time.monotonic() + self.quote_refresh_seconds
        self.stock_technical_updated_at = time.monotonic()
        self._render_stocks(quote.secid)
        if save_error:
            self.stock_status_var.set(f"{quote.name} 已添加，但自选列表保存失败：{save_error}")
        elif quote.technical_error:
            self.stock_status_var.set(f"{quote.name} 已添加；价格已更新，技术指标暂不可用。")
        else:
            self.stock_status_var.set(f"{quote.name} 已添加，共 {len(self.watchlist)} 只自选股票。")

    def delete_selected_stock(self) -> None:
        selection = self.stock_tree.selection()
        if not selection:
            return
        secid = selection[0]
        if secid not in self.stocks:
            return
        name = self.stocks[secid].name
        self.stocks.pop(secid, None)
        self.watchlist = [item for item in self.watchlist if item != secid]
        save_error = self._save_watchlist()
        self._render_stocks()
        self.stock_status_var.set(save_error or f"{name} 已从自选列表删除。")
        if not self.watchlist:
            self.next_stock_refresh_at = None

    def start_stock_refresh(self, include_technicals: bool | None = None) -> None:
        if self.stock_refreshing or self.closed or not self.watchlist:
            return
        if include_technicals is None:
            include_technicals = not self.stocks or time.monotonic() - self.stock_technical_updated_at >= 600
        self.stock_refreshing = True
        self.stock_refresh_started_at = time.monotonic()
        self.refresh_stock_button.configure(state="disabled", text="刷新中…")
        self.stock_status_var.set("正在更新股票行情…")
        thread = threading.Thread(
            target=self._stock_refresh_worker,
            args=(list(self.watchlist), include_technicals, dict(self.stocks)),
            daemon=True,
        )
        thread.start()

    def _stock_refresh_worker(
        self,
        secids: list[str],
        include_technicals: bool,
        previous: dict[str, StockQuote],
    ) -> None:
        try:
            results, errors = fetch_stocks(
                secids,
                self.config_data["request_timeout_seconds"],
                include_technicals=include_technicals,
                previous=previous,
            )
        except Exception as exc:
            results = {}
            errors = {secid: str(exc) for secid in secids}
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_stock_refresh(results, errors, include_technicals))
        except tk.TclError:
            pass

    def _finish_stock_refresh(
        self,
        results: dict[str, StockQuote],
        errors: dict[str, str],
        include_technicals: bool,
    ) -> None:
        if self.closed:
            return
        self.stock_refreshing = False
        self.refresh_stock_button.configure(state="normal", text="刷新行情")
        for secid, quote in results.items():
            if secid in self.watchlist:
                self.stocks[secid] = quote
        if include_technicals and results:
            self.stock_technical_updated_at = time.monotonic()
        self.next_stock_refresh_at = self.stock_refresh_started_at + self.quote_refresh_seconds
        self._render_stocks()
        updated = datetime.now().strftime("%H:%M:%S")
        if errors:
            self.stock_status_var.set(f"行情更新于 {updated}；{len(errors)} 只股票的部分数据暂未更新。")
        else:
            self.stock_status_var.set(f"行情更新于 {updated}，共 {len(results)} 只；数据可能有延迟，仅供参考。")

    def _render_stocks(self, select_secid: str | None = None) -> None:
        previous_selection = select_secid or (self.stock_tree.selection()[0] if self.stock_tree.selection() else "")
        self.stock_tree.delete(*self.stock_tree.get_children())
        for secid in self.watchlist:
            quote = self.stocks.get(secid)
            if quote is None:
                continue
            change = quote.change_percent
            tag = "up" if change is not None and change > 0 else "down" if change is not None and change < 0 else "flat"
            self.stock_tree.insert(
                "",
                "end",
                iid=secid,
                values=(
                    quote.symbol, quote.name, format_price(quote.price), format_percent(change),
                    format_price(quote.open), format_price(quote.high), format_price(quote.low),
                    format_price(quote.pe), format_price(quote.pb), format_price(quote.ma5),
                    format_price(quote.ma20), format_price(quote.rsi14), format_price(quote.macd_hist),
                ),
                tags=(tag,),
            )
        children = self.stock_tree.get_children()
        target = previous_selection if previous_selection in children else children[0] if children else ""
        if target:
            self.stock_tree.selection_set(target)
            self.stock_tree.focus(target)
        if self._is_watchlist_visible():
            if target:
                self._on_stock_select()
            else:
                self.delete_stock_button.configure(state="disabled")
                self._show_message("暂无自选股票", "在上方输入股票代码并点击“添加”，可同时添加多只股票。")
        self._update_mini_quotes()

    def _is_watchlist_visible(self) -> bool:
        return (
            self.notebook.index("current") == self.notebook.index(self.stock_tab)
            and self.stock_subnotebook.index("current") == 0
        )

    def _on_stock_select(self, _event: tk.Event | None = None) -> None:
        if not self._is_watchlist_visible():
            return
        selection = self.stock_tree.selection()
        if not selection or selection[0] not in self.stocks:
            self.delete_stock_button.configure(state="disabled")
            return
        self.delete_stock_button.configure(state="normal")
        self._show_stock(self.stocks[selection[0]])

    def _show_stock(self, quote: StockQuote) -> None:
        self.current_item = None
        self.current_premarket = None
        self.current_stock = quote
        self.detail_section_label.configure(text="行情与技术指标")
        self.open_button.configure(text="查看行情")
        self.detail_title.configure(text=f"{quote.name}（{quote.symbol}）")
        updated = quote.updated.astimezone().strftime("%Y-%m-%d %H:%M:%S") if quote.updated else "时间未知"
        self.detail_meta.configure(text=f"股票　|　{quote.market}　|　行情时间：{updated}")
        content = (
            f"最新价：{format_price(quote.price)}　　涨跌：{format_price(quote.change)}（{format_percent(quote.change_percent)}）　　昨收：{format_price(quote.previous_close)}\n"
            f"今开：{format_price(quote.open)}　　最高：{format_price(quote.high)}　　最低：{format_price(quote.low)}　　振幅：{format_percent(quote.amplitude, False)}\n"
            f"成交量：{format_large_number(quote.volume)}　　成交额：{format_large_number(quote.amount)}　　换手率：{format_percent(quote.turnover_rate, False)}　　量比：{format_price(quote.volume_ratio)}\n"
            f"市盈率(动态)：{format_price(quote.pe)}　　市净率：{format_price(quote.pb)}　　总市值：{format_large_number(quote.total_market_cap)}\n"
            f"MA5：{format_price(quote.ma5)}　　MA10：{format_price(quote.ma10)}　　MA20：{format_price(quote.ma20)}　　MA60：{format_price(quote.ma60)}\n"
            f"RSI14：{format_price(quote.rsi14)}　　MACD DIF：{format_price(quote.macd_dif)}　　DEA：{format_price(quote.macd_signal)}　　MACD柱：{format_price(quote.macd_hist)}\n"
            "技术指标基于前复权日线计算。行情可能延迟，仅供参考，不构成投资建议。"
        )
        if quote.technical_error:
            content += f"\n技术指标未更新：{quote.technical_error}"
        self._set_summary(content)
        self.open_button.configure(state="normal")
        self.copy_button.configure(state="normal")

    def open_selected_stock(self, _event: tk.Event | None = None) -> None:
        self._on_stock_select()
        self.open_current()

    def start_search(self) -> None:
        if self.refreshing:
            self.status_var.set("正在更新新闻，请稍候再搜索。")
            return
        keyword = self.search_var.get().strip()
        if not keyword:
            self.status_var.set("请输入要搜索的新闻关键词，例如：黄仁勋。")
            self.search_entry.focus_set()
            return

        self.active_search_query = keyword
        self.search_requested = True
        self.notebook.select(self.news_tab)
        self.news_notebook.select(self.category_tabs[self.search_category])
        self._show_message("正在搜索", f"正在查找与“{keyword}”有关的最新新闻…")
        self.start_refresh(f"正在搜索“{keyword}”的最新新闻…")

    def start_refresh(self, status_message: str | None = None) -> None:
        if self.refreshing or self.closed:
            return
        self.refreshing = True
        self.refresh_button.configure(state="disabled", text="抓取中…")
        self.search_button.configure(state="disabled")
        self.status_var.set(status_message or "正在抓取最新新闻，请稍候…")
        self.countdown_var.set("")
        thread = threading.Thread(target=self._refresh_worker, daemon=True)
        thread.start()

    def _refresh_worker(self) -> None:
        feeds = list(self.feeds)
        categories = list(self.feed_categories)
        if self.active_search_query:
            keyword = self.active_search_query.replace('"', " ")
            feeds.append({"category": self.search_category, "query": f'"{keyword}"', "limit": 100})
            categories.append(self.search_category)
        try:
            results, errors = fetch_all(
                feeds,
                self.config_data["request_timeout_seconds"],
                self.config_data["max_items_per_category"],
            )
        except Exception as exc:
            results = {}
            errors = {category: str(exc) for category in categories}
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_refresh(results, errors))
        except tk.TclError:
            pass

    def _finish_refresh(
        self, results: dict[str, list[NewsItem]], errors: dict[str, str]
    ) -> None:
        if self.closed:
            return
        self.refreshing = False
        self.refresh_button.configure(state="normal", text="立即刷新")
        self.search_button.configure(state="normal")
        was_search = self.search_requested
        self.search_requested = False
        self.next_refresh_at = time.monotonic() + self.config_data["refresh_minutes"] * 60
        self.summary_errors.clear()

        for category, items in results.items():
            self.news[category] = items
            self._render_category(category)

        total = sum(len(items) for items in results.values())
        now = datetime.now().strftime("%H:%M:%S")
        if results:
            self.last_update_var.set(f"上次成功更新：{now}")
        if errors:
            failed = "、".join(errors)
            self.status_var.set(f"来源抓取失败：{failed}；成功分类已更新，失败分类保留上次内容。")
            if not results:
                first_error = next(iter(errors.values()))
                self._show_message("本次抓取失败", f"{failed}\n\n{first_error}\n\n请检查网络，或稍后点击“立即刷新”。")
        else:
            self.status_var.set(f"更新完成，共获取 {total} 条新闻。")
        if was_search and self.search_category in results:
            self.notebook.select(self.news_tab)
            self.news_notebook.select(self.category_tabs[self.search_category])
            count = len(self.news[self.search_category])
            self.status_var.set(f"“{self.active_search_query}”搜索完成，找到 {count} 条相关新闻，按发布时间排序。")
        elif was_search and self.search_category in errors:
            self.notebook.select(self.news_tab)
            self.news_notebook.select(self.category_tabs[self.search_category])
            self.status_var.set(f"“{self.active_search_query}”搜索失败，请检查网络后重试。")
            self._show_message(
                "搜索失败",
                f"{errors[self.search_category]}\n\n请稍后重新搜索，已有搜索结果会保留在列表中。",
            )
        self._update_countdown()

    def _render_category(self, category: str) -> None:
        tree = self.trees[category]
        tree.delete(*tree.get_children())
        items = self.news[category]
        for index, item in enumerate(items):
            published = item.published.astimezone().strftime("%m-%d %H:%M") if item.published else "时间未知"
            tree.insert(
                "",
                "end",
                iid=str(index),
                values=(published, item.source, item.title),
                tags=("alternate",) if index % 2 else (),
            )
        self.news_notebook.tab(self.category_tabs[category], text=f"{category}　{len(items)}")
        is_current_tab = (
            self.notebook.index("current") == self.notebook.index(self.news_tab)
            and self.news_notebook.index("current") == self.news_notebook.index(self.category_tabs[category])
        )
        if items and is_current_tab:
            tree.selection_set("0")
            tree.focus("0")
            self._show_item(items[0])
        elif not items and is_current_tab:
            if category == self.search_category:
                self._show_message("没有找到相关新闻", "请尝试更换关键词，或减少关键词中的限定条件。")
            else:
                self._show_message("暂无新闻", "该新闻源本次没有返回可显示的内容。")

    def _on_select(self, category: str) -> None:
        tree = self.trees[category]
        selection = tree.selection()
        if not selection:
            return
        index = int(selection[0])
        if index < len(self.news[category]):
            self._show_item(self.news[category][index])

    def _on_tab_changed(self, _event: tk.Event) -> None:
        if not self._is_premarket_visible():
            self._set_detail_panel_visible(True)
        if self.notebook.index("current") == self.notebook.index(self.stock_tab):
            self._on_stock_subtab_changed()
        else:
            self._on_news_subtab_changed()

    def _on_news_subtab_changed(self, _event: tk.Event | None = None) -> None:
        if self.notebook.index("current") != self.notebook.index(self.news_tab):
            return
        current_index = self.news_notebook.index("current")
        category = next(
            name for name, tab in self.category_tabs.items()
            if self.news_notebook.index(tab) == current_index
        )
        tree = self.trees[category]
        selection = tree.selection()
        if selection:
            self._on_select(category)
        elif self.news[category]:
            tree.selection_set("0")
            tree.focus("0")
            self._show_item(self.news[category][0])
        else:
            self._show_message("暂无新闻", "等待抓取，或点击“立即刷新”重试。")

    def _show_item(self, item: NewsItem) -> None:
        self.current_stock = None
        self.current_premarket = None
        self.current_item = item
        self.detail_section_label.configure(text="内容梗概（自动提取正文，完整信息以原文为准）")
        self.open_button.configure(text="打开原文")
        self.detail_title.configure(text=item.title)
        published = (
            item.published.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            if item.published
            else "发布时间未知"
        )
        self.detail_meta.configure(text=f"{item.category}　|　{item.source}　|　{published}")
        self.open_button.configure(state="normal")
        self.copy_button.configure(state="normal")
        self._show_item_summary(item)

    def _show_item_summary(self, item: NewsItem) -> None:
        cached = self.summary_cache.get(item.link)
        if cached:
            self._set_summary(cached)
            return
        error = self.summary_errors.get(item.link)
        if error:
            self._set_summary(error)
            return
        self._set_summary("正在读取新闻正文并提取内容梗概…")
        if item.link in self.pending_summaries:
            return

        self.pending_summaries.add(item.link)
        thread = threading.Thread(target=self._summary_worker, args=(item,), daemon=True)
        thread.start()

    def _summary_worker(self, item: NewsItem) -> None:
        try:
            summary = fetch_article_summary(
                item.link,
                item.title,
                self.config_data["request_timeout_seconds"],
            )
            error = ""
        except Exception as exc:
            summary = ""
            error = str(exc) or exc.__class__.__name__
        if self.closed:
            return
        try:
            self.after(0, lambda: self._finish_summary(item.link, summary, error))
        except tk.TclError:
            pass

    def _finish_summary(self, link: str, summary: str, error: str) -> None:
        if self.closed:
            return
        self.pending_summaries.discard(link)
        if summary:
            self.summary_cache[link] = summary
            if len(self.summary_cache) > 500:
                oldest_link = next(iter(self.summary_cache))
                self.summary_cache.pop(oldest_link, None)
            text = summary
        else:
            text = f"暂时无法自动提取这篇新闻的正文。\n\n原因：{error}\n\n可点击下方“打开原文”阅读完整内容。"
            self.summary_errors[link] = text
        if self.current_item and self.current_item.link == link:
            self._set_summary(text)

    def _show_message(self, title: str, message: str) -> None:
        self.current_item = None
        self.current_stock = None
        self.current_premarket = None
        self.current_screening = None
        self.detail_title.configure(text=title)
        self.detail_meta.configure(text="")
        self._set_summary(message)
        self.open_button.configure(state="disabled")
        self.copy_button.configure(state="disabled")

    def _set_summary(self, text: str) -> None:
        self.summary.configure(state="normal")
        self.summary.delete("1.0", "end")
        self.summary.insert("1.0", text)
        self.summary.configure(state="disabled")

    def open_selected(self, category: str) -> None:
        self._on_select(category)
        self.open_current()

    def open_current(self) -> None:
        if self.current_item:
            webbrowser.open(self.current_item.link, new=2)
        elif self.current_stock:
            webbrowser.open(self.current_stock.page_url, new=2)
        elif self.current_premarket and self.current_premarket.page_url:
            webbrowser.open(self.current_premarket.page_url, new=2)

    def copy_current_link(self) -> None:
        if self.current_item:
            link = self.current_item.link
        elif self.current_stock:
            link = self.current_stock.page_url
        elif self.current_premarket:
            link = self.current_premarket.page_url
        else:
            link = ""
        if link:
            self.clipboard_clear()
            self.clipboard_append(link)
            self.status_var.set("原文链接已复制到剪贴板。")

    def _toggle_auto(self) -> None:
        if self.auto_var.get() and not self.refreshing:
            if self.next_refresh_at is None or time.monotonic() >= self.next_refresh_at:
                self.start_refresh()
        self._update_countdown()

    def _update_countdown(self) -> None:
        if self.refreshing:
            return
        if not self.auto_var.get():
            self.countdown_var.set("自动刷新已暂停")
        elif self.next_refresh_at is not None:
            remaining = max(0, int(self.next_refresh_at - time.monotonic() + 0.999))
            minutes, seconds = divmod(remaining, 60)
            self.countdown_var.set(f"下次刷新：{minutes:02d}:{seconds:02d}")

    def _tick(self) -> None:
        if self.closed:
            return
        if not self.refreshing and self.auto_var.get() and self.next_refresh_at is not None:
            if time.monotonic() >= self.next_refresh_at:
                self.start_refresh()
        if not self.stock_refreshing and self.watchlist and self.next_stock_refresh_at is not None:
            if time.monotonic() >= self.next_stock_refresh_at:
                self.start_stock_refresh()
        if not self.premarket_refreshing and self.next_premarket_refresh_at is not None:
            if time.monotonic() >= self.next_premarket_refresh_at:
                self.start_premarket_refresh()
        if not self.screening_quote_running and self.next_screening_quote_at is not None:
            if time.monotonic() >= self.next_screening_quote_at:
                self.start_screening_quote_refresh()
        if not self.sector_quote_running and self.next_sector_quote_at is not None:
            if time.monotonic() >= self.next_sector_quote_at:
                self.start_sector_quote_refresh()
        self._update_countdown()
        self.after(1000, self._tick)

    def on_close(self) -> None:
        self.closed = True
        self.destroy()


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def main() -> None:
    enable_dpi_awareness()
    try:
        config = load_config()
        app = NewsApp(config)
        app.mainloop()
    except Exception as exc:
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("全球要闻无法启动", str(exc))
            root.destroy()
        except tk.TclError:
            pass


if __name__ == "__main__":
    main()
