from pathlib import Path
import shutil
import subprocess
import sys


PROJECT_DIR = Path(__file__).resolve().parent
APP_NAME = "全球要闻"
DIST_DIR = PROJECT_DIR / "dist"
BUILD_DIR = PROJECT_DIR / "build"
PACKAGE_DIR = DIST_DIR / APP_NAME


def main() -> None:
    data_backup = BUILD_DIR / "data_backup"
    if (PACKAGE_DIR / "data").exists():
        if data_backup.exists():
            shutil.rmtree(data_backup)
        shutil.copytree(PACKAGE_DIR / "data", data_backup)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onedir",
            "--windowed",
            "--name",
            APP_NAME,
            "--distpath",
            str(DIST_DIR),
            "--workpath",
            str(BUILD_DIR / "pyinstaller"),
            "--specpath",
            str(BUILD_DIR),
            str(PROJECT_DIR / "app.py"),
        ],
        cwd=PROJECT_DIR,
        check=True,
    )

    resources = PACKAGE_DIR / "resources"
    data = PACKAGE_DIR / "data"
    resources.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    if data_backup.exists():
        shutil.copytree(data_backup, data, dirs_exist_ok=True)
    for name in ("config.json", "strategy_details.json", "sector_etf_map.json"):
        shutil.copy2(PROJECT_DIR / name, resources / name)
    for name in ("watchlist.json", "screening_records.json"):
        source = PROJECT_DIR / name
        destination = data / name
        if source.exists() and not destination.exists():
            shutil.copy2(source, destination)
    shutil.copy2(PROJECT_DIR / "开发细节.md", PACKAGE_DIR / "开发细节.md")
    (PACKAGE_DIR / "使用说明.txt").write_text(
        "全球要闻 绿色版\n"
        "================\n\n"
        "1. 双击“全球要闻.exe”运行，无需安装 Python。\n"
        "2. 请复制整个文件夹，不要只复制 EXE。\n"
        "3. 必须联网，公开新闻和行情接口可能存在延迟或暂时不可用。\n"
        "4. resources 文件夹保存配置和算法说明。\n"
        "5. data 文件夹保存自选股票与每日选股记录，请定期备份。\n"
        "6. 不要将程序放在需要管理员权限写入的目录。\n"
        "7. 本程序仅供信息参考，不构成投资建议。\n"
        "8. 自选股票支持摸鱼模式：迷你窗可任意拖动、调整透明度、Esc 还原；标题栏“隐藏”可只显示涨幅。\n",
        encoding="utf-8",
    )
    archive = shutil.make_archive(str(DIST_DIR / "全球要闻_绿色版"), "zip", DIST_DIR, APP_NAME)
    if data_backup.exists():
        shutil.rmtree(data_backup)
    print(f"绿色版目录：{PACKAGE_DIR}")
    print(f"绿色版压缩包：{archive}")


if __name__ == "__main__":
    main()
