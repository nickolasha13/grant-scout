"""Build on the target OS: macOS -> .app; Windows -> executable directory."""
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).parent.resolve()


def main():
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer
    icon_path = ROOT / "build" / ("grant-scout.icns" if sys.platform == "darwin" else "grant-scout.ico")
    icon_path.parent.mkdir(parents=True,exist_ok=True)
    size = 512 if sys.platform == "darwin" else 256
    image = QImage(size,size,QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    QSvgRenderer(str(ROOT / "grant_scout" / "assets" / "icon.svg")).render(painter)
    painter.end()
    if not image.save(str(icon_path)):
        raise RuntimeError("Could not render application icon")
    args = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed", "--onedir",
            "--name", "Grant Scout", "--distpath", str(ROOT / "dist"), "--workpath", str(ROOT / "build"),
            "--specpath", str(ROOT / "build"),
            "--icon", str(icon_path),
            "--add-data", f"{ROOT / 'grant_scout' / 'assets'}:grant_scout/assets",
            "--hidden-import", "PySide6.QtSvg",
            "--hidden-import", "keyring.backends.macOS" if sys.platform == "darwin" else "keyring.backends.Windows",
            "--collect-data", "trafilatura", "--collect-data", "courlan", "--collect-data", "justext",
            "--collect-data", "dateparser", "--collect-data", "babel", "--collect-data", "certifi",
            "--exclude-module", "PySide6.QtWebEngineCore", "--exclude-module", "PySide6.QtWebEngineWidgets",
            "--exclude-module", "PySide6.QtWebEngineQuick", "--exclude-module", "PySide6.QtQml",
            "--exclude-module", "PySide6.QtQuick", "--exclude-module", "PySide6.QtPdf",
            "--exclude-module", "playwright", "--exclude-module", "pytest", "--exclude-module", "fastapi",
            "--exclude-module", "uvicorn", "--exclude-module", "tkinter"]
    if sys.platform == "darwin":
        args += ["--osx-bundle-identifier", "edu.nure.grantscout"]
    args.append(str(ROOT / "desktop_entry.py"))
    subprocess.run(args,cwd=ROOT,check=True)
    print("Built:", ROOT / "dist" / ("Grant Scout.app" if sys.platform == "darwin" else "Grant Scout/Grant Scout.exe"))


if __name__ == "__main__":
    main()
