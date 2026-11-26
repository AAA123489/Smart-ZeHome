from pathlib import Path


def load_prompt(name):
    # 从模块所在目录找提示词，命令行的当前目录可以变化。
    return Path(__file__).with_name(f"{name}.md").read_text(encoding="utf-8")