"""Build dist/AtoA.exe on Windows with the current Python interpreter."""
import subprocess
import sys
from pathlib import Path

from desktop import render_icon

ROOT = Path(__file__).resolve().parent
SIZES = (16, 32, 48, 64, 128, 256)
HIDDEN = (
    "backend.main", "uvicorn", "uvicorn.logging", "uvicorn.loops.auto",
    "uvicorn.loops.asyncio", "uvicorn.protocols.http.auto", "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl", "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl", "uvicorn.lifespan.on",
    "websockets", "httptools", "pystray", "pystray._win32", "PIL", "PIL.ImageDraw",
)


def generate_icon(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    images = [render_icon(size) for size in SIZES]
    images[-1].save(path, format="ICO", sizes=[im.size for im in images], append_images=images[:-1])


def main():
    generate_icon(ROOT / "assets" / "atoa.ico")
    command = [
        sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--onefile",
        "--windowed", "--name", "AtoA", "--icon", "assets/atoa.ico",
        "--add-data", "frontend;frontend",
        "--add-data", "backend/adapters/agy-settings*.json;backend/adapters",
    ]
    for module in HIDDEN:
        command.extend(["--hidden-import", module])
    subprocess.run([*command, "desktop.py"], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
