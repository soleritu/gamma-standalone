"""Build dist/GammaStandalone.exe (one file, Python included). Needs: pip install pyinstaller"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sep = ";" if os.name == "nt" else ":"
subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
                "--name", "GammaStandalone", "--icon", os.path.join("assets", "icon.ico"),
                "--add-data", "templates" + sep + "templates", "--add-data", "assets" + sep + "assets",
                "--hidden-import", "gamma", "GammaStandalone.pyw"], cwd=HERE, check=True)
print("Built:", os.path.join(HERE, "dist", "GammaStandalone.exe"))
