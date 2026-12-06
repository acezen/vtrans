"""支持 `python -m vtrans`，等价于命令行入口 `vtrans`。"""

from .cli import app

if __name__ == "__main__":
    # prog_name 不设的话，帮助里会显示成 "python -m vtrans"
    app(prog_name="vtrans")
