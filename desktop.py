"""Windows desktop entry point. Importing this module never starts the app."""
import ctypes
import json
import logging
import os
import threading
import time
import urllib.request
import webbrowser
from http.client import HTTPException
from logging.handlers import RotatingFileHandler

from backend.paths import DATA_DIR, LOG_DIR

URL = "http://127.0.0.1:8765"
LOG_FILE = LOG_DIR / "atoa.log"


def refresh_environment():
    if os.name != "nt":
        return
    import winreg

    paths = [os.environ.get("PATH", "")]
    machine = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
    for hive, key in [(winreg.HKEY_LOCAL_MACHINE, machine), (winreg.HKEY_CURRENT_USER, "Environment")]:
        try:
            with winreg.OpenKey(hive, key) as handle:
                for i in range(winreg.QueryInfoKey(handle)[1]):
                    name, value, kind = winreg.EnumValue(handle, i)
                    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                        continue
                    if name.upper() == "PATH":
                        paths.append(value)
                    elif hive == winreg.HKEY_CURRENT_USER and name not in os.environ:
                        os.environ[name] = os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value
        except OSError:
            logging.warning("无法读取环境变量注册表项 %s", key, exc_info=True)
    unique = {}
    for raw in paths:
        for entry in os.path.expandvars(raw).split(os.pathsep):
            if entry.strip():
                unique.setdefault(os.path.normcase(entry.strip()), entry.strip())
    os.environ["PATH"] = os.pathsep.join(unique.values())


def render_icon(size=64):
    from PIL import Image, ImageDraw

    # Supersample the two SVG paths from frontend/index.html.
    scale = size * 4
    image = Image.new("RGBA", (scale, scale))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, scale - 1, scale - 1), radius=scale // 5, fill="#10131b")
    for color, points in [
        ("#61e6c1", [(2, 31), (17, 5), (25, 5), (10, 31)]),
        ("#8cafff", [(19, 21), (24, 13), (36, 34), (25, 31)]),
    ]:
        draw.polygon([(x * scale / 40, y * scale / 40) for x, y in points], fill=color)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def ready(timeout=1):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(URL + "/api/groups", timeout=timeout) as response:
            return response.status == 200 and isinstance(json.load(response), list)
    except (OSError, HTTPException, ValueError):
        return False


def run_tray(server, thread):
    try:
        import pystray
        image = render_icon()
    except ImportError:
        logging.warning("托盘不可用，按 Ctrl+C 退出")
        while thread.is_alive():
            thread.join(0.5)
        return

    def quit_app(icon, item):
        server.should_exit = True
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("打开 AtoA", lambda: webbrowser.open(URL), default=True),
        pystray.MenuItem("打开数据目录", lambda: os.startfile(DATA_DIR)),
        pystray.MenuItem("查看日志", lambda: os.startfile(LOG_FILE)),
        pystray.MenuItem("退出 AtoA", quit_app),
    )
    pystray.Icon("AtoA", image, "AtoA", menu).run()


def launch():
    if ready():
        webbrowser.open(URL)
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        handlers=[RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")],
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True,
    )
    refresh_environment()
    import uvicorn
    from backend.main import app

    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=8765, log_config=None, access_log=False,
    ))

    def serve():
        try:
            server.run()
        except (Exception, SystemExit):
            logging.exception("服务异常退出")

    thread = threading.Thread(target=serve, name="AtoA", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 12
        while thread.is_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if server.started and ready(min(1, remaining)):
                webbrowser.open(URL)
                run_tray(server, thread)
                return
            time.sleep(0.1)
        raise RuntimeError("本地服务启动失败，请检查端口 8765 是否被占用。")
    finally:
        server.should_exit = True
        thread.join(5)


def main():
    try:
        launch()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logging.exception("AtoA 启动失败")
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, f"{exc}\n日志位置：{LOG_FILE}", "AtoA 启动失败", 0x10)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
