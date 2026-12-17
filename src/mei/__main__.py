"""允许通过 python -m mei 调用同一命令入口。"""

from mei.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
