"""
配置加载：全项目唯一的参数来源

职责：
  1. 读取 YAML 并支持数值字段写算式（如 5.0*24*3600.0）；
  2. 按 'a.b.c' 路径做必填校验，缺失时报出完整路径；
  3. 把相对路径统一解析到工程根目录（config/ 的上一级），与启动目录无关。
"""
import os
from typing import Any, Dict

import yaml

from .expr import evaluate, looks_like_arithmetic

_MISSING = object()


def _eval_expressions(node: Any) -> Any:
    """递归把"纯数字算式字符串"转成数值，路径/模型名等普通字符串原样保留"""
    if isinstance(node, dict):
        return {k: _eval_expressions(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_eval_expressions(v) for v in node]
    if isinstance(node, str):
        text = node.strip()
        if looks_like_arithmetic(text):
            try:
                return evaluate(text)
            except (ValueError, ZeroDivisionError):
                return node
    return node


class Config:
    """YAML 配置的只读访问器"""

    def __init__(self, data: Dict[str, Any], root: str):
        self._data = data
        self.root = os.path.abspath(root)

    # ------------------------------------------------------------------
    # 构造
    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: str) -> "Config":
        """从 YAML 文件加载；工程根目录取该文件所在目录的上一级"""
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FileNotFoundError(f"未找到配置文件: {path}")
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        root = os.path.dirname(os.path.dirname(path))
        return cls(_eval_expressions(raw), root)

    @classmethod
    def from_dict(cls, data: Dict[str, Any], root: str = ".") -> "Config":
        """从字典构造（供程序化调用与测试使用）"""
        return cls(_eval_expressions(dict(data)), root)

    # ------------------------------------------------------------------
    # 访问
    # ------------------------------------------------------------------
    def raw(self) -> Dict[str, Any]:
        return self._data

    def get(self, dotted: str, default: Any = _MISSING) -> Any:
        """按 'a.b.c' 路径读取；未提供 default 且缺失时抛 KeyError"""
        node: Any = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                if default is not _MISSING:
                    return default
                raise KeyError(f"配置项缺失: {dotted}（请检查 config/simulation_config.yaml）")
            node = node[part]
        return node

    def require(self, dotted: str) -> Any:
        return self.get(dotted)

    def path(self, rel_path: str) -> str:
        """把配置中的相对路径解析到工程根目录下"""
        if os.path.isabs(rel_path):
            return rel_path
        return os.path.normpath(os.path.join(self.root, rel_path))
